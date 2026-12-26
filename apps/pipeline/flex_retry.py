"""Pure SLA, backoff, and retry/fallback decision logic for Gemini Flex calls."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

FLEX_BACKOFF_SECONDS: tuple[int, ...] = (60, 120, 240, 300)
MIN_FLEX_CALL_BUDGET_SECONDS = 30
STANDARD_FALLBACK_RETRY_DELAY_SECONDS = 30

RetryActionName = Literal["retry_flex", "fallback_standard", "retry_standard", "fail"]


@dataclass(frozen=True, slots=True)
class RetryDecision:
    """Outcome returned by decide_retry_action."""

    action: RetryActionName
    delay_seconds: int = 0
    next_attempts: int = 0
    next_standard_attempts: int = 0


def compute_remaining_sla(*, started_at: datetime, now: datetime, sla_seconds: int) -> float:
    """Return remaining SLA seconds clamped to [0.0, sla_seconds]."""
    elapsed = max(0.0, (now - started_at).total_seconds())
    return max(0.0, float(sla_seconds) - elapsed)


def compute_flex_call_timeout(*, flex_timeout_seconds: int, remaining_sla: float) -> int:
    """Cap the Flex HTTP timeout to remaining SLA with a 30s floor (bounded by flex_timeout_seconds)."""
    return min(flex_timeout_seconds, max(MIN_FLEX_CALL_BUDGET_SECONDS, int(remaining_sla)))


def next_flex_backoff_delay(*, attempts: int) -> int:
    """Return the nominal Flex retry delay in seconds for the given attempt index."""
    index = min(max(0, attempts), len(FLEX_BACKOFF_SECONDS) - 1)
    return FLEX_BACKOFF_SECONDS[index]


def decide_retry_action(
    *,
    transient: bool,
    tier: Literal["flex", "standard"],
    attempts: int,
    standard_attempts: int,
    remaining_sla: float,
    fallback_enabled: bool,
) -> RetryDecision:
    """Decide whether to retry Flex, fall back to Standard, retry Standard once, or fail."""
    if tier not in ("flex", "standard"):
        raise ValueError(f"Unsupported tier for retry decision: {tier!r}")

    if not transient:
        return RetryDecision(
            action="fail",
            delay_seconds=0,
            next_attempts=attempts,
            next_standard_attempts=standard_attempts,
        )

    if tier == "standard":
        if standard_attempts == 0:
            return RetryDecision(
                action="retry_standard",
                delay_seconds=STANDARD_FALLBACK_RETRY_DELAY_SECONDS,
                next_attempts=attempts,
                next_standard_attempts=1,
            )
        return RetryDecision(
            action="fail",
            delay_seconds=0,
            next_attempts=attempts,
            next_standard_attempts=standard_attempts,
        )

    delay = next_flex_backoff_delay(attempts=attempts)
    if remaining_sla < float(MIN_FLEX_CALL_BUDGET_SECONDS) or remaining_sla <= float(delay):
        if fallback_enabled:
            return RetryDecision(
                action="fallback_standard",
                delay_seconds=0,
                next_attempts=attempts,
                next_standard_attempts=standard_attempts,
            )
        return RetryDecision(
            action="fail",
            delay_seconds=0,
            next_attempts=attempts,
            next_standard_attempts=standard_attempts,
        )

    capped_delay = min(delay, max(5, int(remaining_sla - MIN_FLEX_CALL_BUDGET_SECONDS)))
    return RetryDecision(
        action="retry_flex",
        delay_seconds=capped_delay,
        next_attempts=attempts + 1,
        next_standard_attempts=standard_attempts,
    )
