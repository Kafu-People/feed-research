"""The daily brief as ONE post: only what the reader has not been told.

Eight cards a day repeated themselves: over 192 cards up to 2026-12-24, half
said "No major changes" and still listed three points. Here every topic's
report feeds one post, grouped by what the reader can do with it. What was
held back, and why, is in the thread, so a wrong decision can be seen.

The full reports still exist: on Mondays each topic posts its card and
thread, and `/techtrend run <name>` gives one on any day.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from urllib.parse import urlsplit

from techtrend.ai import gemini
from techtrend.deliver import brief
from techtrend.deliver import brief_quality as quality
from techtrend.deliver.brief_memory import (
    LABELS,
    Fact,
    Held,
    Memory,
    Outcome,
    extract_all,
)
from techtrend.deliver.slack import Block
from techtrend.platform import telemetry
from techtrend.platform.config import settings
from techtrend.topic.match import blocked, searchable

SECTIONS = (
    ("opening", "💰 *Ways to earn*"),
    ("risk", "⚠️ *Watch out*"),
    ("change", "📰 *Company news*"),
    ("release", "🚀 *New models*"),
)
CHANNEL_MAX = 12  # lines in the channel; the rest go first in the thread
SECTION_CHARS = 2500
RESEARCH_AT_ONCE = 3
SEARCHES_PER_TOPIC = 8  # every topic on 2026-12-24 used exactly this
_BILLING = (gemini.QuotaExceeded, gemini.Depleted)


@dataclass
class DayInfo:
    today: date
    topics: list[str]
    failed: list[str] = field(default_factory=list)
    searches: int = 0
    sources: int = 0


def allowed(f: Fact) -> bool:
    """The gate every generated sentence passes before a channel."""
    t = f"{f.entity} {f.event} {f.text}"
    return not blocked(searchable(t, None, []), settings().block_terms)


async def decide(memory: Memory, reports: dict[str, str], today: date) -> tuple[Outcome, list[str]]:
    """What to say about today's reports. Changes `memory`, saves nothing."""
    found, failed = await extract_all(reports, today)
    return await compare(memory, found, failed, today), failed


async def compare(
    memory: Memory, found: dict[str, list[Fact]], failed: list[str], today: date
) -> Outcome:
    """The deciding half, for a caller that has already read the reports."""
    findings = [f for facts in found.values() for f in facts if allowed(f)]
    out = await memory.classify(findings, today)
    telemetry.log.info(
        "brief.changes_decided",
        findings=len(findings),
        new=len(out.new),
        updates=len(out.updates),
        held=len(out.held),
        failed=failed,
    )
    return out


# ------------------------------------------------------------------- render


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _tail(f: Fact) -> str:
    bits = []
    if f.event_date:
        bits.append(f"{f.event_date:%b} {f.event_date.day}")
    if f.deadline:
        bits.append(f"closes {f.deadline:%b} {f.deadline.day}")
    if f.url:
        # The site the link opens, not the publisher the report credited:
        # "begun.com" was shown as "X/Twitter".
        host = urlsplit(f.url).netloc.removeprefix("www.")
        bits.append(f"<{f.url}|{_esc(host)}>")
    elif f.source:
        bits.append(_esc(f.source))
    out = f" _({' · '.join(bits)})_" if bits else ""
    return out + (f"  `{f.label}`" if f.label else "")


def _bullet(f: Fact) -> str:
    return f"• *{_esc(f.entity)}:* {_esc(f.text)}{_tail(f)}"


def _order(f: Fact) -> tuple[int, int]:
    early = LABELS.index(f.label) if f.label else 1
    return early, -(f.event_date.toordinal() if f.event_date else 0)


def groups(out: Outcome) -> list[tuple[str, list[str]]]:
    """(heading, lines), most useful first."""
    res = []
    if out.reminders:
        res.append(("⏰ *Closing soon*", [_bullet(f) for f in out.reminders]))
    by_kind = {k: sorted((f for f in out.new if f.kind == k), key=_order) for k, _ in SECTIONS}
    res += [(head, [_bullet(f) for f in by_kind[k]]) for k, head in SECTIONS if by_kind[k]]
    if out.updates:
        lines = [
            f"• *{_esc(u.fact.entity)}:* {_esc(u.now)} (before: {_esc(u.was)}){_tail(u.fact)}"
            for u in out.updates
        ]
        # After what can be earned, before the general news.
        at = sum(1 for h, _ in res if h.startswith(("⏰", "💰")))
        res.insert(at, ("🔄 *Changed since we told you*", lines))
    return res


def _split(res: list[tuple[str, list[str]]], limit: int) -> tuple[list[Any], list[Any]]:
    top, rest, left = [], [], limit
    for head, lines in res:
        if lines[:left]:
            top.append((head, lines[:left]))
        if lines[left:]:
            rest.append((head, lines[left:]))
        left = max(0, left - len(lines))
    return top, rest


def _sections(res: list[tuple[str, list[str]]]) -> list[Block]:
    blocks: list[Block] = []
    for head, lines in res:
        cur = head
        for line in lines:
            if len(cur) + len(line) + 1 > SECTION_CHARS:
                blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": cur}})
                cur = line
            else:
                cur = f"{cur}\n{line}"
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": cur}})
    return blocks


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def quiet_topics(out: Outcome, info: DayInfo) -> list[str]:
    spoke = {f.topic for f in out.new} | {u.fact.topic for u in out.updates}
    spoke |= {f.topic for f in out.reminders}
    return [t for t in info.topics if t not in spoke and t not in info.failed]


def day_post(out: Outcome, info: DayInfo) -> tuple[str, list[Block], list[Any]]:
    """(notification text, channel blocks, groups that did not fit)."""
    day = f"{info.today:%a %b} {info.today.day}"
    top, rest = _split(groups(out), CHANNEL_MAX)
    if out.quiet:
        count = "nothing new today"
        body: list[Block] = [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"Nothing new today in {_count(len(info.topics), 'topic')}.",
                },
            }
        ]
    else:
        bits = [f"{len(out.new)} new"] if out.new else []
        if out.updates:
            bits.append(f"{len(out.updates)} changed")
        if out.reminders:
            bits.append(f"{len(out.reminders)} closing soon")
        count = " · ".join(bits)
        body = _sections(top)
    foot = []
    if not out.quiet and (quiet := quiet_topics(out, info)):
        foot.append(f"Nothing new: {', '.join(quiet)}")
    if info.failed:
        foot.append(f"*Could not be checked today: {', '.join(info.failed)}*")
    if rest:
        foot.append(f"{sum(len(lines) for _, lines in rest)} more in the thread 🧵")
    if info.searches:
        foot.append(f"{info.searches} searches · {info.sources} sources")
    blocks: list[Block] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": f"📌 Briefs, {day}: {count}", "emoji": True},
        },
        *body,
    ]
    if foot:
        blocks.append(
            {"type": "context", "elements": [{"type": "mrkdwn", "text": "\n".join(foot)}]}
        )
    return f"Briefs, {day}: {count}", blocks, rest


def held_line(h: Held) -> str:
    why = h.reason
    if h.match is not None:
        told = h.match.posted_on or h.match.first_seen
        said = h.match.text if len(h.match.text) <= 120 else h.match.text[:119].rstrip() + "…"
        why = f"{h.reason} ({told:%b} {told.day}: {said})" if told else h.reason
    return f"• *{_esc(h.finding.entity)}:* {_esc(h.finding.event)} — _{_esc(why)}_"


async def post_day(client: Any, channel: str, out: Outcome, info: DayInfo) -> str:
    """The post, then in its thread what did not fit and what was held back.

    Only the channel message can fail the day. The thread is detail.
    """
    text, blocks, rest = day_post(out, info)
    ts = str(await client.post(channel, text, blocks=blocks, unfurl=False))
    detail: list[tuple[str, list[str]]] = list(rest)
    if out.held:
        detail.append(
            (
                f"🗂️ *Held back: {_count(len(out.held), 'item')}*",
                [held_line(h) for h in out.held],
            )
        )
    sections = _sections(detail)
    for i in range(0, len(sections), 40):
        try:
            await client.post(
                channel,
                "More detail for today's brief",
                blocks=sections[i : i + 40],
                thread_ts=ts,
                unfurl=False,
            )
        except Exception:  # noqa: BLE001 - the day is posted
            telemetry.log.exception("brief.changes_thread_failed")
    return ts


# ---------------------------------------------------------------------- run


async def _research_all(
    client: Any, rows: list[Any], info: DayInfo
) -> tuple[dict[str, brief.Report], Exception | None]:
    """Every topic's report, RESEARCH_AT_ONCE at a time.

    One at a time took 16 minutes for eight topics on 2026-12-24, longer than
    the 15-minute job lease, and an expired lease means a second run.
    """
    s = settings()
    gate = asyncio.Semaphore(RESEARCH_AT_ONCE)
    got: dict[str, brief.Report] = {}
    errors: list[Exception] = []
    running = 0

    async def one(row: Any) -> None:
        nonlocal running
        async with gate:
            if any(isinstance(e, _BILLING) for e in errors):
                return  # no topic after a billing error can be researched
            # What is still running has not reported its searches yet, so it
            # counts at the usual price; the cap stays a cap.
            if info.searches + running * SEARCHES_PER_TOPIC >= s.brief_max_per_day:
                telemetry.log.warning("brief.budget_reached", spent=info.searches, skipped=row.name)
                return
            running += 1
            try:
                spent, report = await brief._research(client, row.name, row.prompt)
                info.searches += spent
                if report is not None:
                    got[row.name] = report
            except (*_BILLING, gemini.Transient) as e:
                errors.append(e)
            finally:
                running -= 1

    await asyncio.gather(*(one(r) for r in rows))
    # Watchlist order, not finishing order.
    return {r.name: got[r.name] for r in rows if r.name in got}, errors[0] if errors else None


async def run_day(client: Any, rows: list[Any]) -> int:
    """Research every due topic, then post what is new. Returns searches.

    Every topic is claimed BEFORE any research: a second run of the same day
    then finds nothing to do, instead of splitting one post into two. A topic
    with no report gives its day back, and so does every topic when the post
    itself fails.
    """
    channel = settings().slack_brief_channel
    assert channel is not None  # noqa: S101 - narrowed by configured()
    today = quality.today_local()
    claims = {r.name: await brief._claim(r.name) for r in rows}
    rows = [r for r in rows if claims[r.name] is not brief._UNSET]
    if not rows:
        return 0
    info = DayInfo(today=today, topics=[r.name for r in rows])
    held = set(info.topics)  # claims to give back if this goes wrong
    try:
        reports, error = await _research_all(client, rows, info)
        info.failed = [t for t in info.topics if t not in reports]
        info.sources = sum(len(r.sources) for r in reports.values())
        if not reports:
            if error is not None:
                raise error  # the queue's own backoff, as for cards
            return info.searches
        memory = await Memory.load()
        out, unread = await decide(memory, {t: r.full for t, r in reports.items()}, today)
        info.failed += unread
        await post_day(client, channel, out, info)
        held -= set(reports)
    finally:
        for name in held:
            await brief._release(name, claims[name])

    await memory.save(today)
    telemetry.log.info(
        "brief.changes_posted",
        topics=len(reports),
        new=len(out.new),
        updates=len(out.updates),
        held=len(out.held),
        searches=info.searches,
    )
    if today.weekday() == 0:  # the week's full reports, after the day's news
        for name, report in reports.items():
            await brief._post_report(client, name, report, today)
    return info.searches
