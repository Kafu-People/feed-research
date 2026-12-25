"""Try the daily post on what the live channel really posted. Posts nothing.

The live bot already puts every topic's full report in a thread. This reads
those threads, so the new post is judged on the same input as the cards beside
it and costs no extra searches. It only ever READS Slack; the result goes to
files, and what it remembers goes to a separate database.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.engine import make_url

from techtrend.deliver import brief_changes, brief_memory
from techtrend.deliver.brief import DryRunClient
from techtrend.deliver.brief_memory import Memory
from techtrend.deliver.slack import SlackClient
from techtrend.platform.config import settings

_CARD = re.compile(r"^(?:📊|:bar_chart:)")


@dataclass
class Posted:
    """One live card and the report in its thread."""

    topic: str
    day: date
    ts: str
    card: str
    report: str = ""


def check_database() -> None:
    """Refuse the live database: this test must not fill the live memory."""
    name = make_url(settings().database_url).database or ""
    if not name.endswith("_shadow"):
        raise SystemExit(f"brief-shadow needs a database named *_shadow, not {name!r}")


def _text(msg: dict[str, Any]) -> str:
    return "\n".join(
        b["text"]["text"] for b in msg.get("blocks") or [] if b.get("type") == "section"
    )


def as_card(msg: dict[str, Any]) -> Posted | None:
    head = next((b for b in msg.get("blocks") or [] if b.get("type") == "header"), None)
    if head is None or not _CARD.match(head["text"]["text"]):
        return None
    when = datetime.fromtimestamp(float(msg["ts"]), UTC)
    return Posted(
        topic=str(msg.get("text") or "").split(":", 1)[0],
        day=when.astimezone(ZoneInfo(settings().brief_timezone)).date(),
        ts=str(msg["ts"]),
        card=_text(msg),
    )


async def cards(client: SlackClient, first: date, last: date) -> list[Posted]:
    tz = ZoneInfo(settings().brief_timezone)
    oldest = datetime.combine(first, time(), tz).timestamp()
    latest = datetime.combine(last + timedelta(days=1), time(), tz).timestamp()
    channel = settings().slack_brief_channel or ""
    msgs = await client.history(channel, oldest, latest)
    return sorted((c for m in msgs if (c := as_card(m))), key=lambda c: c.ts)


async def add_reports(client: SlackClient, posted: list[Posted]) -> None:
    channel = settings().slack_brief_channel or ""
    gate = asyncio.Semaphore(4)

    async def one(p: Posted) -> None:
        async with gate:
            thread = await client.replies(channel, p.ts, limit=50)
        # The bot's own report only; a person's reply is not part of it.
        p.report = "\n\n".join(_text(m) for m in thread[1:] if m.get("bot_id"))

    await asyncio.gather(*(one(p) for p in posted))


async def seed(first: date, last: date) -> int:
    """Remember what the cards of these days said, as already told."""
    memory = await Memory.load()
    by_day: dict[date, list[str]] = {}
    for c in await cards(SlackClient(), first, last):
        by_day.setdefault(c.day, []).append(f"## {c.topic}\n{c.card}")
    gate = asyncio.Semaphore(settings().gemini_concurrency)

    async def one(day: date, texts: list[str]) -> list[brief_memory.Fact]:
        async with gate:
            got = await brief_memory.extract("cards", "\n\n".join(texts), day)
        if got is None:
            raise RuntimeError(f"could not read the cards of {day}")
        for f in got:
            f.first_seen = f.last_seen = f.posted_on = day
        return got

    facts = [f for fs in await asyncio.gather(*(one(d, t) for d, t in by_day.items())) for f in fs]
    await brief_memory.embed_facts(facts)
    memory.facts += facts
    for day in by_day:
        await memory.save(day)
    return len(facts)


async def shadow_days(days: list[date], out_dir: Path) -> AsyncIterator[str]:
    """Each day through the new pipeline, oldest first; one result line each.

    Reading the reports does not depend on memory, so every day is read at
    once. Comparing does, so that part goes day by day.
    """
    client = SlackClient()
    gate = asyncio.Semaphore(settings().gemini_concurrency)

    async def read(day: date) -> tuple[list[Posted], Any]:
        posted = await cards(client, day, day)
        await add_reports(client, posted)
        reports = {p.topic: f"{p.card}\n\n{p.report}" for p in posted}
        return posted, await brief_memory.extract_all(reports, day, gate)

    todo = [d for d in sorted(days) if not (out_dir / f"{d}.md").exists()]
    for d in sorted(set(days) - set(todo)):
        yield f"{d}: already done"
    reading = {d: asyncio.create_task(read(d)) for d in todo}
    memory = await Memory.load()
    for day in todo:
        posted, (found, failed) = await reading[day]
        if not posted:
            yield f"{day}: the live channel has no brief cards"
            continue
        out = await brief_changes.compare(memory, found, failed, day)
        info = brief_changes.DayInfo(day, [p.topic for p in posted], failed)
        dry = DryRunClient(out_dir / "raw" / day.isoformat())
        await brief_changes.post_day(dry, "C0DRYRUN", out, info)
        (out_dir / f"{day}.md").write_text(_page(day, dry.posts, posted), encoding="utf-8")
        await memory.save(day)
        problems = [p for post in dry.posts for p in post["problems"]]
        yield (
            f"{day}: {len(posted)} cards -> 1 post, {len(out.new)} new, "
            f"{len(out.updates)} changed, {len(out.reminders)} closing soon, "
            f"{len(out.held)} held back, failed={failed}, slack problems={problems}"
        )


def _page(day: date, posts: list[dict[str, Any]], posted: list[Posted]) -> str:
    from techtrend.deliver.brief import _as_markdown

    parts = [f"# {day}: the new post\n", _as_markdown(posts[0])]
    if posts[1:]:
        parts.append("\n# In its thread\n")
        parts += [_as_markdown(p) for p in posts[1:]]
    parts.append(f"\n# What the live channel posted that day ({len(posted)} cards)\n")
    parts += [f"## {p.topic}\n\n{p.card}\n" for p in posted]
    return "\n".join(parts)
