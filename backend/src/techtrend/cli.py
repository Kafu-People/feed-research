"""`techtrend api` and `techtrend worker`.

One image, two commands. Same code, same dependencies, same config -- the stage
list is a flag. There is no scheduler process and no consumer service.
"""

from __future__ import annotations

import asyncio
import signal
import time
from typing import Annotated, Any

import typer

from techtrend import __version__
from techtrend.platform import queue, telemetry
from techtrend.platform.config import check_production_invariants, settings
from techtrend.platform.types import PRIORITY_BACKFILL

app = typer.Typer(add_completion=False, help="TechTrend")


def bootstrap() -> None:
    s = settings()
    telemetry.init(s.env, s.log_level)
    check_production_invariants(s)


@app.command()
def api(
    host: str = "0.0.0.0",  # noqa: S104 - containers bind all interfaces
    port: int = 8000,
    workers: int = 1,
    reload: bool = False,
) -> None:
    """Run the read path: reads, ranks, returns."""
    bootstrap()
    import uvicorn

    uvicorn.run(
        "techtrend.api.app:app",
        host=host,
        port=port,
        workers=workers if not reload else 1,
        reload=reload,
        log_config=None,
    )


@app.command()
def slackbot() -> None:
    """Answer @mentions in Slack story threads (Socket Mode listener)."""
    from techtrend.deliver import socket as slackbot_socket

    async def _run() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        try:
            await slackbot_socket.run(stop)
        except slackbot_socket.NotConfigured as e:
            raise typer.BadParameter(str(e)) from e

    asyncio.run(_run())


@app.command()
def worker(
    stage: Annotated[str, typer.Option(help="comma-separated stages")] = "maintenance",
    concurrency: int = 0,
) -> None:
    """Run the write path. Scale by adding copies."""
    bootstrap()
    stages = [s.strip() for s in stage.split(",") if s.strip()]
    asyncio.run(_run_worker(stages, concurrency or settings().worker_concurrency))


@app.command()
def backlog() -> None:
    """Jobs by stage and state -- the primary health check."""
    bootstrap()

    async def _go() -> None:
        for st, state, n in await queue.backlog():
            typer.echo(f"{st:<14} {state:<10} {n}")

    asyncio.run(_go())


@app.command()
def enqueue(stage: str, key: str, priority: int = 100) -> None:
    """Put one job on the queue (useful for smoke tests)."""
    bootstrap()
    asyncio.run(queue.enqueue(stage, key, {}, priority=priority))
    typer.echo(f"enqueued {stage}:{key}")


@app.command("seed-demo")
def seed_demo_cmd(
    email: str = "demo@example.com",
    password: str = "hunter2hunter2",  # noqa: S107 - local demo account
) -> None:
    """Seed a user, a topic and five judged stories so the dashboard is non-empty."""
    bootstrap()
    from techtrend.api.deps import hash_password
    from techtrend.platform.seed import seed_demo

    out = asyncio.run(seed_demo(email, hash_password(password)))
    typer.echo(f"user={out['user_id']} topic={out['topic_id']} stories={out['stories']}")
    typer.echo(f"login: {email} / {password}")


@app.command("seed-topics")
def seed_topics_cmd(email: str = "demo@example.com") -> None:
    """Create the hand-written topics and subscribe a user to all of them."""
    bootstrap()
    from sqlalchemy import select

    from techtrend.personal.models import Subscription, User
    from techtrend.platform.db import session_scope
    from techtrend.shared.read.embed import embed_async
    from techtrend.topic.fingerprint import fingerprint, normalise_term
    from techtrend.topic.match import topic_embedding_input
    from techtrend.topic.models import Topic, TopicTerm
    from techtrend.topic.seed import TOPICS

    async def _go() -> None:
        async with session_scope() as s:
            user = await s.scalar(select(User).where(User.email == email))
            if user is None:
                typer.echo(f"no user {email} — run seed-demo first")
                raise typer.Exit(1)
            created = 0
            for t in TOPICS:
                fp = fingerprint(t["must"], t["should"], t["entities"], t["exclude"])
                topic = await s.scalar(select(Topic).where(Topic.fingerprint == fp))
                if topic is None:
                    (vec,) = await embed_async(
                        [topic_embedding_input(t["title"], t["must"], t["should"], t["entities"])]
                    )
                    topic = Topic(
                        fingerprint=fp,
                        title=t["title"],
                        must=t["must"],
                        should=t["should"],
                        entities=t["entities"],
                        exclude=t["exclude"],
                        embedding=vec,
                    )
                    s.add(topic)
                    await s.flush()
                    terms = {normalise_term(x) for x in (*t["must"], *t["should"], *t["entities"])}
                    for term in sorted(terms - {""}):
                        s.add(TopicTerm(term=term, topic_id=topic.id))
                    created += 1
                sub = await s.scalar(
                    select(Subscription).where(
                        Subscription.user_id == user.id, Subscription.topic_id == topic.id
                    )
                )
                if sub is None:
                    s.add(Subscription(user_id=user.id, topic_id=topic.id, label=topic.title))
                    topic.subscriber_count += 1
        typer.echo(f"topics created: {created}, user subscribed to all {len(TOPICS)}")

    asyncio.run(_go())


@app.command("seed-sites")
def seed_sites_cmd() -> None:
    """Load the curated tech source list into sites/endpoints (idempotent)."""
    bootstrap()
    from techtrend.shared.collect.seed import seed_sites

    out = asyncio.run(seed_sites())
    typer.echo(f"sites={out['sites']} endpoints={out['endpoints']}")


@app.command("ai-cost")
def ai_cost_cmd(days: Annotated[int, typer.Option(help="days back, today included")] = 7) -> None:
    """What the AI calls cost, per day and stage (UTC days)."""
    bootstrap()

    async def _go() -> None:
        from sqlalchemy import text

        from techtrend.platform.db import session_scope

        q = text("""
            SELECT day, stage, model, calls, input_tokens, output_tokens, searches, cost_usd
              FROM ai_usage WHERE day > (now() AT TIME ZONE 'utc')::date - CAST(:n AS int)
             ORDER BY day, cost_usd DESC
        """)
        async with session_scope() as s:
            rows = (await s.execute(q, {"n": days})).all()
        for day in sorted({r.day for r in rows}):
            today = [r for r in rows if r.day == day]
            typer.echo(f"{day}  ${sum(r.cost_usd for r in today):.2f}")
            for r in today:
                typer.echo(
                    f"  {r.stage:<12} {r.model:<18} {r.calls:>5} calls "
                    f"{r.input_tokens:>9,} in {r.output_tokens:>8,} out "
                    f"{r.searches:>3} searches  ${r.cost_usd:.3f}"
                )

    asyncio.run(_go())


@app.command("brief-dry-run")
def brief_dry_run_cmd(
    out: Annotated[str, typer.Option(help="directory for the rendered posts")],
    names: Annotated[list[str] | None, typer.Argument(help="topics; default: all")] = None,
) -> None:
    """Research topics for real and write the posts to files. Posts nothing.

    Does not mark any topic as run, so it never uses up a topic's daily slot.
    """
    from pathlib import Path

    from sqlalchemy import text as sql

    from techtrend.deliver import brief
    from techtrend.platform.db import session_scope

    async def _go() -> None:
        async with session_scope() as s:
            rows = (
                await s.execute(
                    sql("SELECT name, prompt FROM brief_topics WHERE active ORDER BY name")
                )
            ).all()
        for row in rows:
            if names and row.name not in names:
                continue
            client = brief.DryRunClient(Path(out) / row.name)
            spent = await brief._one(client, row.name, row.prompt)
            problems = sum(len(p["problems"]) for p in client.posts)
            typer.echo(
                f"{row.name}: {len(client.posts)} posts, {spent} searches, {problems} problems"
            )

    asyncio.run(_go())


@app.command("brief-shadow")
def brief_shadow_cmd(
    out: Annotated[str, typer.Option(help="directory for the rendered days")],
    day: Annotated[list[str] | None, typer.Option(help="YYYY-MM-DD; default: today")] = None,
    seed: Annotated[str, typer.Option(help="FIRST:LAST days to remember as told")] = "",
) -> None:
    """Build the "changes" post from the live channel's reports. Posts nothing.

    Reads Slack, writes files, and needs its own database (*_shadow), so
    neither the channel nor the live memory is touched.
    """
    from datetime import date
    from pathlib import Path

    from techtrend.deliver import brief_shadow
    from techtrend.deliver.brief_quality import today_local

    bootstrap()
    brief_shadow.check_database()

    async def _go() -> None:
        if seed:
            first, last = (date.fromisoformat(d) for d in seed.split(":"))
            typer.echo(f"remembered {await brief_shadow.seed(first, last)} facts from {seed}")
            if not day:
                return
        days = [date.fromisoformat(x) for x in day or []] or [today_local()]
        async for line in brief_shadow.shadow_days(days, Path(out)):
            typer.echo(line)

    asyncio.run(_go())


@app.command("news-dry-run")
def news_dry_run_cmd(
    out: Annotated[str, typer.Option(help="directory for the rendered posts")],
    hours: Annotated[float, typer.Option(help="edition window, hours back")] = 8.0,
) -> None:
    """Render a #feed-ai-news edition and the daily digest to files.

    Uses recent matches INCLUDING already-posted ones, so there is something
    to look at. Posts nothing and records nothing.
    """
    from datetime import UTC, datetime, timedelta
    from pathlib import Path

    from sqlalchemy import text as sql

    from techtrend.ai.client import client as ai_client
    from techtrend.deliver import digest, hourly, reactions
    from techtrend.deliver import news_format as nf
    from techtrend.deliver.brief import DryRunClient
    from techtrend.deliver.slack import to_mrkdwn
    from techtrend.deliver.worker import floor_for
    from techtrend.platform.db import session_scope

    async def _go() -> None:
        s = settings()
        until = datetime.now(UTC)
        since = until - timedelta(hours=hours)
        everything = sql(
            str(hourly._WINDOW).replace(
                "AND NOT EXISTS (SELECT 1 FROM slack_posts sp WHERE sp.story_id = st.id)", ""
            )
        )
        orig = hourly._WINDOW
        hourly._WINDOW = everything
        try:
            rows = await hourly._window(since, until, hourly.EDITION_CAP, floor_for)
        finally:
            hourly._WINDOW = orig
        summaries = await hourly._summaries(rows, since=since, until=until) or {}
        by_cat, by_site = await reactions.boosts()
        ranked = hourly.rank(rows, by_cat, by_site)
        ed = DryRunClient(Path(out) / "edition")
        text_, blocks = nf.edition_blocks(
            name="Midday",
            when=f"{until:%a %b} {until.day}",
            rows=ranked,
            summaries=summaries,
            top=s.edition_channel_top,
        )
        ts = await ed.post("C0DRYRUN", text_, blocks=blocks)
        for r in ranked:
            t, b = nf.story_reply_blocks(r, summaries.get(r.id))
            await ed.post("C0DRYRUN", t, blocks=b, thread_ts=ts)
        typer.echo(f"edition: {len(ranked)} stories, {len(ed.posts)} posts")

        channel = s.slack_channel or ""
        d_until = datetime.now(UTC)
        d_since = d_until - timedelta(hours=s.digest_window_hours)
        async with session_scope() as sess:
            d_rows = list(
                (
                    await sess.execute(
                        digest._DAY,
                        {
                            "ch": channel,
                            "since": d_since,
                            "until": d_until,
                            "cap": s.digest_max_stories,
                        },
                    )
                ).all()
            )
            totals = (
                await sess.execute(
                    digest._COUNT, {"ch": channel, "since": d_since, "until": d_until}
                )
            ).one()
        body = await ai_client().digest(digest.render_headlines(d_rows))
        dg = DryRunClient(Path(out) / "digest")
        body = await digest.linkify(to_mrkdwn(body or ""), d_rows, dg, channel)  # type: ignore[arg-type]
        fb, blocks = digest.blocks_for(digest.local_day(), body, totals.n, totals.sites)
        await dg.post("C0DRYRUN", fb, blocks=blocks)
        problems = sum(len(p["problems"]) for p in ed.posts + dg.posts)
        typer.echo(f"digest: {len(d_rows)} stories; slack problems: {problems}")

    asyncio.run(_go())


@app.command("print-top-stories")
def print_top_stories_cmd(limit: int = 15) -> None:
    """The day's top stories by importance -- the M2 acceptance test is
    reading these three mornings running and finding them worth it."""
    bootstrap()
    from sqlalchemy import text as sql

    from techtrend.platform.db import session_scope

    async def _go() -> None:
        async with session_scope() as s:
            rows = await s.execute(
                sql("""
                    SELECT st.importance, st.novelty_score, st.story_type,
                           st.source_count, a.title, st.summary,
                           a.description, s2.name AS site_name
                      FROM stories st
                      JOIN articles a ON a.id = st.display_article_id
                      JOIN sites s2 ON s2.id = a.site_id
                     WHERE a.published_at > now() - interval '48 hours'
                     ORDER BY st.importance DESC NULLS LAST, st.source_count DESC
                     LIMIT :n
                """),
                {"n": limit},
            )
            for r in rows:
                nov = f"{r.novelty_score:.2f}" if r.novelty_score is not None else "--"
                imp = f"{r.importance:.2f}" if r.importance is not None else "--"
                typer.echo(
                    f"[{imp}] nov={nov} {(r.story_type or 'unjudged'):<20}"
                    f" {r.source_count:>2}src  {r.title[:70]}"
                )
                # Our summary when judged; else the publisher's own snippet, quoted.
                blurb = r.summary or (f'"{r.description}" — {r.site_name}' if r.description else "")
                if blurb:
                    typer.echo(f"       {blurb[:170]}")

    asyncio.run(_go())


@app.command("weekly-report")
def weekly_report_cmd(
    post: Annotated[bool, typer.Option(help="Post to the Slack channel")] = False,
    week_ending: Annotated[
        str | None, typer.Option(help="ISO date; defaults to the latest completed week")
    ] = None,
) -> None:
    """The week's news, and what it points to. Prints unless --post.

    Without --post this is a dry run: it costs one model call and posts
    nothing, which is how you read the week before the channel does.
    """
    bootstrap()
    from datetime import UTC, datetime, timedelta
    from datetime import time as _time

    from techtrend.deliver import report as rep
    from techtrend.deliver.digest import linkify
    from techtrend.deliver.slack import SlackClient, to_mrkdwn
    from techtrend.platform.db import session_scope

    s = settings()
    if not s.slack_channel:
        raise typer.BadParameter("weekly-report needs slack_channel configured")

    if week_ending:
        from datetime import date as _date

        end = _date.fromisoformat(week_ending)
        until = datetime.combine(end, _time(rep.REPORT_HOUR), tzinfo=rep.tz())
        since = until - timedelta(days=7)
    else:
        since, until = rep.week_window()

    async def _go() -> tuple[str, str | None]:
        # The report reads the channel it reports ON, so it needs one even
        # when it is not posting.
        channel = s.slack_channel
        if channel is None:
            return "(no Slack channel configured)", None
        async with session_scope() as sess:
            body, rows, totals = await rep.build(
                sess, channel, since.astimezone(UTC), until.astimezone(UTC)
            )
        if not body:
            return "(no stories carried in this window)", None
        if not post:
            return body, None
        client = SlackClient()
        linked = await linkify(to_mrkdwn(body), rows, client, channel)
        fallback, blocks = rep.blocks_for(until, linked, totals.n, totals.sites)
        ts = await client.post(channel, fallback, blocks=blocks, unfurl=False)
        return body, ts

    body, ts = asyncio.run(_go())
    typer.echo(body)
    if ts:
        typer.echo(f"\nposted to {s.slack_channel} (ts={ts})")


@app.command("fingerprint-study")
def fingerprint_study_cmd() -> None:
    """THE most important measurement in the project, and it costs one query.

    If N users produce ~0.3N distinct topics the economics work; if ~N they
    don't. Run it the day there is real signup data, and keep running it.
    """
    bootstrap()
    from sqlalchemy import text as sql

    from techtrend.platform.db import session_scope

    async def _go() -> None:
        async with session_scope() as s:
            row = (
                await s.execute(
                    sql("""
                        SELECT count(*) AS subs,
                               count(DISTINCT topic_id) AS distinct_topics,
                               count(DISTINCT user_id) AS users
                          FROM subscriptions
                    """)
                )
            ).one()
            top = await s.execute(
                sql("""
                    SELECT t.title, t.subscriber_count FROM topics t
                     WHERE t.subscriber_count > 1
                     ORDER BY t.subscriber_count DESC LIMIT 10
                """)
            )
        subs, distinct, users = row.subs, row.distinct_topics, row.users
        ratio = distinct / subs if subs else 0.0
        typer.echo(f"users={users} subscriptions={subs} distinct_topics={distinct}")
        typer.echo(
            f"dedup ratio: {ratio:.2f} distinct per subscription "
            f"({'GOOD — topics collapse' if ratio < 0.5 else 'WATCH — little collapse yet'})"
        )
        for r in top:
            typer.echo(f"  shared by {r.subscriber_count}: {r.title}")

    asyncio.run(_go())


@app.command("backfill-descriptions")
def backfill_descriptions_cmd(batch: int = 200) -> None:
    """Re-extract publisher preview snippets from the stored raw HTML."""
    bootstrap()
    from techtrend.shared.read.backfill import backfill_descriptions

    n = asyncio.run(backfill_descriptions(batch))
    typer.echo(f"processed {n} articles")


@app.command("backfill-embeddings")
def backfill_embeddings_cmd(batch: int = 64) -> None:
    """Embed + entity-extract articles that predate the embedding column."""
    bootstrap()
    from techtrend.shared.read.backfill import backfill_embeddings

    n = asyncio.run(backfill_embeddings(batch))
    typer.echo(f"embedded {n} articles")


@app.command()
def version() -> None:
    typer.echo(__version__)


# --------------------------------------------------------------- worker loop

Handler = "Callable[[queue.Job], Awaitable[None]]"


async def _noop(job: queue.Job) -> None:
    """M0 placeholder. Real stages land in M1+ (collect, read, group, judge, match)."""
    telemetry.log.info("job.noop", stage=job.stage, key=job.key)


async def _collect(job: queue.Job) -> None:
    from techtrend.shared.collect import worker as collect_worker

    await collect_worker.run(job)


async def _read(job: queue.Job) -> None:
    from techtrend.shared.read import worker as read_worker

    await read_worker.run(job)


async def _group(job: queue.Job) -> None:
    from techtrend.shared.group import worker as group_worker

    await group_worker.run(job)


async def _judge(job: queue.Job) -> None:
    from techtrend.shared.judge import worker as judge_worker

    await judge_worker.run(job)


async def _match(job: queue.Job) -> None:
    from techtrend.topic import worker as match_worker

    await match_worker.run(job)


async def _feedback(job: queue.Job) -> None:
    from techtrend.personal import learn

    await learn.run(job)


async def _notify(job: queue.Job) -> None:
    from techtrend.deliver import worker as notify_worker

    await notify_worker.run(job)


async def _digest(job: queue.Job) -> None:
    from techtrend.deliver import digest

    await digest.run(job)


async def _maintenance(job: queue.Job) -> None:
    reclaimed = await queue.reap_stale()
    if reclaimed:
        telemetry.log.info("jobs.reaped", count=reclaimed)
    purged = await queue.purge_done()
    if purged:
        telemetry.log.info("jobs.purged", count=purged)


async def _discuss(job: queue.Job) -> None:
    from techtrend.deliver import discuss as discuss_worker

    await discuss_worker.run(job)


async def _brief(job: queue.Job) -> None:
    from techtrend.deliver import brief as brief_worker

    await brief_worker.run(job)


async def _jobwatch(job: queue.Job) -> None:
    from techtrend.deliver import jobwatch

    await jobwatch.run(job)


async def _hourly(job: queue.Job) -> None:
    from techtrend.deliver import hourly as hourly_worker

    await hourly_worker.run(job)


async def _summarize(job: queue.Job) -> None:
    from techtrend.deliver import summarize as summarize_worker

    await summarize_worker.run(job)


HANDLERS = {
    "collect": _collect,
    "read": _read,
    "group": _group,
    "judge": _judge,
    "match": _match,
    "feedback": _feedback,
    "notify": _notify,
    "digest": _digest,
    "summarize": _summarize,
    "hourly": _hourly,
    "brief": _brief,
    "jobwatch": _jobwatch,
    "discuss": _discuss,
    "maintenance": _maintenance,
}


async def _sweep_maintenance() -> None:
    """Enqueue the maintenance job. Nothing else ever will.

    `maintenance` was in HANDLERS and in the unit's --stage list from the start,
    but no code path inserted a job row -- so `reap_stale` and `purge_done` had
    never run once. The queue grew unbounded, and a worker restart orphaned
    every in-flight job permanently, because reclaiming them IS `reap_stale`.

    Keyed by time bucket, so this is idempotent across loop iterations and
    across concurrent workers: whoever gets there first inserts, the rest hit
    ON CONFLICT DO NOTHING.
    """
    bucket = int(time.time()) // settings().maintenance_interval_s
    await queue.enqueue("maintenance", f"maintenance:{bucket}", priority=PRIORITY_BACKFILL)


async def _sweep_brief() -> None:
    """Enqueue the day's briefs once the local clock passes `brief_hour`.

    Keyed by local day, so the job exists once however many times this runs,
    and the stage itself skips any topic already researched today -- the key
    guards the queue, `last_run_at` guards the spend.
    """
    from datetime import UTC, datetime

    from techtrend.deliver.brief import configured
    from techtrend.deliver.digest import local_day, tz

    # `>=`, like the digest's own guard: a worker that was down at 08:00 and
    # comes back at 09:30 should still file the day's briefs, and the per-day
    # key plus `last_run_at` are what stop it filing twice.
    if not configured() or datetime.now(UTC).astimezone(tz()).hour < settings().brief_hour:
        return

    day = local_day()
    # ONE job a day. Weekly (Mondays) and monthly (the 1st) runs used to be
    # separate jobs that posted every topic again; on 2026-11-16 that was
    # sixteen posts for eight topics. Monday's daily brief now carries the
    # week as a section of its own (brief.WEEK_SECTION).
    await queue.enqueue(
        "brief",
        f"brief:daily:{day.isoformat()}",
        {"cadence": "daily"},
        priority=PRIORITY_BACKFILL,
    )


JOBWATCH_INTERVAL_S = 6 * 3600


async def _sweep_jobwatch() -> None:
    """Enqueue one job-board check per six hours.

    Four a day rather than one: a new contributor role is worth most in its
    first hours, and the check costs nothing but eleven small HTTP fetches.
    Same time-bucket key as `_sweep_maintenance`, so it fires once per bucket
    however often the loop spins.
    """
    bucket = int(time.time()) // JOBWATCH_INTERVAL_S
    await queue.enqueue("jobwatch", f"jobwatch:{bucket}", priority=PRIORITY_BACKFILL)


async def _sweep_hourly() -> None:
    """Enqueue one report job per interval, a few minutes PAST the boundary.

    The offset is the whole point. Without it this sweep and the interval's own
    work fire on the same tick, and the report is assembled from a window whose
    last stories have not finished matching yet -- which is exactly how three
    cards went out at 17:00 with no summary under them.
    """
    interval_s = max(60.0, settings().slack_post_interval_hours * 3600.0)
    offset_s = min(settings().hourly_offset_s, interval_s / 2)
    bucket = int((time.time() - offset_s) // interval_s)
    editions = settings().slack_delivery_mode == "editions"
    # In editions mode this hourly job only looks for breaking stories.
    if not editions or settings().breaking_enabled:
        await queue.enqueue("hourly", f"hourly:{bucket}", priority=PRIORITY_BACKFILL)
    if editions:
        if due := edition_due():
            key, payload = due
            await queue.enqueue("hourly", key, payload, priority=PRIORITY_BACKFILL)


EDITION_NAMES = ((11, "Morning"), (14, "Midday"), (24, "Afternoon"))


def edition_due(now: Any = None) -> tuple[str, dict[str, Any]] | None:
    """The latest edition whose hour has passed today, as (key, payload).

    Only the LATEST: a worker that starts at 23:00 files the afternoon edition,
    not all three. The key is per day and hour, so the edition is queued once
    however often the loop runs; its window starts at the previous edition, so
    the morning edition carries the night.
    """
    from datetime import UTC, datetime, timedelta
    from zoneinfo import ZoneInfo

    s = settings()
    tz = ZoneInfo(s.edition_timezone)
    local = (now or datetime.now(UTC)).astimezone(tz)
    hours = sorted(set(s.edition_hours))
    passed = [h for h in hours if h <= local.hour]
    if not passed:
        return None
    hour = passed[-1]
    at = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    i = hours.index(hour)
    prev = (
        at.replace(hour=hours[i - 1]) if i > 0 else (at - timedelta(days=1)).replace(hour=hours[-1])
    )
    name = next(n for limit, n in EDITION_NAMES if hour < limit)
    payload = {
        "edition": name,
        "when": f"{at:%a %b} {at.day}",
        # An hour of overlap: a story matched just before the boundary but
        # after the previous edition's query is not lost. slack_posts stops
        # anything from appearing twice.
        "since": (prev - timedelta(hours=1)).astimezone(UTC).isoformat(),
    }
    return f"edition:{at:%Y-%m-%d}:{hour:02d}", payload


async def _sweep_summarize() -> None:
    """Enqueue one summarise job per posting interval. Nothing else will.

    Same time-bucket key as `_sweep_maintenance`, for the same reason: many
    loop iterations and many workers all try, and only the first insert wins.
    The bucket is the posting interval, so the batch is submitted just after
    the interval's cards have gone out.
    """
    interval_s = max(60.0, settings().slack_post_interval_hours * 3600.0)
    bucket = int(time.time() // interval_s)
    await queue.enqueue("summarize", f"summarize:{bucket}", priority=PRIORITY_BACKFILL)


async def _sweep_digest() -> None:
    """Enqueue the day's digest once the local clock passes the digest hour.

    Keyed on the LOCAL DATE, so the ON CONFLICT is what makes this fire once a
    day no matter how often the loop spins -- there is no cron here, the same
    way there is no scheduler process for collection.

    The date key alone is not sufficient memory, because `purge_done` deletes
    the finished job row; `daily_digests` is the durable half, checked inside
    the stage itself.
    """
    from techtrend.deliver import digest

    if not settings().digest_enabled or not digest.is_due():
        return
    day = digest.local_day()
    await queue.enqueue(
        "digest",
        f"digest:{day.isoformat()}",
        payload={"day": day.isoformat()},
        priority=PRIORITY_BACKFILL,
    )


async def _sweep_weekly() -> None:
    """Enqueue the weekly roundup once its Friday hour has passed.

    Rides the `digest` stage with `kind: weekly`, so no new stage name -- a
    changed stage list makes the boot script start a second worker. Keyed by
    the week's end date; the `daily_digests` ledger, under its own channel
    key, is what stops a second post after the job row is purged.
    """
    from datetime import UTC, datetime, timedelta

    from techtrend.deliver import report

    if not settings().digest_enabled:
        return
    _, until = report.week_window()
    # Only in the two days after the week closes: a worker restarted the
    # following Thursday must not file last week's roundup late.
    if datetime.now(UTC) - until > timedelta(days=2):
        return
    day = until.astimezone(report.tz()).date()
    await queue.enqueue(
        "digest",
        f"weekly:{day.isoformat()}",
        payload={"kind": "weekly", "day": day.isoformat()},
        priority=PRIORITY_BACKFILL,
    )


async def _run_worker(stages: list[str], concurrency: int) -> None:
    unknown = set(stages) - HANDLERS.keys()
    if unknown:
        raise typer.BadParameter(f"unknown stage(s): {', '.join(sorted(unknown))}")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    sem = asyncio.Semaphore(concurrency)
    telemetry.log.info("worker.start", stages=stages, concurrency=concurrency)

    sweep = None
    if "collect" in stages:
        from techtrend.shared.collect import worker as collect_worker

        sweep = collect_worker.sweep_due

    do_maintenance = "maintenance" in stages
    do_digest = "digest" in stages
    do_summarize = "summarize" in stages
    do_hourly = "hourly" in stages
    do_brief = "brief" in stages
    do_jobwatch = "jobwatch" in stages

    while not stop.is_set():
        if sweep is not None:
            # The scheduler is the `next_check_at` column; this is its only reader.
            await sweep()
        if do_maintenance:
            await _sweep_maintenance()
        if do_digest:
            await _sweep_digest()
            await _sweep_weekly()
        if do_summarize:
            await _sweep_summarize()
        if do_hourly:
            await _sweep_hourly()
        if do_brief:
            await _sweep_brief()
        if do_jobwatch:
            await _sweep_jobwatch()
        jobs = await queue.claim(stages, batch=concurrency)
        if not jobs:
            # Graceful shutdown: stop claiming, let in-flight jobs finish.
            try:
                await asyncio.wait_for(stop.wait(), timeout=settings().worker_poll_idle_s)
            except TimeoutError:
                pass
            continue
        await asyncio.gather(*(_run_one(j, sem) for j in jobs))

    telemetry.log.info("worker.stop")


async def _run_one(job: queue.Job, sem: asyncio.Semaphore) -> None:
    async with sem:
        with telemetry.span("job", stage=job.stage, key=job.key):
            try:
                with telemetry.JOB_TIME.labels(stage=job.stage).time():
                    await HANDLERS[job.stage](job)
                await queue.complete(job.id)
                telemetry.JOBS.labels(stage=job.stage, outcome="done").inc()
            except queue.FatalError as e:
                await queue.fail(
                    queue.Job(
                        job.id, job.stage, job.key, job.payload, job.max_attempts, job.max_attempts
                    ),
                    str(e),
                )
                telemetry.JOBS.labels(stage=job.stage, outcome="fatal").inc()
            except Exception as e:  # noqa: BLE001 - the loop must survive any handler
                telemetry.log.exception("job.failed", stage=job.stage, key=job.key)
                await queue.fail(job, repr(e))
                telemetry.JOBS.labels(stage=job.stage, outcome="retry").inc()


if __name__ == "__main__":
    app()
