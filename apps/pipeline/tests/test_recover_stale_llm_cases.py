"""Tests for stale LLM case recovery function and management command."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from io import StringIO
from typing import Any
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django_q.models import Schedule

from apps.cases.models import Case, CaseStatus
from apps.pipeline.tasks import recover_stale_llm_cases

_PHI_NAME = "Paciente Sigiloso Teste"
_PHI_CNS = "700987654321098"
_PHI_RECORD = "99887766"


def _create_case(
    user: Any,
    *,
    status: str,
    updated_at: datetime,
    suggested_action: dict[str, Any] | None = None,
    locked_until: datetime | None = None,
) -> Case:
    case = Case.objects.create(
        created_by=user,
        agency_record_number=_PHI_RECORD,
        patient_identity_name=_PHI_NAME,
        patient_identity_cns=_PHI_CNS,
        extracted_text=f"Relatorio clinico de {_PHI_NAME} CNS {_PHI_CNS}",
        suggested_action=suggested_action,
        locked_until=locked_until,
    )
    Case.objects.filter(case_id=case.case_id).update(status=status, updated_at=updated_at)
    return Case.objects.get(case_id=case.case_id)


@pytest.mark.django_db
class TestRecoverStaleLlmCases:
    """R1 & R2: recover_stale_llm_cases filters and re-enqueues only eligible stale cases."""

    def test_recovers_only_eligible_stale_cases_and_ignores_all_exclusions(
        self,
        django_user_model: Any,
        settings: Any,
    ) -> None:
        settings.GEMINI_FLEX_TIMEOUT_SECONDS = 420
        user = django_user_model.objects.create_user(username="recover_tester", password="pw")
        now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
        cutoff = now - timedelta(seconds=420 + 120)

        eligible_struct = _create_case(
            user,
            status=CaseStatus.LLM_STRUCT,
            updated_at=cutoff - timedelta(seconds=1),
            suggested_action=None,
            locked_until=None,
        )
        eligible_suggest_expired_lock = _create_case(
            user,
            status=CaseStatus.LLM_SUGGEST,
            updated_at=cutoff - timedelta(minutes=5),
            suggested_action={"decision": "accept"},
            locked_until=now,
        )
        eligible_empty_suggested = _create_case(
            user,
            status=CaseStatus.LLM_STRUCT,
            updated_at=cutoff - timedelta(minutes=2),
            suggested_action={},
            locked_until=now - timedelta(seconds=1),
        )

        # Exclusions:
        _recent_boundary = _create_case(
            user,
            status=CaseStatus.LLM_STRUCT,
            updated_at=cutoff,
        )
        _recent_inside_window = _create_case(
            user,
            status=CaseStatus.LLM_SUGGEST,
            updated_at=cutoff + timedelta(seconds=1),
        )
        _manual_review = _create_case(
            user,
            status=CaseStatus.LLM_SUGGEST,
            updated_at=cutoff - timedelta(minutes=10),
            suggested_action={"decision": "manual_review_required", "reason_code": "exam_type_mismatch"},
        )
        _active_lock = _create_case(
            user,
            status=CaseStatus.LLM_STRUCT,
            updated_at=cutoff - timedelta(minutes=10),
            locked_until=now + timedelta(seconds=1),
        )
        with_flex_schedule = _create_case(
            user,
            status=CaseStatus.LLM_STRUCT,
            updated_at=cutoff - timedelta(minutes=10),
        )
        Schedule.objects.create(
            func="apps.pipeline.tasks.execute_pipeline",
            args=f"'{with_flex_schedule.case_id}'",
            schedule_type=Schedule.ONCE,
            next_run=now + timedelta(minutes=1),
            name=f"llm-flex-retry:{with_flex_schedule.case_id}",
            cluster="llm",
        )
        with_slice006_schedule = _create_case(
            user,
            status=CaseStatus.LLM_STRUCT,
            updated_at=cutoff - timedelta(minutes=10),
        )
        Schedule.objects.create(
            func="apps.intake.tasks.execute_pdf_extraction",
            args=f"'{with_slice006_schedule.case_id}'",
            schedule_type=Schedule.ONCE,
            next_run=now + timedelta(minutes=1),
            name=f"slice006-recovery:{with_slice006_schedule.case_id}",
            cluster="pdf",
        )
        cleaned_case = _create_case(
            user,
            status=CaseStatus.CLEANED,
            updated_at=cutoff - timedelta(hours=2),
        )
        _wait_doctor = _create_case(
            user,
            status=CaseStatus.WAIT_DOCTOR,
            updated_at=cutoff - timedelta(hours=2),
        )
        _failed_case = _create_case(
            user,
            status=CaseStatus.FAILED,
            updated_at=cutoff - timedelta(hours=2),
        )

        with patch("apps.pipeline.tasks.async_task") as mock_async_task:
            recovered = recover_stale_llm_cases(now=now)

        expected_ids = {
            eligible_struct.case_id,
            eligible_suggest_expired_lock.case_id,
            eligible_empty_suggested.case_id,
        }
        assert set(recovered) == expected_ids
        assert len(recovered) == len(expected_ids)
        assert mock_async_task.call_count == len(expected_ids)

        enqueued_case_ids: set[uuid.UUID] = set()
        for call in mock_async_task.call_args_list:
            assert call.args[0] == "apps.pipeline.tasks.execute_pipeline"
            enqueued_case_ids.add(uuid.UUID(call.args[1]))
            assert call.kwargs["q_options"]["cluster"] == "llm"
        assert enqueued_case_ids == expected_ids

        reloaded_cleaned = Case.objects.get(case_id=cleaned_case.case_id)
        assert reloaded_cleaned.status == CaseStatus.CLEANED
        assert reloaded_cleaned.case_id not in enqueued_case_ids

    def test_respects_custom_gemini_flex_timeout_seconds(
        self,
        django_user_model: Any,
        settings: Any,
    ) -> None:
        settings.GEMINI_FLEX_TIMEOUT_SECONDS = 60
        user = django_user_model.objects.create_user(username="recover_timeout_tester", password="pw")
        now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)

        # Cutoff is 60 + 120 = 180s ago.
        stale = _create_case(
            user,
            status=CaseStatus.LLM_STRUCT,
            updated_at=now - timedelta(seconds=181),
        )
        _still_fresh = _create_case(
            user,
            status=CaseStatus.LLM_STRUCT,
            updated_at=now - timedelta(seconds=179),
        )

        with patch("apps.pipeline.tasks.enqueue_pipeline") as mock_enqueue:
            recovered = recover_stale_llm_cases(now=now)

        assert recovered == [stale.case_id]
        mock_enqueue.assert_called_once_with(stale.case_id)

    def test_default_now_uses_current_time(
        self,
        django_user_model: Any,
        settings: Any,
    ) -> None:
        settings.GEMINI_FLEX_TIMEOUT_SECONDS = 420
        user = django_user_model.objects.create_user(username="recover_now_tester", password="pw")
        stale = _create_case(
            user,
            status=CaseStatus.LLM_SUGGEST,
            updated_at=datetime.now(UTC) - timedelta(seconds=600),
        )

        with patch("apps.pipeline.tasks.enqueue_pipeline") as mock_enqueue:
            recovered = recover_stale_llm_cases()

        assert recovered == [stale.case_id]
        mock_enqueue.assert_called_once_with(stale.case_id)


@pytest.mark.django_db
class TestRecoverStaleLlmCasesCommand:
    """R3: manage.py recover_stale_llm_cases outputs only technical counts and UUIDs (zero PHI)."""

    def test_command_prints_only_technical_uuids_and_count_without_phi(
        self,
        django_user_model: Any,
        settings: Any,
    ) -> None:
        settings.GEMINI_FLEX_TIMEOUT_SECONDS = 420
        user = django_user_model.objects.create_user(username="recover_cmd_tester", password="pw")
        stale = _create_case(
            user,
            status=CaseStatus.LLM_STRUCT,
            updated_at=datetime.now(UTC) - timedelta(seconds=700),
        )

        out = StringIO()
        err = StringIO()
        with patch("apps.pipeline.tasks.enqueue_pipeline") as mock_enqueue:
            call_command("recover_stale_llm_cases", stdout=out, stderr=err)

        mock_enqueue.assert_called_once_with(stale.case_id)
        stdout_text = out.getvalue()
        stderr_text = err.getvalue()

        assert str(stale.case_id) in stdout_text
        assert "1" in stdout_text
        assert stderr_text == ""
        for phi in (_PHI_NAME, _PHI_CNS, _PHI_RECORD, "Relatorio clinico"):
            assert phi not in stdout_text
            assert phi not in stderr_text

    def test_command_with_no_stale_cases_outputs_zero_count(self) -> None:
        out = StringIO()
        err = StringIO()
        with patch("apps.pipeline.tasks.enqueue_pipeline") as mock_enqueue:
            call_command("recover_stale_llm_cases", stdout=out, stderr=err)

        mock_enqueue.assert_not_called()
        assert "0" in out.getvalue()
        assert err.getvalue() == ""
