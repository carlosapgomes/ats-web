"""Tests for the worker_llm system lease operations in apps/cases/services.py."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone

from apps.cases.models import Case, CaseEvent, CaseStatus

User = get_user_model()


def _advance_to_status(case: Case, target: CaseStatus) -> Case:
    """Advance a Case through FSM transitions to reach LLM_STRUCT, LLM_SUGGEST, or WAIT_DOCTOR."""
    steps_by_target: dict[CaseStatus, list[str]] = {
        CaseStatus.LLM_STRUCT: [
            "start_processing",
            "start_extraction",
            "extraction_complete(success=True)",
        ],
        CaseStatus.LLM_SUGGEST: [
            "start_processing",
            "start_extraction",
            "extraction_complete(success=True)",
            "llm1_complete(success=True)",
        ],
        CaseStatus.WAIT_DOCTOR: [
            "start_processing",
            "start_extraction",
            "extraction_complete(success=True)",
            "llm1_complete(success=True)",
            "llm2_complete(success=True)",
            "ready_for_doctor",
        ],
    }
    for step in steps_by_target[target]:
        if "(" in step:
            method_name, args_str = step.split("(", 1)
            arg_name, raw_val = args_str.rstrip(")").split("=")
            getattr(case, method_name)(**{arg_name.strip(): raw_val.strip() == "True"})
        else:
            getattr(case, step)()
        case.save()
    return Case.objects.get(pk=case.pk)


@pytest.mark.django_db
class TestWorkerLlmCaseLock:
    """R1: system lease worker_llm claim, renew, release, and human-lock isolation."""

    def _make_case(self, status: CaseStatus = CaseStatus.LLM_STRUCT) -> Case:
        user = User.objects.create_user(username=f"nir_{uuid.uuid4().hex[:8]}@test.com", password="pass12345")
        case = Case.objects.create(created_by=user)
        return _advance_to_status(case, status)

    @pytest.mark.parametrize("status", [CaseStatus.LLM_STRUCT, CaseStatus.LLM_SUGGEST])
    def test_claim_acquires_system_lock_with_default_lease(self, status: CaseStatus) -> None:
        from apps.cases.services import claim_worker_case_lock

        case = self._make_case(status)
        events_before = CaseEvent.objects.filter(case=case).count()

        result = claim_worker_case_lock(
            case_id=case.case_id,
            allowed_statuses=(CaseStatus.LLM_STRUCT, CaseStatus.LLM_SUGGEST),
        )

        assert result.acquired is True
        assert result.token is not None
        assert result.locked_until is not None

        case = Case.objects.get(pk=case.pk)
        assert case.locked_by is None
        assert case.lock_context == "worker_llm"
        assert case.lock_role == "system"
        assert case.lock_token == result.token
        assert case.locked_at is not None
        assert case.locked_until is not None

        remaining = case.locked_until - timezone.now()
        assert timedelta(seconds=590) <= remaining <= timedelta(seconds=610)
        assert CaseEvent.objects.filter(case=case).count() == events_before

    @override_settings(CASE_LOCK_LEASE_SECONDS_LLM=720)
    def test_claim_uses_case_lock_lease_seconds_llm_setting(self) -> None:
        from apps.cases.services import claim_worker_case_lock

        case = self._make_case(CaseStatus.LLM_STRUCT)
        result = claim_worker_case_lock(
            case_id=case.case_id,
            allowed_statuses=(CaseStatus.LLM_STRUCT,),
        )

        assert result.acquired is True
        case = Case.objects.get(pk=case.pk)
        assert case.locked_until is not None
        remaining = case.locked_until - timezone.now()
        assert timedelta(seconds=710) <= remaining <= timedelta(seconds=730)

    def test_claim_rejects_disallowed_status(self) -> None:
        from apps.cases.services import claim_worker_case_lock

        case = self._make_case(CaseStatus.WAIT_DOCTOR)
        result = claim_worker_case_lock(
            case_id=case.case_id,
            allowed_statuses=(CaseStatus.LLM_STRUCT, CaseStatus.LLM_SUGGEST),
        )

        assert result.acquired is False
        assert result.token is None
        case = Case.objects.get(pk=case.pk)
        assert case.lock_token is None
        assert case.lock_context == ""

    def test_concurrent_claim_blocked_while_active(self) -> None:
        from apps.cases.services import claim_worker_case_lock

        case = self._make_case(CaseStatus.LLM_STRUCT)
        first = claim_worker_case_lock(
            case_id=case.case_id,
            allowed_statuses=(CaseStatus.LLM_STRUCT, CaseStatus.LLM_SUGGEST),
        )
        assert first.acquired is True

        second = claim_worker_case_lock(
            case_id=case.case_id,
            allowed_statuses=(CaseStatus.LLM_STRUCT, CaseStatus.LLM_SUGGEST),
        )
        assert second.acquired is False
        assert second.token is None

        case = Case.objects.get(pk=case.pk)
        assert case.lock_token == first.token

    def test_expired_worker_lock_can_be_reclaimed(self) -> None:
        from apps.cases.services import claim_worker_case_lock

        case = self._make_case(CaseStatus.LLM_SUGGEST)
        first = claim_worker_case_lock(
            case_id=case.case_id,
            allowed_statuses=(CaseStatus.LLM_STRUCT, CaseStatus.LLM_SUGGEST),
        )
        assert first.acquired is True
        Case.objects.filter(pk=case.pk).update(locked_until=timezone.now() - timedelta(seconds=5))

        second = claim_worker_case_lock(
            case_id=case.case_id,
            allowed_statuses=(CaseStatus.LLM_STRUCT, CaseStatus.LLM_SUGGEST),
        )
        assert second.acquired is True
        assert second.token is not None
        assert second.token != first.token

        case = Case.objects.get(pk=case.pk)
        assert case.lock_token == second.token
        assert case.locked_by is None
        assert case.lock_role == "system"

    def test_renew_worker_case_lock_requires_valid_active_token(self) -> None:
        from apps.cases.services import claim_worker_case_lock, renew_worker_case_lock

        case = self._make_case(CaseStatus.LLM_STRUCT)
        claimed = claim_worker_case_lock(
            case_id=case.case_id,
            allowed_statuses=(CaseStatus.LLM_STRUCT,),
            lease_seconds=120,
        )
        assert claimed.acquired is True
        assert claimed.token is not None

        assert renew_worker_case_lock(case_id=case.case_id, token=uuid.uuid4()) is False
        assert renew_worker_case_lock(case_id=case.case_id, token=claimed.token, lease_seconds=600) is True

        case = Case.objects.get(pk=case.pk)
        assert case.locked_until is not None
        remaining = case.locked_until - timezone.now()
        assert timedelta(seconds=590) <= remaining <= timedelta(seconds=610)

        Case.objects.filter(pk=case.pk).update(locked_until=timezone.now() - timedelta(seconds=1))
        assert renew_worker_case_lock(case_id=case.case_id, token=claimed.token) is False

    def test_release_worker_case_lock_requires_matching_token(self) -> None:
        from apps.cases.services import claim_worker_case_lock, release_worker_case_lock

        case = self._make_case(CaseStatus.LLM_STRUCT)
        claimed = claim_worker_case_lock(
            case_id=case.case_id,
            allowed_statuses=(CaseStatus.LLM_STRUCT,),
        )
        assert claimed.acquired is True
        assert claimed.token is not None

        assert release_worker_case_lock(case_id=case.case_id, token=uuid.uuid4()) is False
        case = Case.objects.get(pk=case.pk)
        assert case.lock_token == claimed.token

        assert release_worker_case_lock(case_id=case.case_id, token=claimed.token) is True
        case = Case.objects.get(pk=case.pk)
        assert case.locked_by is None
        assert case.locked_at is None
        assert case.locked_until is None
        assert case.lock_token is None
        assert case.lock_context == ""
        assert case.lock_role == ""

        # Idempotent second release returns False cleanly
        assert release_worker_case_lock(case_id=case.case_id, token=claimed.token) is False

    def test_worker_lock_does_not_interfere_with_human_lock(self) -> None:
        from apps.cases.services import (
            claim_case_lock,
            claim_worker_case_lock,
            release_worker_case_lock,
            renew_worker_case_lock,
        )

        case = self._make_case(CaseStatus.WAIT_DOCTOR)
        doctor = case.created_by
        human_lock = claim_case_lock(
            case_id=case.case_id,
            user=doctor,
            expected_status=CaseStatus.WAIT_DOCTOR,
            context="doctor_decision",
            role="doctor",
        )
        assert human_lock.acquired is True
        assert human_lock.token is not None

        worker_attempt = claim_worker_case_lock(
            case_id=case.case_id,
            allowed_statuses=(CaseStatus.WAIT_DOCTOR,),
        )
        assert worker_attempt.acquired is False
        assert renew_worker_case_lock(case_id=case.case_id, token=human_lock.token, context="doctor_decision") is False
        assert release_worker_case_lock(case_id=case.case_id, token=human_lock.token) is False

        case = Case.objects.get(pk=case.pk)
        assert case.locked_by == doctor
        assert case.lock_token == human_lock.token
        assert case.lock_context == "doctor_decision"
        assert case.lock_role == "doctor"
