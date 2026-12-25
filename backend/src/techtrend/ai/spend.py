"""What the AI calls cost, and the daily stop.

The account ran dry on 2026-12-18 and again on 2026-12-25, and nothing here
could say what had used it: tokens went to in-memory counters that a restart
clears. Every call now adds to one row per day, stage and model, and spending
stops at `ai_daily_budget_usd` (UTC day). That covers judging, summaries and
everything sent through `ai/gemini.py`; the one-a-day digest, the weekly
roundup and answers to a person are counted but not stopped.

Judging is most of the volume and the least missed, so it stops first, at
`ai_judge_budget_share`: a busy news day must not cost the day's briefs.

Counting must never break the call it counts. A failed write is logged, and a
total that cannot be read counts as within budget.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import text

from techtrend.platform.config import settings
from techtrend.platform.db import session_scope
from techtrend.platform.telemetry import log

# USD per million tokens (input, output), platform.claude.com, 2026-12-25.
PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-sonnet": (2.00, 10.00),
}
# Haiku 5.5 costs five times as much once a prompt passes this many tokens.
LONG_PROMPT = 100_000
LONG_FACTOR = 5
SEARCH_USD = 0.01
BATCH_FACTOR = 0.5

_ADD = text("""
    INSERT INTO ai_usage (day, stage, model, calls, input_tokens, output_tokens, searches, cost_usd)
    VALUES (:day, :stage, :model, 1, :tin, :tout, :searches, :cost)
    ON CONFLICT (day, stage, model) DO UPDATE SET
        calls = ai_usage.calls + 1,
        input_tokens = ai_usage.input_tokens + excluded.input_tokens,
        output_tokens = ai_usage.output_tokens + excluded.output_tokens,
        searches = ai_usage.searches + excluded.searches,
        cost_usd = ai_usage.cost_usd + excluded.cost_usd
""")
_TODAY = text("SELECT coalesce(sum(cost_usd), 0) FROM ai_usage WHERE day = :day")


class BudgetReached(Exception):
    """Today's AI budget is spent. Not retryable until the day changes."""


def cost(model: str, tin: int, tout: int, *, searches: int = 0, batch: bool = False) -> float:
    """USD for one call. An unknown model is priced as the dearest one here."""
    rates = next((p for name, p in PRICES.items() if model.startswith(name)), None)
    pin, pout = rates or max(PRICES.values())
    if model.startswith("claude-haiku-5-5") and tin > LONG_PROMPT:
        pin, pout = pin * LONG_FACTOR, pout * LONG_FACTOR
    tokens = (tin * pin + tout * pout) / 1_000_000
    return tokens * (BATCH_FACTOR if batch else 1) + searches * SEARCH_USD


def billed_model(asked: str, answered: str = "") -> str:
    """Who is paid. The gateway answers most Gemini requests with Claude."""
    if answered.startswith("claude"):
        return answered
    return settings().gemini_billed_as or asked


async def record(
    stage: str, model: str, tin: int, tout: int, *, searches: int = 0, batch: bool = False
) -> None:
    if settings().ai_fake:
        return
    usd = cost(model, tin, tout, searches=searches, batch=batch)
    try:
        async with session_scope() as s:
            await s.execute(
                _ADD,
                {
                    "day": datetime.now(UTC).date(),
                    "stage": stage,
                    "model": model,
                    "tin": tin,
                    "tout": tout,
                    "searches": searches,
                    "cost": usd,
                },
            )
    except Exception as e:  # noqa: BLE001 - counting never breaks the call
        log.warning("ai.usage_not_recorded", stage=stage, error=type(e).__name__)


async def spent_today() -> float:
    try:
        async with session_scope() as s:
            return float((await s.execute(_TODAY, {"day": datetime.now(UTC).date()})).scalar_one())
    except Exception as e:  # noqa: BLE001 - see the module docstring
        log.warning("ai.usage_unreadable", error=type(e).__name__)
        return 0.0


async def within_budget(share: float = 1.0) -> bool:
    limit = settings().ai_daily_budget_usd
    if settings().ai_fake or limit <= 0:
        return True
    return await spent_today() < limit * share


async def check() -> None:
    if not await within_budget():
        log.error("ai.budget_reached", limit=settings().ai_daily_budget_usd)
        raise BudgetReached(f"today's AI budget of ${settings().ai_daily_budget_usd:.2f} is spent")
