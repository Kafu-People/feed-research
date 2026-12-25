"""The daily post of only what is new: matching, rendering, and the run.

The examples are real repeats from the channel in December 2026.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from techtrend.ai import gemini
from techtrend.deliver import brief, brief_changes, brief_memory, brief_shadow
from techtrend.deliver.brief_memory import Fact, Held, Memory, Outcome, Update
from techtrend.platform.config import settings

TODAY = date(2026, 12, 24)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TT_SLACK_BRIEF_CHANNEL", "C0BRIEFS001")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    settings.cache_clear()
    yield
    settings.cache_clear()


def fact(entity: str = "Mindrift", event: str = "pauses new sign-ups", **kw: Any) -> Fact:
    base: dict[str, Any] = {
        "topic": "aigigwork",
        "text": "New sign-ups are paused in five countries.",
        "kind": "risk",
        "event_date": date(2026, 12, 22),
        "says_changed": "reopened",
    }
    return Fact(entity=entity, event=event, **(base | kw))


async def told(**kw: Any) -> Fact:
    f = fact(**({"event_date": date(2026, 12, 15)} | kw))
    f.first_seen = f.last_seen = f.posted_on = date(2026, 12, 15)
    await brief_memory.embed_facts([f])
    return f


def judge(monkeypatch: pytest.MonkeyPatch, rows: Any) -> list[str]:
    """Answer every judge call with `rows`; returns the prompts it got."""
    seen: list[str] = []

    async def fake(system: str, user: str, *, model: str | None = None) -> tuple[str, int, int]:
        seen.append(user)
        if isinstance(rows, Exception):
            raise rows
        return json.dumps(rows), 1, 1

    monkeypatch.setattr(brief_memory.gemini, "write", fake)
    return seen


# ---------------------------------------------------------------- matching


async def test_a_repeat_under_a_later_date_is_held_back(monkeypatch: pytest.MonkeyPatch) -> None:
    old = await told()
    seen = judge(monkeypatch, [{"id": "N1", "verdict": "known", "of": "F1"}])
    out = await Memory([old]).classify([fact()], TODAY)
    assert out.quiet
    assert out.held[0].match is old
    assert old.last_seen == TODAY and old.posted_on == date(2026, 12, 15)
    assert "F1: [Mindrift]" in seen[0]


async def test_an_update_needs_a_newer_date(monkeypatch: pytest.MonkeyPatch) -> None:
    """14% one day and 4% the next is a different source, not a change."""
    verdict = [{"id": "N1", "verdict": "update", "of": "F1", "was": "closed", "now": "open"}]
    judge(monkeypatch, verdict)
    for when in (None, date(2026, 12, 15), date(2026, 12, 1)):
        old = await told()
        out = await Memory([old]).classify([fact(event_date=when)], TODAY)
        assert out.quiet, when
        assert "no newer date" in out.held[0].reason

    old = await told()
    out = await Memory([old]).classify([fact(text="Sign-ups are open again.")], TODAY)
    assert [(u.was, u.now) for u in out.updates] == [("closed", "open")]
    # Moved, not copied: tomorrow is compared with what was said today.
    assert old.text == "Sign-ups are open again."
    assert old.event_date == date(2026, 12, 22) and old.posted_on == TODAY


@pytest.mark.parametrize(("was", "now"), [("", "153 roles open"), ("a", ""), ("same", "same")])
async def test_an_update_must_say_what_changed(
    monkeypatch: pytest.MonkeyPatch, was: str, now: str
) -> None:
    """The first replay posted "153 roles confirmed still open" as a change."""
    row = {"id": "N1", "verdict": "update", "of": "F1", "was": was, "now": now}
    judge(monkeypatch, [row])
    out = await Memory([await told()]).classify([fact()], TODAY)
    assert out.quiet and "nothing changed" in out.held[0].reason


async def test_a_change_needs_the_report_to_say_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mercor's $60-$90 and $54-$111 were two job lists, not a new rate."""
    row = {"id": "N1", "verdict": "update", "of": "F1", "was": "$60-$90", "now": "$54-$111"}
    judge(monkeypatch, [row])
    old = await told()
    out = await Memory([old]).classify([fact(says_changed="")], TODAY)
    assert out.quiet and "nothing shows it changed" in out.held[0].reason
    assert old.posted_on == date(2026, 12, 15)

    moved = await told(deadline=date(2026, 12, 30))
    later = fact(says_changed="", deadline=date(2027, 1, 15))
    assert len((await Memory([moved]).classify([later], TODAY)).updates) == 1


def test_an_action_not_told_before_is_proof() -> None:
    paused = fact("Mercor", "pauses projects", text="Projects are paused.", says_changed="")
    seen = fact("Mercor", "handles cyberattack", says_changed="")
    assert brief_memory._proven(seen, paused, "most projects resumed")
    assert not brief_memory._proven(seen, paused, "projects still paused, 40 affected")
    assert not brief_memory._proven(seen, paused, "$54-$111 per hour")
    old = fact("Mistral", "releases Mistral 5", kind="release", says_changed="")
    new = fact("Mistral", "releases Voxtral 3.1", kind="release", says_changed="")
    assert brief_memory._proven(new, old, "Voxtral 3.1")


def test_the_words_that_tell_of_a_change_must_be_in_the_report() -> None:
    row = {"entity": "Mercor", "event": "sets pay", "text": "Pays $50."}
    report = "Mercor pays $54-$111 per hour. It **raised its rate** from $40 to $50."
    old = fact("Mercor", "posts roles", text="Pays $40.")
    for said, ok in (
        ("raised its rate from $40 to $50", True),
        ("Mercor pays $54-$111 per hour", False),
        ("cut its rate from $60", False),
        ("", False),
    ):
        got = brief_memory.to_fact(row | {"changed": said}, "t", report)
        assert got is not None and brief_memory._proven(got, old, "$50") is ok, said


def test_the_same_action_in_another_word_is_not_proof() -> None:
    """Mindrift "paused" sign-ups after we had said it "stopped" them."""
    old = fact(event="stopped accepting new sign-ups", text="Closed in five countries.")
    again = fact(says_changed="signups paused from Kenya and Nigeria")
    assert not brief_memory._proven(again, old, "paused new sign-ups")
    assert brief_memory._proven(again, old, "sign-ups reopened in Kenya")


def test_a_change_of_date_or_word_order_is_not_a_change() -> None:
    was = "paused in Kenya, Bangladesh and Nigeria on November 12, 2026"
    assert not brief_memory._differs(was, "paused in Kenya, Nigeria, Bangladesh on 2026-12-15")
    assert brief_memory._differs(was, "open again in Kenya since December 15")
    assert brief_memory._differs("pays $40 an hour", "pays $50 an hour")


async def test_an_old_change_found_late_is_not_news(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {"id": "N1", "verdict": "update", "of": "F1", "was": "closed", "now": "open"}
    judge(monkeypatch, [row])
    old = await told(kind="opening", event_date=date(2026, 10, 1))
    late = fact(kind="opening", event_date=date(2026, 10, 29))
    assert (await Memory([old]).classify([late], TODAY)).quiet


async def test_a_change_already_told_by_a_second_record_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DeepSeek's 1214 version was "changed" on 2026-12-15 and again on the 16th."""
    row = {"id": "N1", "verdict": "update", "of": "F2", "was": "closed", "now": "open"}
    judge(monkeypatch, [row])
    twin = await told(event_date=date(2026, 12, 22))
    older = await told(text="Sign-ups in five countries are paused.")
    out = await Memory([twin, older]).classify([fact()], TODAY)
    assert out.quiet and out.held[0].match is twin


async def test_the_topic_that_brought_a_change_is_not_called_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {"id": "N1", "verdict": "update", "of": "F1", "was": "closed", "now": "open"}
    judge(monkeypatch, [row])
    out = await Memory([await told(topic="cards")]).classify([fact(topic="redteam")], TODAY)
    assert brief_changes.quiet_topics(out, info()) == ["aigigwork"]


async def test_the_second_look_corrects_the_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    judge(monkeypatch, [{"id": 1, "is": "background"}, {"id": 2, "is": "opening"}])
    count = fact(entity="OpenTrain", event="lists 808 jobs", kind="opening")
    round_ = fact(entity="Ixana", event="raises Series A funding", kind="opening")
    missed = fact(entity="Begun", event="opens a role", kind="opening")
    await brief_memory.review([count, round_, missed])
    # No answer for the third: the first look stands.
    assert [f.kind for f in (count, round_, missed)] == ["background", "change", "opening"]


def test_a_link_is_named_after_the_site_it_opens() -> None:
    f = fact(url="https://www.begun.com/jobs", source="X/Twitter")
    assert "<https://www.begun.com/jobs|begun.com>" in brief_changes._bullet(f)


async def test_background_and_undated_news_are_held_but_undated_openings_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    judge(monkeypatch, [])
    items = [
        fact(entity="A", kind="background"),
        fact(entity="B", kind="change", event_date=None),
        fact(entity="C", kind="opening", event_date=None),
    ]
    memory = Memory()
    out = await memory.classify(items, TODAY)
    assert [f.entity for f in out.new] == ["C"]
    assert {h.finding.entity for h in out.held} == {"A", "B"}
    assert items[0] not in memory.facts  # a statistic is not worth remembering


async def test_two_topics_reporting_one_event_post_it_once(monkeypatch: pytest.MonkeyPatch) -> None:
    judge(
        monkeypatch,
        [{"id": "N1", "verdict": "new"}, {"id": "N2", "verdict": "known", "of": "N1"}],
    )
    out = await Memory().classify([fact(), fact(topic="opportunity-radar")], TODAY)
    assert len(out.new) == 1 and len(out.held) == 1


@pytest.mark.parametrize("of", ["", "F9", "N1", "N7"])
async def test_a_known_verdict_without_a_real_match_is_posted(
    monkeypatch: pytest.MonkeyPatch, of: str
) -> None:
    """Hiding news is the worse mistake, so an unsupported verdict posts."""
    judge(monkeypatch, [{"id": "N1", "verdict": "known", "of": of}])
    out = await Memory([await told()]).classify([fact()], TODAY)
    assert len(out.new) == 1


async def test_a_failed_judge_only_holds_near_identical_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    judge(monkeypatch, RuntimeError("down"))
    other = fact(event="opens a coding project in Brazil", text="Coders earn $60 an hour.")
    out = await Memory([await told()]).classify([fact(), other], TODAY)
    assert [f.event for f in out.new] == ["opens a coding project in Brazil"]
    assert len(out.held) == 1


async def test_nothing_to_compare_costs_no_model_call(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = judge(monkeypatch, [])
    out = await Memory().classify([fact()], TODAY)
    assert len(out.new) == 1 and seen == []


async def test_history_and_expired_items_are_not_news(monkeypatch: pytest.MonkeyPatch) -> None:
    judge(monkeypatch, [])
    old = fact(entity="Remotasks", event_date=date(2026, 8, 16))
    day = date(2026, 11, 1)
    opening = fact(entity="HUMXN", kind="opening", event_date=day, still_open=True)
    expired = fact(entity="Gray Swan", kind="opening", deadline=date(2026, 12, 23))
    memory = Memory()
    out = await memory.classify([old, opening, expired], TODAY)
    assert [f.entity for f in out.new] == ["HUMXN"]
    # Remembered, so tomorrow it is known; but never counted as told.
    assert old in memory.facts and old.posted_on is None


async def test_an_old_opening_needs_the_report_to_say_it_is_open() -> None:
    """Mercor's projects of 2026-11-24 were "new" on 2026-12-24."""
    posted = date(2026, 11, 24)
    old = fact("Mercor", "posts 24 projects", kind="opening", event_date=posted)
    out = await Memory().classify([old], TODAY)
    assert out.quiet and "does not say it is still open" in out.held[0].reason

    still = fact("Mercor", "posts 24 projects", kind="opening", event_date=posted, still_open=True)
    assert (await Memory().classify([still], TODAY)).new == [still]
    ancient = fact(kind="opening", event_date=date(2026, 9, 1), still_open=True)
    assert (await Memory().classify([ancient], TODAY)).quiet


async def test_an_opening_held_as_old_is_told_once_it_is_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    judge(
        monkeypatch,
        [
            {"id": "N1", "verdict": "known", "of": "F1"},
            {"id": "N2", "verdict": "known", "of": "F1"},
        ],
    )
    posted = date(2026, 11, 24)
    never = await told(kind="opening", event_date=posted)
    never.posted_on = None
    again = [fact(kind="opening", event_date=posted, still_open=True) for _ in range(2)]
    memory = Memory([never])
    out = await memory.classify(again, TODAY)
    assert len(out.new) == 1 and out.new[0] is never and never.posted_on == TODAY
    assert len(out.held) == 1 and len(memory.facts) == 1


def test_still_open_must_be_a_quote_from_the_report() -> None:
    row = {"entity": "Mercor", "event": "posts projects", "text": "Pays $45.", "kind": "opening"}
    report = "24 listings posted. **Applications are\nstill open**. Sign-ups are no longer open."
    for said, ok in (
        ("Applications are still open", True),
        ("rolling applications", False),
        ("24 listings posted", False),
        ("Sign-ups are no longer open", False),
    ):
        got = brief_memory.to_fact(row | {"still_open": said}, "t", report)
        assert got is not None and got.still_open is ok
    got = brief_memory.to_fact(row, "t", report)
    assert got is not None and not got.still_open


@pytest.mark.parametrize(
    "name", ["unnamed", "Unnamed company", "(unknown)", "N/A", "Not specified"]
)
def test_a_missing_company_name_is_never_shown(name: str) -> None:
    row = {"entity": name, "event": "hires senior software engineers", "text": "$80 an hour."}
    got = brief_memory.to_fact(row, "t", "")
    assert got is not None and got.entity == "Hires senior software engineers"
    real = brief_memory.to_fact(row | {"entity": "Unknown Worlds"}, "t", "")
    assert real is not None and real.entity == "Unknown Worlds"


async def test_a_told_opening_comes_back_once_before_it_closes() -> None:
    f = await told(kind="opening", deadline=date(2026, 12, 26))
    memory = Memory([f])
    assert (await memory.classify([], TODAY)).reminders == [f]
    assert (await memory.classify([], date(2026, 12, 25))).reminders == []


# --------------------------------------------------------------- extraction


def test_an_invented_link_is_dropped() -> None:
    d = {"entity": "A", "event": "b", "text": "c", "url": "https://x.com/1", "kind": "odd"}
    f = brief_memory.to_fact(d, "t", "a report with no links")
    assert f is not None and f.url == "" and f.kind == "change"
    f = brief_memory.to_fact(d, "t", "see <https://x.com/1|X>")
    assert f is not None and f.url == "https://x.com/1"


@pytest.mark.parametrize("raw", ["no json", "[{]", '{"a": 1}'])
def test_unusable_model_output_is_none_not_empty(raw: str) -> None:
    """None is "could not read"; [] is "nothing happened". The post says which."""
    assert brief_memory.parse_list(raw) is None
    assert brief_memory.parse_list("```json\n[]\n```") == []


async def test_a_report_that_cannot_be_read_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(system: str, user: str, *, model: str | None = None) -> tuple[str, int, int]:
        return ("sorry" if "Topic: bad" in user else "[]"), 1, 1

    monkeypatch.setattr(brief_memory.gemini, "write", fake)
    out, failed = await brief_changes.decide(Memory(), {"good": "r", "bad": "r"}, TODAY)
    assert out.quiet and failed == ["bad"]


# ---------------------------------------------------------------- rendering


def info(**kw: Any) -> brief_changes.DayInfo:
    return brief_changes.DayInfo(**({"today": TODAY, "topics": ["aigigwork", "redteam"]} | kw))


def dump(blocks: list[Any]) -> str:
    return json.dumps(blocks, ensure_ascii=False)


def test_the_post_puts_earning_first_and_names_the_quiet_topics() -> None:
    out = Outcome(
        new=[fact(), fact(entity="Begun <x>", kind="opening", label="EARLY")],
        updates=[Update(fact(entity="Mercor"), "projects paused", "projects resume")],
    )
    text, blocks, rest = brief_changes.day_post(out, info())
    body = dump(blocks)
    assert text == "Briefs, Thu Dec 24: 2 new · 1 changed"
    assert body.index("Ways to earn") < body.index("Changed since") < body.index("Watch out")
    assert "Begun &lt;x&gt;" in body
    assert "projects resume (before: projects paused)" in body
    assert "Nothing new: redteam" in body
    assert rest == []


def test_a_quiet_day_is_one_line_but_failures_are_still_named() -> None:
    _, blocks, _ = brief_changes.day_post(Outcome(), info(failed=["redteam"]))
    assert "Nothing new today" in dump(blocks)
    assert "Could not be checked today: redteam" in dump(blocks)


async def test_long_days_spill_into_the_thread_within_slack_limits() -> None:
    long = "x & y " * 40
    out = Outcome(
        new=[fact(entity=f"C{i}", text=long, kind="opening") for i in range(30)],
        held=[Held(fact(entity=f"H{i}"), "already told") for i in range(60)],
    )
    spy = Spy()
    await brief_changes.post_day(spy, "C0", out, info())
    assert spy.threads[0] is None and set(spy.threads[1:]) == {"1.0"}
    assert "18 more in the thread" in dump(spy.blocks[0])
    everything = "".join(dump(b) for b in spy.blocks)
    assert all(f"*C{i}:*" in everything for i in range(30))
    assert all(f"*H{i}:*" in everything for i in range(60))
    assert [p for b in spy.blocks for p in brief.slack_problems(b)] == []


# ---------------------------------------------------------------------- run


class Spy:
    def __init__(self, fail: bool = False) -> None:
        self.blocks: list[Any] = []
        self.threads: list[str | None] = []
        self.fail = fail

    async def post(
        self, channel: str, text: str, blocks: Any = None, thread_ts: Any = None, **kw: Any
    ) -> str:
        if self.fail:
            raise RuntimeError("slack down")
        self.blocks.append(blocks)
        self.threads.append(thread_ts)
        return f"{len(self.blocks)}.0"


ROWS = [SimpleNamespace(name=n, prompt="p") for n in ("a", "b", "c", "d")]


class Run:
    """run_day with the database and the models replaced."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, day: date = TODAY) -> None:
        self.claimed: list[str] = []
        self.released: list[str] = []
        self.researched: list[str] = []
        self.saved = 0
        self.reports: list[str] = []
        self.taken: set[str] = set()
        self.errors: dict[str, Exception] = {}

        async def claim(name: str) -> Any:
            assert not self.researched, "every claim comes before any research"
            if name in self.taken:
                return brief._UNSET
            self.claimed.append(name)
            return None

        async def release(name: str, prev: Any) -> None:
            self.released.append(name)

        async def research(client: Any, name: str, prompt: str, **kw: Any) -> Any:
            self.researched.append(name)
            if name in self.errors:
                raise self.errors[name]
            return 8, brief.Report("text", "", [], 8)

        async def post_report(client: Any, name: str, report: Any, today: date) -> list[Any]:
            assert self.saved, "the day's post goes out before the full reports"
            self.reports.append(name)
            return []

        async def load() -> Memory:
            return Memory()

        async def save(memory: Memory, today: date) -> None:
            self.saved += 1

        async def write(*a: Any, **kw: Any) -> tuple[str, int, int]:
            return "[]", 1, 1

        monkeypatch.setattr(brief, "_claim", claim)
        monkeypatch.setattr(brief, "_release", release)
        monkeypatch.setattr(brief, "_research", research)
        monkeypatch.setattr(brief, "_post_report", post_report)
        monkeypatch.setattr(Memory, "load", load)
        monkeypatch.setattr(Memory, "save", save)
        monkeypatch.setattr(brief_memory.gemini, "write", write)
        monkeypatch.setattr(brief_changes.quality, "today_local", lambda: day)


async def test_a_day_is_one_post(monkeypatch: pytest.MonkeyPatch) -> None:
    run, spy = Run(monkeypatch), Spy()
    assert await brief_changes.run_day(spy, ROWS) == 32
    assert len(spy.blocks) == 1 and run.saved == 1
    assert run.released == [] and run.reports == []


async def test_monday_adds_the_full_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Run(monkeypatch, day=date(2026, 12, 21))
    await brief_changes.run_day(Spy(), ROWS)
    assert run.reports == ["a", "b", "c", "d"]


async def test_a_second_run_of_the_day_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    run, spy = Run(monkeypatch), Spy()
    run.taken = {"a", "b", "c", "d"}
    assert await brief_changes.run_day(spy, ROWS) == 0
    assert spy.blocks == [] and run.researched == []


async def test_a_failed_post_is_not_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Run(monkeypatch)
    with pytest.raises(RuntimeError):
        await brief_changes.run_day(Spy(fail=True), ROWS)
    assert run.saved == 0 and sorted(run.released) == ["a", "b", "c", "d"]


async def test_one_busy_topic_does_not_cost_the_day(monkeypatch: pytest.MonkeyPatch) -> None:
    run, spy = Run(monkeypatch), Spy()
    run.errors = {"b": gemini.Transient("busy")}
    await brief_changes.run_day(spy, ROWS)
    assert run.released == ["b"]
    assert "Could not be checked today: b" in dump(spy.blocks[0])


async def test_no_report_at_all_goes_back_to_the_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    run, spy = Run(monkeypatch), Spy()
    run.errors = {n: gemini.Depleted("no credits") for n in "abcd"}
    with pytest.raises(gemini.Depleted):
        await brief_changes.run_day(spy, ROWS)
    assert spy.blocks == [] and sorted(run.released) == ["a", "b", "c", "d"]
    assert "d" not in run.researched  # stopped at the first billing error


async def test_the_search_cap_counts_topics_still_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TT_BRIEF_MAX_PER_DAY", "16")
    settings.cache_clear()
    run = Run(monkeypatch)
    assert await brief_changes.run_day(Spy(), ROWS) <= 16
    assert len(run.released) == 2


# ------------------------------------------------------------------- routing


@pytest.mark.parametrize(
    ("mode", "payload", "want"),
    [
        ("cards", {}, ["card a guarded", "card b guarded"]),
        ("changes", {}, ["day a,b"]),
        # Asked for by name: the report, even though the day's post ran.
        ("changes", {"name": "a"}, ["card a unguarded"]),
        ("cards", {"name": "a"}, ["card a guarded"]),
    ],
)
async def test_the_mode_decides_who_posts(
    monkeypatch: pytest.MonkeyPatch, mode: str, payload: dict[str, Any], want: list[str]
) -> None:
    monkeypatch.setenv("TT_BRIEF_MODE", mode)
    settings.cache_clear()
    rows = ROWS[:1] if payload else ROWS[:2]
    calls: list[str] = []

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *a: Any) -> None: ...

        async def execute(self, *a: Any) -> Any:
            return SimpleNamespace(all=lambda: rows)

    async def one(client: Any, name: str, prompt: str, *, guard: bool = True) -> int:
        calls.append(f"card {name} {'guarded' if guard else 'unguarded'}")
        return 0

    async def day(client: Any, due: list[Any]) -> int:
        calls.append("day " + ",".join(r.name for r in due))
        return 0

    monkeypatch.setattr(brief, "session_scope", Session)
    monkeypatch.setattr(brief, "client_for_run", Spy)
    monkeypatch.setattr(brief, "_one", one)
    monkeypatch.setattr(brief_changes, "run_day", day)
    await brief.run(SimpleNamespace(payload=payload))  # type: ignore[arg-type]
    assert calls == want


# -------------------------------------------------------------------- shadow


def test_the_shadow_refuses_the_live_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TT_DATABASE_URL", "postgresql+asyncpg://u:p@localhost/techtrend")
    settings.cache_clear()
    with pytest.raises(SystemExit):
        brief_shadow.check_database()
    monkeypatch.setenv("TT_DATABASE_URL", "postgresql+asyncpg://u:p@localhost/techtrend_shadow")
    settings.cache_clear()
    brief_shadow.check_database()


def test_only_brief_cards_are_read_back() -> None:
    def msg(header: str) -> dict[str, Any]:
        return {
            "ts": "1798146993.871909",
            "text": "aigigwork: Expert work pays more",
            "blocks": [
                {"type": "header", "text": {"text": header}},
                {"type": "section", "text": {"text": "body"}},
            ],
        }

    # Slack gives the emoji back as its name.
    card = brief_shadow.as_card(msg(":bar_chart: aigigwork — Thu Dec 24"))
    assert card is not None
    assert (card.topic, card.day, card.card) == ("aigigwork", TODAY, "body")
    assert brief_shadow.as_card(msg("AI-data vendor job boards")) is None
    assert brief_shadow.as_card({"ts": "1.0", "text": "hello"}) is None
