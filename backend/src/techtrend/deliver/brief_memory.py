"""What the briefs have already said, and whether a finding is news.

Each report is reduced to findings: one event, who it concerns, when. Each
finding is compared with everything remembered and becomes one of:

- new:    the reader has not been told this;
- update: a known event moved, and a LATER dated source says so;
- known:  said before, in any words, by any topic, under any date.

Events are matched by who and what, never by date, because the dates drift:
one Mindrift pause was reported as 2026-11-12, 2026-12-05 and 2026-12-15.

The model proposes; the rules here decide. A "known" verdict must name a real
remembered event, and an "update" needs a newer date, because the figures
swing with whichever source a day's search happened to find (the remote-job
share was 4% on 2026-12-23 and 14% on 2026-12-24). When in doubt: post it.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select

from techtrend.ai import gemini
from techtrend.deliver.models import BriefFact
from techtrend.platform import telemetry
from techtrend.platform.config import settings
from techtrend.platform.db import session_scope
from techtrend.shared.read.embed import embed_async

KINDS = ("opening", "risk", "change", "release", "background")
LABELS = ("EARLY", "SPREADING", "CROWDED")
# Older than this when first found is history, not news.
MAX_AGE_DAYS = {"opening": 14, "risk": 14, "change": 14, "release": 14, "background": 0}
# An opening found late can still be applied to, but only when the report says
# it is still open: a Mercor posting of 2026-11-24 was "new" on 2026-12-24.
MAX_AGE_STILL_OPEN = 60
REMIND_DAYS = 3
JUDGE_BATCH = 12
# Used only when the model's verdict is missing: near-identical wording about
# the same company is a repeat, anything less is posted.
SAME_WITHOUT_JUDGE = 0.93
SAME_STORY = 0.8  # with the same company and the same day as well
TEXT_MAX = 240


@dataclass
class Fact:
    topic: str
    entity: str
    event: str
    text: str
    kind: str
    label: str = ""
    event_date: date | None = None
    deadline: date | None = None
    source: str = ""
    url: str = ""
    # Said by today's report, so never stored.
    still_open: bool = False
    says_changed: str = ""  # the words that say so
    vec: list[float] = field(default_factory=list)
    id: int | None = None
    first_seen: date | None = None
    last_seen: date | None = None
    posted_on: date | None = None
    reminded_on: date | None = None

    @property
    def embedding_text(self) -> str:
        return f"{self.entity}: {self.event}. {self.text}"


@dataclass
class Update:
    fact: Fact
    was: str
    now: str


@dataclass
class Held:
    finding: Fact
    reason: str
    match: Fact | None = None


@dataclass
class Outcome:
    new: list[Fact] = field(default_factory=list)
    updates: list[Update] = field(default_factory=list)
    held: list[Held] = field(default_factory=list)
    reminders: list[Fact] = field(default_factory=list)

    @property
    def quiet(self) -> bool:
        return not (self.new or self.updates or self.reminders)


# ------------------------------------------------------------- model output


def parse_list(raw: str) -> list[dict[str, Any]] | None:
    """The JSON array in a model's reply, or None when there is none."""
    m = re.search(r"\[.*\]", raw, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except ValueError:
        return None
    return [x for x in d if isinstance(x, dict)] if isinstance(d, list) else None


async def ask_list(system: str, user: str) -> list[dict[str, Any]] | None:
    """One retry: a truncated or chatty reply is usually a one-off."""
    for _ in range(2):
        raw, _, _ = await gemini.write(system, user, model=settings().gemini_write_model)
        if (out := parse_list(raw)) is not None:
            return out
    return None


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _str(value: Any, n: int = TEXT_MAX) -> str:
    s = " ".join(str(value or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


# ------------------------------------------------------------------ extract

_EXTRACT = """You read a research report and list the EVENTS in it, for a reader
who is told each event only once.

An event HAPPENED at one moment: before it, something was not true; after it,
it was. Examples: a named role, project, program, contest or platform opened;
sign-ups closed in a country; a company changed its pay, policy or payment
method; a funding round, layoff, lawsuit, outage or security incident; a model
was released.

Everything else is "background", even when the report prints a recent date next
to it, because that date only says when someone looked:
- how many roles are open, or which companies are hiring in general;
- typical, average or advertised pay, market size, growth, any percentage;
- how a platform works, what it requires, which countries it accepts;
- complaints and risks that have been known for a long time;
- advice, predictions, comparisons.

Return ONLY a JSON array, at most 12 items, events first. [] if none.
{"entity": "...", "event": "...", "text": "...", "kind": "opening",
 "date": "YYYY-MM-DD", "deadline": null, "source": "...", "url": "",
 "label": "EARLY", "still_open": "",
 "changed": ""}

- entity: the company or platform it happened to. Several: separate by ", ".
  When the report names no company, the job title or the program's name, for
  example "Senior Software Engineer". Never "unnamed" or "unknown".
- event: 3 to 8 words naming what happened, with no date and no figures, for
  example "pauses new sign-ups in five countries".
- text: ONE plain sentence of at most 200 characters with the detail that
  matters: pay, who can apply, amounts. Reader: a smart adult who reads
  English as a second language. No idioms, no hype. No date in it.
- kind: "opening" (ONE specific thing the reader can apply to, join or enter
  for money), "risk" (an event that can cost the reader money or access),
  "release" (a new AI model), "change" (any other event), or "background".
- date: the day the event happened or the opening was first posted. null when
  the report does not say. A date such as "as of", "read on" or "listed on"
  is NOT the day it happened: use null. Never guess today's date.
- deadline: the last day to act, only when the report states one.
- source: the publisher the report names for it, else "".
- url: copied exactly from the report, else "".
- label: EARLY, SPREADING or CROWDED if the report gives one, else "".
- still_open: for an opening only: the words of the report, copied exactly,
  that say THIS opening still accepts people now, for example "applications
  are still open". "" when the report only says that it was posted.
- changed: the words of the report, copied exactly, that say something is
  different from before, for example "raised its rate from $40 to $50" or
  "reopened sign-ups in Brazil". "" when the report only describes how things
  are now, such as what a company pays or offers.
Write ONLY what the report says. Two sentences about one event are one item."""


_NO_NAME = re.compile(
    r"\W*(?:an? |the )?(?:(?:un(?:named|known|specified|disclosed|identified)|anonymous|various"
    r"|multiple|several)(?: (?:compan(?:y|ies)|employers?|clients?|platforms?|startups?))?"
    r"|not (?:named|specified|stated|disclosed|given)|none|null|n/?a)\W*",
    re.I,
)


def _flat(s: str) -> str:
    """Words only: a quote loses the links, bold and dashes around it."""
    s = re.sub(r"<[^|>\s]+\|([^>]*)>", r"\1", s)
    return " ".join(re.findall(r"[a-z0-9$€%][a-z0-9$€%.,']*(?<![.,'])", s.lower()))


def _quote(value: Any, report: str) -> str:
    """The quoted words, or "" when the report does not contain them."""
    quote = _flat(str(value or ""))
    return quote if len(quote) >= 8 and quote in _flat(report) else ""


_OPEN = re.compile(r"\b(open|accept\w*|available|hiring|recruit\w*|rolling|ongoing)\b")
_SHUT = re.compile(r"\b(not|no longer|clos\w*|paus\w*|stopp?\w*|reopen\w*)\b")


_CHANGED = re.compile(
    r"\b(rais(?:ed|es|ing)|cut|cuts|cutting|increas\w+|decreas\w+|reduc\w+|lowered|rose|fell"
    r"|dropped|doubled|halved|reopen\w*|resum\w+|clos(?:ed|es|ing)|paus(?:e|ed|es|ing)|stopp\w+"
    r"|stops|ended|ends|extend\w*|expand\w*|postpon\w+|delay\w*|moved|replac\w+|chang(?:ed|es)"
    r"|updated|switch\w+|suspend\w*|lifted|restored|remov\w+|add(?:ed|s)|approv\w+|reject\w+"
    r"|dismiss\w*|settl\w+|ruled|acquir\w+|launch(?:ed|es)|releas(?:ed|es)|cancel\w+|withdr\w+"
    r"|narrow\w+|eliminat\w+|merg(?:ed|es|ing)|relaunch\w*|revamp\w*|redesign\w*|agreed"
    r"|laid off|shut down|winding down|no longer|previously|formerly)\b"
)


# Different words for one action: "paused" is not news after "stopped".
_SAME_ACTION = (
    ("paus", "stop", "clos", "suspen", "shut", "end", "wind", "no long", "cancel", "withd"),
    ("reopen", "resum", "restor", "lift", "relaunch"),
    ("settl", "agree"),
    ("rais", "increas", "rose", "doubl"),
    ("cut", "decreas", "reduc", "lower", "fell", "drop", "halv"),
)


def _actions(text: str) -> set[str]:
    """What happened, according to `text`; nothing for a plain description."""
    found = set()
    for word in _CHANGED.findall(text.lower()):
        group = next((g[0] for g in _SAME_ACTION if word.startswith(g)), word[:5])
        found.add(group)
    return found


def _says_open(value: Any, report: str) -> bool:
    """A quote that is really in the report, and really says "open".

    "listings posted as of April 14" was once given as the proof.
    """
    quote = _quote(value, report)
    return bool(quote and _OPEN.search(quote) and not _SHUT.search(quote))


def to_fact(d: dict[str, Any], topic: str, report: str) -> Fact | None:
    entity, event, text = _str(d.get("entity"), 120), _str(d.get("event"), 120), _str(d.get("text"))
    if not (entity and event and text):
        return None
    if _NO_NAME.fullmatch(entity):
        entity = event[0].upper() + event[1:]  # what it is, when nobody is named
    kind = str(d.get("kind") or "").lower()
    label = str(d.get("label") or "").upper()
    url = str(d.get("url") or "").strip()
    return Fact(
        topic=topic,
        entity=entity,
        event=event,
        text=text,
        kind=kind if kind in KINDS else "change",
        label=label if label in LABELS else "",
        event_date=_day(d.get("date")),
        deadline=_day(d.get("deadline")),
        source=_str(d.get("source"), 60),
        # A link the report does not contain was invented.
        url=url if url.startswith(("https://", "http://")) and url in report else "",
        still_open=_says_open(d.get("still_open"), report),
        says_changed=_quote(d.get("changed"), report),
    )


# A second look, because the first one is generous: asked only "is this an
# event?", the same model rejects the job counts and pay averages it had just
# listed as openings (replay of 2026-12-17 to 2026-12-24).
_REVIEW = """Each numbered item below is about to be sent to a reader as NEWS.
The reader looks for new paid work: AI training, evaluation, red-teaming,
bounties and software jobs. Decide what each item really is:

- "opening": ONE named role, project, program, contest or platform that the
  reader can apply to, join or enter. Not a count of open roles ("lists 808
  jobs"), not what a company pays or accepts in general, not a funding round.
- "risk": something that happened and can cost workers money or access:
  sign-ups closed, hiring stopped, a breach, a layoff, a scam campaign.
- "release": a new AI model came out.
- "change": any other thing that happened on one day: a funding round, a
  lawsuit, a settlement, a new policy, a new pay rate at one named company.
- "background": everything else. Counts, medians, averages, percentages and
  trends; how a platform works, pays or accepts people; a prediction or
  something only "expected"; "no announcement was made"; advice.

Return ONLY a JSON array with one object per item:
{"id": 1, "is": "background"}"""

_FUNDING = re.compile(
    r"\b(raise[sd]?|raising|funding|series [a-h]|seed round|stealth|valuation)\b", re.I
)


async def review(facts: list[Fact]) -> None:
    """Correct each finding's kind in place. A failed review changes nothing."""
    asked = [f for f in facts if f.kind != "background"]
    if not asked:
        return
    lines = [f"{n}. [{f.entity}] {f.event} -- {f.text}" for n, f in enumerate(asked, start=1)]
    rows = await ask_list(_REVIEW, "\n".join(lines))
    kinds = {str(r.get("id")): str(r.get("is") or "").lower() for r in rows or []}
    for n, f in enumerate(asked, start=1):
        if (kind := kinds.get(str(n), "")) in KINDS:
            f.kind = kind
        if f.kind == "opening" and _FUNDING.search(f.event):
            f.kind = "change"  # money for the company is not work for the reader


async def extract(topic: str, report: str, today: date) -> list[Fact] | None:
    """The events in one report; None when the model gave nothing usable."""
    user = f"Today's date is {today.isoformat()}. Topic: {topic}.\n\nREPORT:\n{report[:60000]}"
    rows = await ask_list(_EXTRACT, user)
    if rows is None:
        return None
    facts = [f for d in rows if (f := to_fact(d, topic, report)) is not None]
    try:
        await review(facts)
    except Exception:  # noqa: BLE001 - the first look stands
        telemetry.log.exception("brief.review_failed", name=topic)
    return facts


async def extract_all(
    reports: dict[str, str], today: date, gate: asyncio.Semaphore | None = None
) -> tuple[dict[str, list[Fact]], list[str]]:
    """Every report's events, and the topics whose report could not be read."""
    gate = gate or asyncio.Semaphore(settings().gemini_concurrency)

    async def one(topic: str, report: str) -> list[Fact] | None:
        async with gate:
            try:
                return await extract(topic, report, today)
            except Exception:  # noqa: BLE001 - this topic, not the day
                telemetry.log.exception("brief.extract_failed", name=topic)
                return None

    got = await asyncio.gather(*(one(t, r) for t, r in reports.items()))
    found: dict[str, list[Fact]] = {}
    failed: list[str] = []
    for topic, facts in zip(reports, got, strict=True):
        if facts is None:
            failed.append(topic)
        else:
            found[topic] = facts
    return found, failed


async def embed_facts(facts: list[Fact]) -> None:
    if facts:
        vecs = await embed_async([f.embedding_text for f in facts])
        for f, v in zip(facts, vecs, strict=True):
            f.vec = v


# ------------------------------------------------------------------ compare

_JUDGE = """You decide whether a reader has already been told something.

You get NEW ITEMS, each with an id (N1, N2, ...), and for each the EARLIER
ITEMS (F1, F2, ...) that look similar. For every new item return one verdict:

- "known": an earlier item, or a new item with a LOWER number, reports the same
  event. The same event is the same company and the same thing happening to
  it, even when the words, the date, the amounts or the list of companies
  differ. A less detailed or more detailed version of it is still "known".
- "update": the same event as an earlier item, AND something real happened
  since: pay changed, it reopened, it closed, a deadline moved, a court
  decided. NOT an update: a different figure from another source, more detail,
  or a confirmation that it is still so. Those are "known".
- "new": none of the listed items reports this event. A different role,
  project, contest, lawsuit or model at the same company is "new". A named
  role or project is "new" when the earlier item only says the company hires
  or accepts people in general. Stopping something is never the same event as
  starting something else.

If you are not sure, answer "new".

Return ONLY a JSON array with one object per new item:
{"id": "N1", "why": "both: sign-ups paused in five countries",
 "verdict": "known", "of": "F3", "was": "", "now": ""}
- why: first, in at most 12 words, what the two items share or how they differ.
- of: the id of the matching item; "" when new.
- was, now: for an update only. The state before and the state after, each at
  most 100 characters, for example "sign-ups closed in Brazil" and "sign-ups
  open again in Brazil". If you cannot write both, it is not an update."""


def _names(entity: str) -> set[str]:
    parts = re.split(r",|/|&|\band\b|\(|\)", entity.lower())
    return {re.sub(r"[^a-z0-9]+", "", p) for p in parts} - {""}


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na, nb = sum(x * x for x in a) ** 0.5, sum(x * x for x in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def is_old(f: Fact, today: date) -> bool:
    if f.event_date is None or (f.deadline and f.deadline >= today):
        return False
    late_ok = f.kind == "opening" and f.still_open
    days = MAX_AGE_STILL_OPEN if late_ok else MAX_AGE_DAYS[f.kind]
    return f.event_date < today - timedelta(days=days)


class Memory:
    """The remembered facts, held in memory for one run.

    Nothing is written until `save`, which the caller runs AFTER the post
    succeeded: a day that failed to post must not count as told.
    """

    def __init__(self, facts: Iterable[Fact] = ()) -> None:
        self.facts = list(facts)

    def candidates(self, f: Fact, k: int = 8) -> list[Fact]:
        """The likeliest matches: same company first, then nearest in meaning."""
        names = _names(f.entity)
        scored = []
        for old in self.facts:
            sim = cosine(f.vec, old.vec)
            shared = bool(names & _names(old.entity))
            if shared or sim >= 0.7:
                scored.append((sim + (0.15 if shared else 0.0), old))
        scored.sort(key=lambda x: -x[0])
        return [old for _, old in scored[:k]]

    async def classify(self, findings: list[Fact], today: date) -> Outcome:
        out = Outcome()
        await embed_facts(findings)
        live = []
        for f in findings:
            if f.kind == "background":
                out.held.append(Held(f, "background, not an event"))
            elif f.deadline and f.deadline < today:
                out.held.append(Held(f, "deadline has passed"))
            else:
                live.append(f)
        # One company's findings side by side, so two topics reporting one
        # event are usually judged in the same call.
        live.sort(key=lambda f: (f.entity.lower(), f.event.lower()))
        for i in range(0, len(live), JUDGE_BATCH):
            await self._judge(live[i : i + JUDGE_BATCH], today, out)
        out.reminders = self._closing_soon(today, out)
        return out

    async def _judge(self, batch: list[Fact], today: date, out: Outcome) -> None:
        refs: dict[str, Fact] = {}
        ids: dict[int, str] = {}
        shown: dict[str, set[str]] = {}
        lines = []
        for n, f in enumerate(batch, start=1):
            nid = f"N{n}"
            shown[nid] = set()
            lines.append(f"\n{nid}: {_line(f)}")
            for old in self.candidates(f):
                fid = ids.setdefault(id(old), f"F{len(ids) + 1}")
                refs[fid] = old
                shown[nid].add(fid)
                lines.append(f"  {fid}: {_line(old)}")
        verdicts: dict[str, dict[str, Any]] = {}
        if refs or len(batch) > 1:
            try:
                rows = await ask_list(_JUDGE, "\n".join(lines).strip())
            except Exception:  # noqa: BLE001 - the wording check below stands in
                telemetry.log.exception("brief.judge_failed", items=len(batch))
                rows = None
            verdicts = {str(r.get("id")): r for r in rows or []}

        landed: dict[str, Fact] = {}  # where each N ended up, for N -> N matches
        for n, f in enumerate(batch, start=1):
            nid = f"N{n}"
            v = verdicts.get(nid)
            match, verdict = self._resolve(f, nid, v, refs, shown[nid], landed)
            if match is None:
                self._add_new(f, today, out)
                landed[nid] = f
                continue
            landed[nid] = match
            match.last_seen = today
            if match.posted_on is None and _late_opening(f, today):
                # Held back as too old before, so the reader never saw it.
                _move(match, f, today)
                match.kind, match.label = f.kind, f.label
                out.new.append(match)
                continue
            if verdict == "update" and match.posted_on == today:
                verdict = "known"  # already in today's post
            was, now = (_str((v or {}).get(k), 120) for k in ("was", "now"))
            if verdict == "update" and not _newer(f, match):
                out.held.append(Held(f, "told differently, but no newer date", match))
            elif verdict == "update" and not (_recent(f, today) and _differs(was, now)):
                out.held.append(Held(f, "told differently, but nothing changed", match))
            elif verdict == "update" and not _proven(f, match, now):
                out.held.append(Held(f, "told differently, but nothing shows it changed", match))
            elif verdict == "update" and (twin := self._told_as(f, match)):
                twin.last_seen = today
                out.held.append(Held(f, "already told", twin))
            elif verdict == "update":
                _move(match, f, today)
                out.updates.append(Update(match, was, now))
            else:
                out.held.append(Held(f, "already told", match))

    def _told_as(self, f: Fact, match: Fact) -> Fact | None:
        """Another record that already told this change.

        Memory can hold one story twice (two reports, worded differently);
        an update to the older record was then posted again the next day.
        """
        for old in self.candidates(f):
            if old is match or old.posted_on is None or old.event_date != f.event_date:
                continue
            shared = _names(f.entity) & _names(old.entity)
            if f.event_date and shared and cosine(f.vec, old.vec) >= SAME_STORY:
                return old
        return None

    def _resolve(
        self,
        f: Fact,
        nid: str,
        v: dict[str, Any] | None,
        refs: dict[str, Fact],
        shown: set[str],
        landed: dict[str, Fact],
    ) -> tuple[Fact | None, str]:
        """The verdict after checking it. No match means new."""
        if v is None:
            for old in self.candidates(f, 1):
                if cosine(f.vec, old.vec) >= SAME_WITHOUT_JUDGE:
                    return old, "known"
            return None, "new"
        verdict = str(v.get("verdict") or "").lower()
        if verdict not in ("known", "update"):
            return None, "new"
        of = str(v.get("of") or "")
        # Only an item it was shown, or an earlier one in this same list.
        match = refs.get(of) if of in shown else landed.get(of)
        if match is None:
            telemetry.log.info("brief.verdict_without_match", item=nid, of=of, entity=f.entity)
            return None, "new"
        return match, verdict

    def _add_new(self, f: Fact, today: date, out: Outcome) -> None:
        f.first_seen = f.last_seen = today
        self.facts.append(f)
        if is_old(f, today):
            why = f"happened on {f.event_date}, too long ago to be news"
            if f.kind == "opening" and not f.still_open:
                why = f"opened on {f.event_date}, and the report does not say it is still open"
            out.held.append(Held(f, why))
            return
        if f.event_date is None and f.kind != "opening":
            # An opening without a date can still be applied to; company news
            # without one is nearly always an old story told again.
            out.held.append(Held(f, "the report gives no date for it"))
            return
        f.posted_on = today
        out.new.append(f)

    def _closing_soon(self, today: date, out: Outcome) -> list[Fact]:
        """Openings told earlier that close within REMIND_DAYS. Once each."""
        hits = []
        for f in self.facts:
            if (
                f.kind == "opening"
                and f.deadline
                and today <= f.deadline <= today + timedelta(days=REMIND_DAYS)
                and f.posted_on
                and f.posted_on < today
                and f.reminded_on is None
            ):
                f.reminded_on = today
                hits.append(f)
        return hits

    # --------------------------------------------------------------- storage

    @classmethod
    async def load(cls) -> Memory:
        async with session_scope() as s:
            rows = (await s.execute(select(BriefFact))).scalars().all()
            return cls(
                Fact(
                    **{c: getattr(r, c) for c in _COLUMNS},
                    vec=[float(x) for x in r.embedding],
                    id=r.id,
                )
                for r in rows
            )

    async def save(self, today: date) -> None:
        """Write everything seen today, new rows and moved ones alike."""
        async with session_scope() as s:
            for f in self.facts:
                if f.last_seen != today and f.reminded_on != today:
                    continue
                values = {c: getattr(f, c) for c in _COLUMNS} | {"embedding": f.vec}
                if f.id is None:
                    row = BriefFact(**values)
                    s.add(row)
                    await s.flush()
                    f.id = row.id
                elif (known := await s.get(BriefFact, f.id)) is not None:
                    for c, v in values.items():
                        setattr(known, c, v)


_COLUMNS = (
    "topic", "entity", "event", "text", "kind", "label", "event_date", "deadline",
    "source", "url", "first_seen", "last_seen", "posted_on", "reminded_on",
)  # fmt: skip


def _line(f: Fact) -> str:
    when = f"{f.event_date}" if f.event_date else "no date"
    due = f"; deadline {f.deadline}" if f.deadline else ""
    return f"[{f.entity}] {f.event} -- {f.text} ({when}{due})"


def _move(old: Fact, f: Fact, today: date) -> None:
    """Make the remembered fact say what today's post says."""
    old.topic = f.topic
    old.text, old.posted_on = f.text, today
    old.event_date = f.event_date
    old.deadline = f.deadline or old.deadline
    old.source, old.url = f.source or old.source, f.url or old.url
    old.vec = f.vec


def _late_opening(f: Fact, today: date) -> bool:
    """An opening the report confirms is open, and that may be posted."""
    return f.kind == "opening" and f.still_open and not is_old(f, today)


def _recent(f: Fact, today: date) -> bool:
    """A change is news for two weeks, whatever kind of thing changed."""
    return f.event_date is None or f.event_date >= today - timedelta(days=MAX_AGE_DAYS["change"])


_FILLER = re.compile(
    r"\d{4}-\d{2}-\d{2}|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
    r"(?:\s+\d{1,2})?(?:,?\s+\d{4})?\b|\b(?:on|as|of|in|and|the|since|until)\b",
    re.I,
)


def _differs(was: str, now: str) -> bool:
    """Do the two states say different things once dates and order are gone?

    "Paused in Kenya and Nigeria on Nov 12" and "paused in Nigeria and Kenya on
    Dec 15" is one pause, reported twice.
    """
    a, b = (set(re.findall(r"[a-z0-9$%.]+", _FILLER.sub(" ", s.lower()))) for s in (was, now))
    return bool(a and b and a != b)


def _deadline_moved(f: Fact, old: Fact) -> bool:
    return bool(f.deadline and old.deadline and f.deadline != old.deadline)


def _proven(f: Fact, old: Fact, now: str) -> bool:
    """Did something happen, or do two reports only describe it differently?

    Mercor's red-team pay "changed" from $60-$90 to $54-$111 on 2026-12-24:
    two reports had seen two job lists. Proof is a moved deadline, or an
    action the reader has not been told: "resumed" after "paused".
    """
    if _deadline_moved(f, old):
        return True
    # A company's next model is news even though "released" was told before.
    told = set() if f.kind == "release" else _actions(f"{old.event}. {old.text}")
    return bool(_actions(f"{f.event}. {now}. {f.says_changed}") - told)


def _newer(f: Fact, old: Fact) -> bool:
    """Is `f` dated after everything known about `old`?

    An undated earlier item is compared with the day it was last told, so an
    old article found late cannot pass for a change.
    """
    if _deadline_moved(f, old):
        return True
    if f.event_date is None:
        return False
    floor = old.event_date or old.posted_on or old.first_seen
    return floor is None or f.event_date > floor
