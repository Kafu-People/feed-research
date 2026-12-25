#!/usr/bin/env bash
#
# The no-posting test of TT_BRIEF_MODE=changes, one day per run.
#
# Reads the reports the live bot already posted, writes what the new daily
# post would have said to $OUT/<date>.md, and remembers it in a database of
# its own (<live name>_shadow). It never posts and never touches live data.
# Run it after the day's briefs are out; a second run on one day does nothing.
#
#     wsl -d Ubuntu-24.04 -u administrator -- bash /path/to/ops/brief-shadow.sh

set -euo pipefail

BACKEND=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../backend" && pwd)
VENV=${TT_VENV:-/mnt/d/Dev/techtrend/backend/.venv}
OUT=${1:-/mnt/d/Dev/techtrend-brief-shadow}

cd "$BACKEND" # .env is read from here
export PYTHONPATH=$BACKEND/src PYTHONDONTWRITEBYTECODE=1
live=$(sed -n 's/^TT_DATABASE_URL=//p' .env | tr -d '\r"')
export TT_DATABASE_URL=${live}_shadow
mkdir -p "$OUT"
"$VENV/bin/python" -m techtrend.cli brief-shadow --out "$OUT" >>"$OUT/run.log" 2>&1
