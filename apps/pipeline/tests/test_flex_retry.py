"""Pure unit tests for apps.pipeline.flex_retry (zero DB, network, or sleep)."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from apps.pipeline.flex_retry import (
    FLEX_BACKOFF_SECONDS,
    MIN_FLEX_CALL_BUDGET_SECONDS,
    STANDARD_FALLBACK_RETRY_DELAY_SECONDS,
    RetryDecision,
    compute_flex_call_timeout,
    compute_remaining_sla,
    decide_retry_action,
    next_flex_backoff_delay,
)


class TestFlexRetryPurityAndConstants:
    """R1: Pure stdlib module with expected constants and zero forbidden imports."""

    def test_constants_match_contract(self) -> None:
        assert FLEX_BACKOFF_SECONDS == (60, 120, 240, 300)
        assert MIN_FLEX_CALL_BUDGET_SECONDS == 30
        assert STANDARD_FALLBACK_RETRY_DELAY_SECONDS == 30

    def test_module_has_no_django_network_or_sleep_imports(self) -> None:
        module_path = Path(__file__).resolve().parent.parent / "flex_retry.py"
        source = module_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(module_path))

        imported_roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])

        forbidden = {"django", "httpx", "httpx2", "google", "openai", "time", "requests", "urllib"}
        assert not (imported_roots & forbidden)


class TestSlaAndBackoffHelpers:
    """R1: compute_remaining_sla, compute_flex_call_timeout, and next_flex_backoff_delay."""

    def test_compute_remaining_sla(self) -> None:
        started_at = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
        assert compute_remaining_sla(started_at=started_at, now=started_at, sla_seconds=900) == 900.0
        assert (
            compute_remaining_sla(
                started_at=started_at,
                now=started_at + timedelta(seconds=350, milliseconds=500),
                sla_seconds=900,
            )
            == 549.5
        )
        assert (
            compute_remaining_sla(
                started_at=started_at,
                now=started_at + timedelta(seconds=1000),
                sla_seconds=900,
            )
            == 0.0
        )
        # Clock skew (now < started_at) does not inflate remaining SLA above sla_seconds
        assert (
            compute_remaining_sla(
                started_at=started_at,
                now=started_at - timedelta(seconds=10),
                sla_seconds=900,
            )
            == 900.0
        )

    @pytest.mark.parametrize(
        ("flex_timeout", "remaining_sla", "expected"),
        [
            (420, 900.0, 420),
            (420, 420.0, 420),
            (420, 250.9, 250),
            (420, 30.0, 30),
            (420, 12.0, 30),
            (420, 0.0, 30),
            (420, -5.0, 30),
            (20, 100.0, 20),
        ],
    )
    def test_compute_flex_call_timeout(self, flex_timeout: int, remaining_sla: float, expected: int) -> None:
        assert compute_flex_call_timeout(flex_timeout_seconds=flex_timeout, remaining_sla=remaining_sla) == expected

    @pytest.mark.parametrize(
        ("attempts", "expected"),
        [
            (0, 60),
            (1, 120),
            (2, 240),
            (3, 300),
            (4, 300),
            (10, 300),
            (-1, 60),
        ],
    )
    def test_next_flex_backoff_delay(self, attempts: int, expected: int) -> None:
        assert next_flex_backoff_delay(attempts=attempts) == expected


class TestDecideRetryAction:
    """R2: Full decision matrix for flex, post-fallback standard, and permanent failures."""

    @pytest.mark.parametrize(
        ("attempts", "remaining_sla", "expected_delay", "expected_next_attempts"),
        [
            (0, 800.0, 60, 1),
            (1, 800.0, 120, 2),
            (2, 800.0, 240, 3),
            (3, 800.0, 300, 4),
            (4, 800.0, 300, 5),
            # Delay capped to int(remaining_sla - 30) when remaining_sla > delay >= remaining_sla - 30
            (0, 61.0, 31, 1),
            (0, 89.9, 59, 1),
            (0, 90.0, 60, 1),
            (1, 125.0, 95, 2),
        ],
    )
    def test_flex_transient_retries_when_within_sla(
        self,
        attempts: int,
        remaining_sla: float,
        expected_delay: int,
        expected_next_attempts: int,
    ) -> None:
        decision = decide_retry_action(
            transient=True,
            tier="flex",
            attempts=attempts,
            standard_attempts=0,
            remaining_sla=remaining_sla,
            fallback_enabled=True,
        )
        assert isinstance(decision, RetryDecision)
        assert decision.action == "retry_flex"
        assert decision.delay_seconds == expected_delay
        assert decision.next_attempts == expected_next_attempts
        assert decision.next_standard_attempts == 0

    @pytest.mark.parametrize(
        ("attempts", "remaining_sla"),
        [
            # elapsed + delay >= sla (i.e. remaining_sla <= delay)
            (0, 60.0),
            (0, 45.0),
            (1, 120.0),
            (2, 240.0),
            # remaining_sla < 30.0
            (0, 29.9),
            (0, 0.0),
            (3, 10.0),
        ],
    )
    def test_flex_transient_promotes_to_standard_when_sla_exhausted_and_fallback_enabled(
        self,
        attempts: int,
        remaining_sla: float,
    ) -> None:
        decision = decide_retry_action(
            transient=True,
            tier="flex",
            attempts=attempts,
            standard_attempts=0,
            remaining_sla=remaining_sla,
            fallback_enabled=True,
        )
        assert decision.action == "fallback_standard"
        assert decision.delay_seconds == 0
        assert decision.next_attempts == attempts
        assert decision.next_standard_attempts == 0

    @pytest.mark.parametrize(
        ("attempts", "remaining_sla"),
        [
            (0, 60.0),
            (0, 29.9),
            (1, 100.0),
            (0, 0.0),
        ],
    )
    def test_flex_transient_fails_when_sla_exhausted_and_fallback_disabled(
        self,
        attempts: int,
        remaining_sla: float,
    ) -> None:
        decision = decide_retry_action(
            transient=True,
            tier="flex",
            attempts=attempts,
            standard_attempts=0,
            remaining_sla=remaining_sla,
            fallback_enabled=False,
        )
        assert decision.action == "fail"
        assert decision.delay_seconds == 0

    def test_standard_post_fallback_allows_single_30s_retry(self) -> None:
        first = decide_retry_action(
            transient=True,
            tier="standard",
            attempts=2,
            standard_attempts=0,
            remaining_sla=0.0,
            fallback_enabled=True,
        )
        assert first.action == "retry_standard"
        assert first.delay_seconds == 30
        assert first.next_attempts == 2
        assert first.next_standard_attempts == 1

        second = decide_retry_action(
            transient=True,
            tier="standard",
            attempts=2,
            standard_attempts=1,
            remaining_sla=0.0,
            fallback_enabled=True,
        )
        assert second.action == "fail"
        assert second.delay_seconds == 0

    @pytest.mark.parametrize("tier", ["flex", "standard"])
    def test_permanent_error_always_fails_immediately(self, tier: str) -> None:
        decision = decide_retry_action(
            transient=False,
            tier=tier,  # type: ignore[arg-type]
            attempts=0,
            standard_attempts=0,
            remaining_sla=900.0,
            fallback_enabled=True,
        )
        assert decision.action == "fail"
        assert decision.delay_seconds == 0

    def test_invalid_tier_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="Unsupported tier"):
            decide_retry_action(
                transient=True,
                tier="batch",  # type: ignore[arg-type]
                attempts=0,
                standard_attempts=0,
                remaining_sla=900.0,
                fallback_enabled=True,
            )
