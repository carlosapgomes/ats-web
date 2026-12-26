"""django-q2 task entry points for pipeline execution."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from django_q.tasks import async_task

if TYPE_CHECKING:
    from apps.cases.models import SupervisorSummary


def enqueue_pipeline(case_id: uuid.UUID) -> None:
    """Enqueue the pipeline task via django-q2.

    Routes to cluster "llm" so the PDF extraction cluster is not blocked.
    Called synchronously from views; the actual work runs in a worker.
    """
    async_task(
        "apps.pipeline.tasks.execute_pipeline",
        str(case_id),
        q_options={"cluster": "llm", "task_name": f"llm:{case_id}"},
    )


def schedule_flex_retry(case_id: uuid.UUID, delay_seconds: int) -> None:
    """Schedule a one-shot Flex retry via django-q2 on the 'llm' cluster."""
    from datetime import timedelta

    from django.db import IntegrityError, transaction
    from django.utils import timezone
    from django_q.models import Schedule
    from django_q.tasks import schedule as q_schedule

    schedule_name = f"llm-flex-retry:{case_id}"
    try:
        with transaction.atomic():
            q_schedule(
                "apps.pipeline.tasks.execute_pipeline",
                str(case_id),
                schedule_type=Schedule.ONCE,
                next_run=timezone.now() + timedelta(seconds=max(0, int(delay_seconds))),
                name=schedule_name,
                cluster="llm",
            )
    except IntegrityError:
        return


def execute_pipeline(case_id_str: str) -> None:
    """Entry point for django-q2 worker.

    Loads the case and runs the full pipeline orchestrator.
    """
    from apps.pipeline.orchestrator import run_pipeline

    run_pipeline(uuid.UUID(case_id_str))


def _resolve_flex_timeout_seconds() -> int:
    from django.conf import settings

    raw = getattr(settings, "GEMINI_FLEX_TIMEOUT_SECONDS", 420)
    if isinstance(raw, bool):
        return 420
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return 420
    return parsed if parsed > 0 else 420


def recover_stale_llm_cases(*, now: datetime | None = None) -> list[uuid.UUID]:
    """Re-enqueue eligible stale cases stuck in LLM_STRUCT or LLM_SUGGEST.

    Excludes CLEANED/other statuses, cases awaiting manual review, cases inside
    the active Flex timeout window, cases holding a valid lock, and cases with
    a pending retry/recovery Schedule.
    """
    from datetime import timedelta

    from django.db.models import Q
    from django.utils import timezone
    from django_q.models import Schedule

    from apps.cases.models import Case, CaseStatus

    reference_now = now if now is not None else timezone.now()
    cutoff = reference_now - timedelta(seconds=_resolve_flex_timeout_seconds() + 120)

    candidates = list(
        Case.objects.filter(
            status__in=[CaseStatus.LLM_STRUCT, CaseStatus.LLM_SUGGEST],
            updated_at__lt=cutoff,
        )
        .filter(Q(locked_until__isnull=True) | Q(locked_until__lte=reference_now))
        .order_by("updated_at", "case_id")
        .values_list("case_id", "suggested_action")
    )

    eligible_ids: list[uuid.UUID] = [
        case_id
        for case_id, suggested_action in candidates
        if not (isinstance(suggested_action, dict) and suggested_action.get("decision") == "manual_review_required")
    ]
    if not eligible_ids:
        return []

    schedule_names = [
        *(f"llm-flex-retry:{case_id}" for case_id in eligible_ids),
        *(f"slice006-recovery:{case_id}" for case_id in eligible_ids),
    ]
    pending_schedules = set(Schedule.objects.filter(name__in=schedule_names).values_list("name", flat=True))

    recovered: list[uuid.UUID] = []
    for case_id in eligible_ids:
        if f"llm-flex-retry:{case_id}" in pending_schedules or f"slice006-recovery:{case_id}" in pending_schedules:
            continue
        enqueue_pipeline(case_id)
        recovered.append(case_id)
    return recovered


def generate_periodic_summary(now_utc: datetime | None = None) -> SupervisorSummary:
    """Generate a periodic supervisor summary for the last completed window.

    Resolves the summary window, aggregates metrics from cases created
    within that window, and persists the result via get_or_create for
    idempotency.

    Args:
        now_utc: Override current time (UTC) for testing. Defaults to now.

    Returns the SupervisorSummary instance (existing or newly created).
    """

    from django.conf import settings

    from apps.cases.models import Case, SupervisorSummary
    from apps.pipeline.summary import (
        aggregate_window_metrics,
        resolve_previous_summary_window,
    )

    if now_utc is None:
        now_utc = datetime.now(UTC)

    cutoff_hours = getattr(settings, "SUMMARY_CUTOFF_HOURS", "7,13,19,1")
    tz_name = getattr(settings, "SUMMARY_TIMEZONE", settings.TIME_ZONE)

    window_start, window_end = resolve_previous_summary_window(
        now_utc,
        tz_name,
        cutoff_hours,
    )

    cases_qs = Case.objects.filter(
        created_at__gte=window_start,
        created_at__lt=window_end,
    )
    metrics = aggregate_window_metrics(cases_qs)

    summary, _created = SupervisorSummary.objects.get_or_create(
        window_start=window_start,
        window_end=window_end,
        defaults={
            "patients_received": metrics["patients_received"],
            "reports_processed": metrics["reports_processed"],
            "cases_evaluated": metrics["cases_evaluated"],
            "accepted_scheduled": metrics["accepted_scheduled"],
            "immediate_admission": metrics["immediate_admission"],
            "refused": metrics["refused"],
            "in_progress": metrics["in_progress"],
            "status": "sent",
        },
    )
    return summary


def enqueue_periodic_summary() -> None:
    """Enqueue the periodic summary generation task via django-q2."""
    async_task("apps.pipeline.tasks.generate_periodic_summary")
