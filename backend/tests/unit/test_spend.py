"""What AI calls cost, the daily stop, and which stories are worth scoring.

No test here calls a model or a database.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from techtrend.ai import claude, gemini, spend
from techtrend.platform import queue
from techtrend.platform.config import Settings
from techtrend.shared.judge import worker as judge_worker
from techtrend.topic import worker as topic_worker

HAIKU = "claude-haiku-5-5"


def _settings(**kw: Any) -> SimpleNamespace:
    base = {
        "ai_fake": False,
        "ai_daily_budget_usd": 3.0,
        "ai_judge_budget_share": 0.6,
        "gemini_billed_as": "",
    }
    return SimpleNamespace(**{**base, **kw})


def _spent(monkeypatch: pytest.MonkeyPatch, usd: float, **kw: Any) -> None:
    async def spent() -> float:
        return usd

    monkeypatch.setattr(spend, "spent_today", spent)
    monkeypatch.setattr(spend, "settings", lambda: _settings(**kw))


# ---------------------------------------------------------------- prices


def test_haiku_5_5_costs_a_tenth_of_4_5() -> None:
    new = spend.cost(HAIKU, 10_000, 1_000)
    assert new == pytest.approx(0.0015)
    assert spend.cost("claude-haiku-4-5", 10_000, 1_000) == pytest.approx(new * 10)


def test_a_long_prompt_moves_to_the_dearer_rate() -> None:
    assert spend.cost(HAIKU, 100_000, 0) == pytest.approx(0.01)
    assert spend.cost(HAIKU, 200_000, 0) == pytest.approx(0.10)


def test_a_batch_halves_tokens_and_not_searches() -> None:
    assert spend.cost(HAIKU, 1_000_000, 0, batch=True) == pytest.approx(0.25)
    assert spend.cost(HAIKU, 0, 0, searches=8, batch=True) == pytest.approx(0.08)


def test_an_unknown_model_is_not_free() -> None:
    assert spend.cost("something-new", 1_000_000, 0) >= spend.cost(HAIKU, 1_000_000, 0)


def test_the_gateway_answer_is_billed_to_claude(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spend, "settings", lambda: _settings(gemini_billed_as=HAIKU))
    assert spend.billed_model("gemini-3.5-flash", "gemini-3.5-flash") == HAIKU
    assert spend.billed_model("gemini-3.5-flash", "claude-haiku-4-5") == "claude-haiku-4-5"


# ---------------------------------------------------------------- the limit


@pytest.mark.asyncio
async def test_judging_stops_before_the_briefs_do(monkeypatch: pytest.MonkeyPatch) -> None:
    _spent(monkeypatch, 2.0)
    assert not await spend.within_budget(0.6)
    await spend.check()  # the briefs may still run


@pytest.mark.asyncio
async def test_the_limit_reaches_gemini_callers_as_depleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The brief code already stops on Depleted. A new type would be retried."""
    _spent(monkeypatch, 3.0)
    with pytest.raises(gemini.Depleted):
        await gemini._check_budget()


@pytest.mark.asyncio
async def test_zero_means_no_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    _spent(monkeypatch, 500.0, ai_daily_budget_usd=0)
    await spend.check()


@pytest.mark.asyncio
async def test_a_broken_counter_never_breaks_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> Any:
        raise RuntimeError("database is down")

    monkeypatch.setattr(spend, "session_scope", broken)
    monkeypatch.setattr(spend, "settings", lambda: _settings())
    await spend.record("judge", HAIKU, 1, 1)
    assert await spend.spent_today() == 0.0


# ---------------------------------------------------------------- call shape


def test_haiku_5_5_gets_effort_and_room_to_think() -> None:
    """It thinks by default and the thinking counts toward max_tokens: with
    the 400 tokens Haiku 4.5 needed, a summary could come back empty."""
    assert claude._effort_kwargs(HAIKU, "low") == {"output_config": {"effort": "low"}}
    assert claude._max_tokens(HAIKU, plain=400, thinking=3000) == 3000


def test_haiku_4_5_still_gets_neither() -> None:
    assert claude._effort_kwargs("claude-haiku-4-5", "low") == {}
    assert claude._max_tokens("claude-haiku-4-5", plain=400, thinking=3000) == 400


@pytest.mark.asyncio
async def test_a_search_call_is_counted_with_its_searches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[Any, ...]] = []

    async def record(stage: str, model: str, tin: int, tout: int, **kw: Any) -> None:
        seen.append((stage, model, tin, tout, kw["searches"]))

    monkeypatch.setattr(spend, "record", record)
    monkeypatch.setattr(spend, "settings", lambda: _settings(gemini_billed_as=HAIKU))
    usage = {"promptTokenCount": 900, "candidatesTokenCount": 80, "thoughtsTokenCount": 20}
    await gemini._count({"usageMetadata": usage}, "gemini-x", stage="research", searches=7)
    assert seen == [("research", HAIKU, 900, 100, 7)]


# ------------------------------------------------- only stories that matched


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    first = one_or_none

    def all(self) -> list[Any]:
        return self._rows


@pytest.mark.asyncio
async def test_asking_twice_uses_one_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Judging enqueues match again, and match asks for judging. The shared
    key is what stops that from going round."""
    keys: list[tuple[str, str]] = []

    async def enqueue(stage: str, key: str, payload: Any, **kw: Any) -> None:
        keys.append((stage, key))

    monkeypatch.setattr(queue, "enqueue", enqueue)
    session: Any = object()
    await topic_worker._ask_judge(7, session=session)
    await topic_worker._ask_judge(7, session=session, priority=200)
    assert set(keys) == {("judge", "judge:story:7")}


def test_matched_only_is_the_default() -> None:
    s = Settings()
    assert s.judge_matched_only
    assert 0 < s.ai_judge_budget_share < 1
    assert s.ai_daily_budget_usd > 0


@pytest.mark.asyncio
async def test_a_story_over_the_limit_is_left_unjudged(monkeypatch: pytest.MonkeyPatch) -> None:
    story = SimpleNamespace(id=1, created_at=None, subject_key=None, judged_at=None)
    article = SimpleNamespace(id=1, title="t", text_key=None, authority=1.0)
    replies = iter([_Result([story]), _Result([article]), _Result([])])

    class _Session:
        async def execute(self, *a: Any, **k: Any) -> _Result:
            return next(replies, _Result([]))

    class _Scope:
        async def __aenter__(self) -> _Session:
            return _Session()

        async def __aexit__(self, *a: Any) -> None:
            return None

    async def no(share: float = 1.0) -> bool:
        return False

    def never() -> Any:
        raise AssertionError("the model was called over the limit")

    monkeypatch.setattr(judge_worker, "session_scope", _Scope)
    monkeypatch.setattr(spend, "within_budget", no)
    monkeypatch.setattr(judge_worker, "client", never)
    await judge_worker.run(queue.Job(1, "judge", "judge:story:1", {"story_id": 1}, 0, 5))
