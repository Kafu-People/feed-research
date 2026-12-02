#!/usr/bin/env bash
#
# Bring TechTrend up on the Windows/WSL host.
#
# This exists because WSL1 has no systemd: PID 1 is `init`, so the units in
# backend/deploy/systemd cannot run here and nothing restarts the processes
# after a reboot. The failure is silent -- Postgres, Redis, MinIO and the
# worker simply are not there, the hourly sweep never fires, and the Slack
# channel goes quiet exactly the way it does when a host dies.
#
# Idempotent by design: every step checks before acting, so this is safe to
# run at boot, by hand, or on a timer as a watchdog. It will not start a
# second worker.
#
# Install as a Windows scheduled task (see ops/wsl-start.md), or run:
#     wsl -d Ubuntu-24.04 -e bash -lc /path/to/ops/wsl-start.sh

set -uo pipefail

# The scheduled task runs this as root (`wsl -u root`): without systemd nothing
# recreates /var/run/postgresql after a reboot, and pg_ctlcluster fails with
# "No such file or directory" unless it exists. Long-running processes still
# drop to the normal user so file ownership does not change.
APP_USER=administrator
AS_APP=()
if [[ $(id -u) -eq 0 ]]; then
  install -d -o postgres -g postgres -m 2775 /var/run/postgresql
  AS_APP=(runuser -u "$APP_USER" --)
fi

REPO=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
ENVF=$REPO/backend/.env
PGPORT_TT=5433
INGEST_LOG=/var/log/techtrend-ingest.log
DELIVER_LOG=/var/log/techtrend-deliver.log
SLACKBOT_LOG=/var/log/techtrend-slackbot.log
# The object store lives on D:, not in the WSL filesystem. WSL1 keeps its
# rootfs as ordinary files on C:, and raw HTML grows by roughly 3 GB a week:
# under /var/lib/minio/data it took C: to 2.7 GB free in eight weeks.
MINIO_DATA=/mnt/d/techtrend-minio/data
# docs/development/03-database.md: html_key is kept 90 days, text_key forever.
HTML_RETENTION_DAYS=90
# TWO workers, split by stage, because the queue has no aging.
#
# `claim` is ORDER BY priority, run_after LIMIT :batch -- so while four or more
# priority-100 jobs are pending, a priority-200 job is NEVER claimed. Reports,
# summaries, digests and briefs are all PRIORITY_BACKFILL=200, and a cold start
# across 101 feeds keeps ingestion saturated for hours. The single all-stage
# worker this host first ran went eight hours without once running the hourly
# report: not lag, starvation.
#
# The VPS got away with one worker because a steady state leaves gaps in the
# queue. A rebuilt host does not. Splitting by stage is exactly the
# "operational convenience" docs/development/15-deployment.md describes, and
# here it is what makes delivery happen at all.
#
# These lists must stay DISJOINT. Two workers sharing `collect` would double
# the crawl against every publisher, and per-host politeness is an invariant
# on this project, not a tuning knob.
STAGES_INGEST=collect,read,group,judge,match
STAGES_DELIVER=notify,summarize,hourly,digest,brief,jobwatch,discuss,maintenance

log() { printf '[%s] %s\n' "$(date -Is)" "$*"; }

# --- postgres ---------------------------------------------------------------
# Cluster 16/main, on 5433 rather than 5432 -- that is where the Ubuntu package
# put it, and backend/.env points at it.
if pg_isready -h localhost -p "$PGPORT_TT" -q 2>/dev/null; then
  log "postgres already up"
else
  pg_ctlcluster 16 main start 2>/dev/null && log "postgres started" || log "postgres FAILED to start"
fi

# --- redis ------------------------------------------------------------------
if redis-cli ping >/dev/null 2>&1; then
  log "redis already up"
else
  "${AS_APP[@]}" redis-server --daemonize yes && log "redis started" || log "redis FAILED to start"
fi

# --- minio ------------------------------------------------------------------
# Credentials come from .env rather than being repeated here, so the object
# store and the app cannot drift apart. Loopback only: this port was public on
# the old host and that is how a stray MinIO console becomes someone's SSH key.
minio_live() { curl -sf --max-time 3 http://127.0.0.1:9000/minio/health/live >/dev/null 2>&1; }

# Expire raw HTML after HTML_RETENTION_DAYS. The rule is stored in the data
# directory, so this only matters on a fresh one -- but it is idempotent, and
# without it the bucket grows until the disk is full.
ensure_html_lifecycle() {
  for _ in $(seq 1 30); do minio_live && break; sleep 1; done
  (cd "$REPO/backend" && HTML_RETENTION_DAYS=$HTML_RETENTION_DAYS .venv/bin/python - <<'PY'
import os

from techtrend.platform import blobs
from techtrend.platform.config import settings

blobs.ensure_bucket()
blobs._s3().put_bucket_lifecycle_configuration(
    Bucket=settings().s3_bucket,
    LifecycleConfiguration={
        "Rules": [
            {
                "ID": "expire-raw-html",
                "Status": "Enabled",
                "Filter": {"Prefix": "html/"},
                "Expiration": {"Days": int(os.environ["HTML_RETENTION_DAYS"])},
            }
        ]
    },
)
PY
  ) && log "minio html lifecycle set to ${HTML_RETENTION_DAYS}d" \
    || log "minio html lifecycle NOT SET -- raw HTML will grow without bound"
}

if minio_live; then
  log "minio already up"
elif pgrep -f "minio server " >/dev/null; then
  # A slow health check is not a dead server. Starting a second one against
  # the same data directory is how this host ended up with two.
  log "minio running but not answering health -- not starting a second"
elif ! command -v minio >/dev/null; then
  log "minio NOT INSTALLED -- the read stage cannot store article bodies"
else
  MINIO_ROOT_USER=$(sed -n 's/^TT_S3_ACCESS_KEY=//p' "$ENVF")
  MINIO_ROOT_PASSWORD=$(sed -n 's/^TT_S3_SECRET_KEY=//p' "$ENVF")
  if [[ -z ${MINIO_ROOT_USER:-} || -z ${MINIO_ROOT_PASSWORD:-} ]]; then
    log "minio NOT STARTED -- TT_S3_ACCESS_KEY/TT_S3_SECRET_KEY missing from .env"
  else
    export MINIO_ROOT_USER MINIO_ROOT_PASSWORD
    mkdir -p "$MINIO_DATA"
    # Stays root, as it always has; drvfs does not track ownership anyway.
    setsid nohup minio server "$MINIO_DATA" \
      --address 127.0.0.1:9000 --console-address 127.0.0.1:9001 \
      >/var/log/minio.log 2>&1 </dev/null &
    log "minio starting"
    ensure_html_lifecycle
  fi
fi

# --- wait for the database --------------------------------------------------
# The worker crashes out of bootstrap() against a database that is not yet
# accepting connections, and at boot that race is the normal case, not the
# rare one.
for _ in $(seq 1 60); do
  pg_isready -h localhost -p "$PGPORT_TT" -q 2>/dev/null && break
  sleep 1
done
pg_isready -h localhost -p "$PGPORT_TT" -q 2>/dev/null \
  || { log "postgres never came up -- not starting the worker"; exit 1; }

# --- workers ----------------------------------------------------------------
# One of each, never two. The lease makes a duplicate safe for correctness,
# but an extra ingest worker doubles publisher load.
start_worker() {
  local name=$1 stages=$2 conc=$3 logf=$4
  if pgrep -f "techtrend worker --stage $stages" >/dev/null; then
    log "$name worker already running"
    return
  fi
  cd "$REPO/backend" || return 1
  setsid nohup "${AS_APP[@]}" .venv/bin/techtrend worker --stage "$stages" --concurrency "$conc"     >>"$logf" 2>&1 </dev/null &
  sleep 5
  if pgrep -f "techtrend worker --stage $stages" >/dev/null; then
    log "$name worker started"
  else
    log "$name worker DIED immediately -- see $logf"
    tail -5 "$logf"
  fi
}

# The Socket Mode listener: `/techtrend` slash commands and @mentions in
# threads. Not a worker -- it claims no jobs, it only enqueues them -- so it
# runs alongside both. One connection only: Slack spreads events across
# every open socket, so a second listener would answer half the commands.
start_slackbot() {
  if pgrep -f "techtrend slackbot" >/dev/null; then
    log "slackbot already running"
    return
  fi
  if ! grep -q '^TT_SLACK_APP_TOKEN=.' "$ENVF"; then
    log "slackbot skipped -- no TT_SLACK_APP_TOKEN in $ENVF"
    return
  fi
  cd "$REPO/backend" || return 1
  setsid nohup "${AS_APP[@]}" .venv/bin/techtrend slackbot >>"$SLACKBOT_LOG" 2>&1 </dev/null &
  sleep 5
  if pgrep -f "techtrend slackbot" >/dev/null; then
    log "slackbot started"
  else
    log "slackbot DIED immediately -- see $SLACKBOT_LOG"
    tail -5 "$SLACKBOT_LOG"
  fi
}

start_worker ingest  "$STAGES_INGEST"  4 "$INGEST_LOG"
start_worker deliver "$STAGES_DELIVER" 2 "$DELIVER_LOG"
start_slackbot

log "done"
