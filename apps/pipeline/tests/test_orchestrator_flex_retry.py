"""Integration and unit tests for Flex-resilient orchestrator, LLM_SUGGEST checkpoint, and Schedule.ONCE retry."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.db import transaction
from django_q.models import Schedule

from apps.cases.models import Case, CaseEvent, CaseStatus, ProcedureType
from apps.cases.procedures import set_declared_procedures
from apps.cases.services import claim_worker_case_lock
from apps.intake.views import EVENT_DOT_CSS, EVENT_LABELS
from apps.pipeline.llm import LlmError
from apps.pipeline.orchestrator import run_pipeline
from apps.pipeline.tasks import schedule_flex_retry

NAME = "Maria Clara Souza Teste"
CNS = "700123456789012"

HEADER_TEXT = (
    "RELATORIO DE OCORRENCIAS\n"
    "Governo do Estado da Bahia\n"
    "Codigo: 12345\n"
    f"{NAME} - Idade: 45a.  - Sexo Feminino\n"
    "Paciente:\n"
    f"CNS: {CNS}\n"
    "Nome Social:\n"
    "Central. Reg.:\n"
    "Motivo da Solicitacao: EDA\n"
    "Resumo Clinico: Solicito EDA. "
    f"Paciente {NAME} relata dispepsia.\n"
)


def _reload(case: Case) -> Case:
    return Case.objects.get(case_id=case.case_id)


def _make_case_at_llm_struct(
    user: Any,
    *,
    extracted_text: str = HEADER_TEXT,
    declared: tuple[str, ...] = (ProcedureType.EDA,),
) -> Case:
    case = Case.objects.create(
        created_by=user,
        agency_record_number="12345",
        extracted_text=extracted_text,
    )
    set_declared_procedures(case=case, procedure_types=declared, actor=user)
    case.start_processing(user=user)
    case.save()
    case.start_extraction(user=user)
    case.save()
    case.extraction_complete(success=True, user=user)
    case.save()
    return case


def _llm1_payload() -> str:
    return json.dumps(
        {
            "schema_version": "4.0",
            "language": "pt-BR",
            "agency_record_number": "12345",
            "patient": {"name": None, "age": 45, "sex": "F", "document_id": None},
            "common_preop": {
                "labs": {"hb_g_dl": 13.0, "platelets_per_mm3": 200000, "inr": 1.0, "source_text_hint": None},
                "ecg": {"report_present": "unknown", "abnormal_flag": "unknown", "source_text_hint": None},
                "asa": {"bucket": "I-II", "source_text_hint": None},
                "cardiovascular_risk": {"level": "low", "source_text_hint": None},
                "rulebook_signals": {
                    "eda_subtype": "standard",
                    "minimum_exam_evidence": {
                        "hb_numeric_present": "yes",
                        "platelets_numeric_present": "yes",
                        "tp_inr_rni_numeric_present": "yes",
                        "ttpa_present": "yes",
                        "urea_present": "yes",
                        "creatinine_present": "yes",
                    },
                    "conditional_exam_requirements": {},
                    "clinical_flags": {},
                },
                "comorbidities_described": [],
                "medications_described": [],
                "evidence_spans": [],
            },
            "requested_procedures": [
                {
                    "procedure_type": "eda",
                    "name": "EDA",
                    "urgency": "eletivo",
                    "indication_category": "dyspepsia",
                    "subtype": "standard",
                    "evidence_spans": [{"field_path": "motivo_da_solicitacao", "excerpt": "Solicito EDA"}],
                }
            ],
            "policy_precheck": {
                "excluded_from_eda_flow": False,
                "exclusion_reason": None,
                "labs_required": True,
                "labs_pass": "yes",
                "labs_failed_items": [],
                "ecg_required": False,
                "ecg_present": "unknown",
                "pediatric_flag": False,
                "notes": None,
            },
            "summary": {"one_liner": "EDA eletiva indicada.", "bullet_points": ["Ponto 1", "Ponto 2", "Ponto 3"]},
            "extraction_quality": {"confidence": "alta", "missing_fields": [], "notes": None},
            "origin_context": {
                "city": None,
                "hospital": None,
                "unit": None,
                "state_uf": None,
                "source_text_hint": None,
            },
            "transfusion": {"had_transfusion": "no"},
            "tracked_exams": [],
        }
    )


def _llm2_payload(case_id: str) -> str:
    return json.dumps(
        {
            "schema_version": "4.0",
            "language": "pt-BR",
            "case_id": case_id,
            "agency_record_number": "12345",
            "procedure_recommendations": [
                {
                    "procedure_type": "eda",
                    "suggestion": "accept",
                    "support_recommendation": "none",
                    "rationale": {
                        "short_reason": "Pre-operatorio adequado para EDA.",
                        "details": ["Sem contraindicacao relevante.", "Exames compativeis."],
                        "missing_info_questions": [],
                    },
                    "policy_alignment": {
                        "excluded_request": False,
                        "labs_ok": "yes",
                        "ecg_ok": "unknown",
                        "pediatric_flag": False,
                        "notes": None,
                    },
                    "confidence": "alta",
                }
            ],
            "global_support_recommendation": "none",
            "summary": None,
        }
    )


def _configure_flex(settings: Any, **overrides: Any) -> None:
    settings.LLM_PROVIDER = "gemini"
    settings.GEMINI_API_KEY = "gm-flex-test-key"
    settings.GEMINI_MODEL = "gemini-2.5-flash"
    settings.LLM1_MODEL = "gemini-2.5-pro"
    settings.LLM2_MODEL = "gemini-2.5-flash"
    settings.GEMINI_SERVICE_TIER = "flex"
    settings.GEMINI_FLEX_TIMEOUT_SECONDS = 420
    settings.GEMINI_STANDARD_TIMEOUT_SECONDS = 120
    settings.GEMINI_FLEX_SLA_SECONDS = 900
    settings.GEMINI_FLEX_FALLBACK_TO_STANDARD = True
    settings.CASE_LOCK_LEASE_SECONDS_LLM = 600
    for key, value in overrides.items():
        setattr(settings, key, value)


class _FakeFlexClient:
    """Fake LlmClient supporting with_overrides and recording tier/timeout per call."""

    provider = "gemini"

    def __init__(
        self,
        *,
        model: str,
        outcomes: list[str | Exception],
        service_tier: str = "flex",
        timeout_seconds: int = 420,
        calls_log: list[dict[str, Any]] | None = None,
    ) -> None:
        self.model = model
        self.service_tier = service_tier
        self.timeout_seconds = timeout_seconds
        self._outcomes = outcomes
        self.calls_log = calls_log if calls_log is not None else []

    def with_overrides(
        self,
        *,
        service_tier: str | None = None,
        timeout_seconds: int | None = None,
    ) -> _FakeFlexClient:
        return _FakeFlexClient(
            model=self.model,
            outcomes=self._outcomes,
            service_tier=self.service_tier if service_tier is None else service_tier,
            timeout_seconds=self.timeout_seconds if timeout_seconds is None else timeout_seconds,
            calls_log=self.calls_log,
        )

    def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        self.calls_log.append(
            {
                "model": self.model,
                "service_tier": self.service_tier,
                "timeout_seconds": self.timeout_seconds,
            }
        )
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.mark.django_db
class TestScheduleFlexRetry:
    """R1: schedule_flex_retry creates Schedule.ONCE on cluster 'llm' and deduplicates IntegrityError."""

    def test_creates_once_schedule_on_llm_cluster(self) -> None:
        case_id = uuid.uuid4()
        now = datetime(2026, 12, 26, 15, 0, 0, tzinfo=UTC)

        with patch("django.utils.timezone.now", return_value=now):
            schedule_flex_retry(case_id, 60)

        sched = Schedule.objects.get(name=f"llm-flex-retry:{case_id}")
        assert sched.schedule_type == Schedule.ONCE
        assert sched.cluster == "llm"
        assert sched.func == "apps.pipeline.tasks.execute_pipeline"
        assert str(case_id) in (sched.args or "")
        assert sched.next_run == now + timedelta(seconds=60)

    def test_deduplicates_on_integrity_error_inside_atomic_block(self) -> None:
        case_id = uuid.uuid4()
        schedule_flex_retry(case_id, 60)

        with transaction.atomic():
            schedule_flex_retry(case_id, 120)

        assert Schedule.objects.filter(name=f"llm-flex-retry:{case_id}").count() == 1


@pytest.mark.django_db
class TestOrchestratorFlexLeaseAndCleanedGuard:
    """R2: worker_llm lease acquisition, renewal, release in finally, and CLEANED protection."""

    def test_skips_when_another_worker_holds_lock(self, django_user_model, settings: Any) -> None:
        _configure_flex(settings)
        user = django_user_model.objects.create_user(username="flex_locked", password="pw")
        case = _make_case_at_llm_struct(user)
        other_lock = claim_worker_case_lock(
            case_id=case.case_id,
            allowed_statuses=(CaseStatus.LLM_STRUCT, CaseStatus.LLM_SUGGEST),
        )
        assert other_lock.acquired

        calls_log: list[dict[str, Any]] = []
        c1 = _FakeFlexClient(model="gemini-2.5-pro", outcomes=[_llm1_payload()], calls_log=calls_log)
        c2 = _FakeFlexClient(model="gemini-2.5-flash", outcomes=[_llm2_payload(str(case.case_id))], calls_log=calls_log)

        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
        ):
            run_pipeline(case.case_id, llm1_system_prompt="sp1", llm1_user_template="ut1")

        assert calls_log == []
        reloaded = _reload(case)
        assert reloaded.status == CaseStatus.LLM_STRUCT
        assert reloaded.lock_token == other_lock.token

    def test_acquires_renews_between_stages_and_releases_on_success(self, django_user_model, settings: Any) -> None:
        _configure_flex(settings)
        user = django_user_model.objects.create_user(username="flex_lease_ok", password="pw")
        case = _make_case_at_llm_struct(user)

        calls_log: list[dict[str, Any]] = []
        c1 = _FakeFlexClient(model="gemini-2.5-pro", outcomes=[_llm1_payload()], calls_log=calls_log)
        c2 = _FakeFlexClient(model="gemini-2.5-flash", outcomes=[_llm2_payload(str(case.case_id))], calls_log=calls_log)

        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
            patch(
                "apps.pipeline.orchestrator.renew_worker_case_lock",
                wraps=__import__("apps.cases.services", fromlist=["renew_worker_case_lock"]).renew_worker_case_lock,
            ) as renew_spy,
        ):
            run_pipeline(
                case.case_id,
                llm1_system_prompt="sp1",
                llm1_user_template="ut1",
                llm2_system_prompt="sp2",
                llm2_user_template="ut2",
            )

        assert renew_spy.call_count == 1
        reloaded = _reload(case)
        assert reloaded.status == CaseStatus.WAIT_DOCTOR
        assert reloaded.lock_token is None
        assert reloaded.locked_until is None
        assert reloaded.lock_context == ""

    def test_never_writes_or_regresses_cleaned_case_during_inflight_call(
        self, django_user_model, settings: Any
    ) -> None:
        _configure_flex(settings)
        user = django_user_model.objects.create_user(username="flex_cleaned", password="pw")
        case = _make_case_at_llm_struct(user)

        class _ClosingClient(_FakeFlexClient):
            def complete(self, *, system_prompt: str, user_prompt: str) -> str:
                # Simulate administrative closure happening while LLM1 HTTP call is in flight
                Case.objects.filter(pk=case.case_id).update(status=CaseStatus.CLEANED)
                return super().complete(system_prompt=system_prompt, user_prompt=user_prompt)

        c1 = _ClosingClient(model="gemini-2.5-pro", outcomes=[_llm1_payload()])
        c2 = _FakeFlexClient(model="gemini-2.5-flash", outcomes=[_llm2_payload(str(case.case_id))])

        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
        ):
            run_pipeline(case.case_id, llm1_system_prompt="sp1", llm1_user_template="ut1")

        reloaded = _reload(case)
        assert reloaded.status == CaseStatus.CLEANED
        assert reloaded.structured_data is None
        assert reloaded.lock_token is None
        assert not CaseEvent.objects.filter(case=reloaded, event_type="PIPELINE_FAILED").exists()
        assert not CaseEvent.objects.filter(case=reloaded, event_type="LLM1_OK").exists()
        assert not Schedule.objects.filter(name=f"llm-flex-retry:{case.case_id}").exists()

    def test_never_writes_cleaned_case_when_cleaned_at_entry(self, django_user_model, settings: Any) -> None:
        _configure_flex(settings)
        user = django_user_model.objects.create_user(username="flex_cleaned_entry", password="pw")
        case = _make_case_at_llm_struct(user)
        Case.objects.filter(pk=case.case_id).update(status=CaseStatus.CLEANED)

        calls_log: list[dict[str, Any]] = []
        c1 = _FakeFlexClient(model="gemini-2.5-pro", outcomes=[_llm1_payload()], calls_log=calls_log)
        c2 = _FakeFlexClient(model="gemini-2.5-flash", outcomes=[_llm2_payload(str(case.case_id))], calls_log=calls_log)

        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
        ):
            run_pipeline(case.case_id, llm1_system_prompt="sp1", llm1_user_template="ut1")

        assert calls_log == []
        assert _reload(case).status == CaseStatus.CLEANED


@pytest.mark.django_db
class TestOrchestratorFlexRetryAndCheckpoint:
    """R3 & R4: non-blocking retries, LLM_SUGGEST checkpoint, SLA fallback, and legacy preservation."""

    def test_503_in_llm1_within_sla_schedules_retry_and_releases_lease(self, django_user_model, settings: Any) -> None:
        _configure_flex(settings)
        user = django_user_model.objects.create_user(username="flex_llm1_503", password="pw")
        case = _make_case_at_llm_struct(user)
        now = datetime(2026, 12, 26, 15, 0, 0, tzinfo=UTC)

        c1 = _FakeFlexClient(
            model="gemini-2.5-pro",
            outcomes=[
                LlmError(
                    "Gemini request failed (kind=other, status=503)", kind="other", transient=True, status_code=503
                )
            ],
        )
        c2 = _FakeFlexClient(model="gemini-2.5-flash", outcomes=[])

        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
            patch("django.utils.timezone.now", return_value=now),
        ):
            run_pipeline(case.case_id, llm1_system_prompt="sp1", llm1_user_template="ut1")

        reloaded = _reload(case)
        assert reloaded.status == CaseStatus.LLM_STRUCT
        assert reloaded.lock_token is None
        flex_state = reloaded.llm_execution_metadata["flex_retry"]
        assert flex_state["attempts"] == 1
        assert flex_state["standard_attempts"] == 0
        assert flex_state["fallback_active"] is False
        assert flex_state["completed"] is False

        sched = Schedule.objects.get(name=f"llm-flex-retry:{case.case_id}")
        assert sched.schedule_type == Schedule.ONCE
        assert sched.cluster == "llm"
        assert sched.next_run == now + timedelta(seconds=60)

        retry_event = CaseEvent.objects.get(case=reloaded, event_type="CASE_LLM_RETRY_SCHEDULED")
        assert retry_event.payload["stage"] == "llm1"
        assert retry_event.payload["delay_seconds"] == 60
        assert retry_event.payload["status_code"] == 503
        serialized = json.dumps(retry_event.payload)
        assert NAME not in serialized
        assert CNS not in serialized
        assert not CaseEvent.objects.filter(case=reloaded, event_type="PIPELINE_FAILED").exists()

    def test_503_in_llm2_resumes_from_llm_suggest_without_calling_llm1(self, django_user_model, settings: Any) -> None:
        _configure_flex(settings)
        user = django_user_model.objects.create_user(username="flex_ckpt", password="pw")
        case = _make_case_at_llm_struct(user)
        t0 = datetime(2026, 12, 26, 15, 0, 0, tzinfo=UTC)

        llm1_calls: list[dict[str, Any]] = []
        llm2_calls: list[dict[str, Any]] = []
        c1 = _FakeFlexClient(model="gemini-2.5-pro", outcomes=[_llm1_payload()], calls_log=llm1_calls)
        c2 = _FakeFlexClient(
            model="gemini-2.5-flash",
            outcomes=[
                LlmError(
                    "Gemini request failed (kind=other, status=503)", kind="other", transient=True, status_code=503
                ),
                _llm2_payload(str(case.case_id)),
            ],
            calls_log=llm2_calls,
        )

        # First execution: LLM1 succeeds, LLM2 raises 503 -> checkpoint in LLM_SUGGEST
        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
            patch("django.utils.timezone.now", return_value=t0),
        ):
            run_pipeline(
                case.case_id,
                llm1_system_prompt="sp1",
                llm1_user_template="ut1",
                llm2_system_prompt="sp2",
                llm2_user_template="ut2",
            )

        reloaded = _reload(case)
        assert reloaded.status == CaseStatus.LLM_SUGGEST
        assert len(llm1_calls) == 1
        assert len(llm2_calls) == 1
        assert reloaded.lock_token is None
        assert Schedule.objects.filter(name=f"llm-flex-retry:{case.case_id}").exists()

        # Simulate scheduler dispatch deleting the ONCE schedule and calling execute_pipeline
        Schedule.objects.filter(name=f"llm-flex-retry:{case.case_id}").delete()

        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
            patch("django.utils.timezone.now", return_value=t0 + timedelta(seconds=60)),
        ):
            run_pipeline(
                case.case_id,
                llm1_system_prompt="sp1",
                llm1_user_template="ut1",
                llm2_system_prompt="sp2",
                llm2_user_template="ut2",
            )

        final_case = _reload(case)
        assert final_case.status == CaseStatus.WAIT_DOCTOR
        assert len(llm1_calls) == 1  # LLM1 was NOT called again
        assert len(llm2_calls) == 2
        assert CaseEvent.objects.filter(case=final_case, event_type="CASE_PROCEDURES_DETECTED").count() == 1
        assert CaseEvent.objects.filter(case=final_case, event_type="LLM1_OK").count() == 1
        assert CaseEvent.objects.filter(case=final_case, event_type="LLM2_OK").count() == 1
        assert final_case.llm_execution_metadata["flex_retry"]["completed"] is True
        assert final_case.llm_execution_metadata["llm1"]["model"] == "gemini-2.5-pro"
        assert final_case.llm_execution_metadata["llm2"]["model"] == "gemini-2.5-flash"

    def test_sla_exhausted_promotes_to_standard_with_overrides_and_completes(
        self, django_user_model, settings: Any
    ) -> None:
        _configure_flex(settings, GEMINI_FLEX_SLA_SECONDS=900, GEMINI_STANDARD_TIMEOUT_SECONDS=120)
        user = django_user_model.objects.create_user(username="flex_fallback_ok", password="pw")
        case = _make_case_at_llm_struct(user)
        started_at = datetime(2026, 12, 26, 14, 45, 30, tzinfo=UTC)  # 870s ago -> 30s left (<= 60s delay)
        now = datetime(2026, 12, 26, 15, 0, 0, tzinfo=UTC)
        case.llm_execution_metadata = {
            "provider": "gemini",
            "flex_retry": {
                "started_at": started_at.isoformat(),
                "attempts": 0,
                "standard_attempts": 0,
                "fallback_active": False,
                "completed": False,
            },
        }
        case.save(update_fields=["llm_execution_metadata"])

        calls_log: list[dict[str, Any]] = []
        c1 = _FakeFlexClient(
            model="gemini-2.5-pro",
            outcomes=[
                LlmError("Gemini 503", kind="other", transient=True, status_code=503),
                _llm1_payload(),
            ],
            calls_log=calls_log,
        )
        c2 = _FakeFlexClient(
            model="gemini-2.5-flash",
            outcomes=[_llm2_payload(str(case.case_id))],
            calls_log=calls_log,
        )

        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
            patch("django.utils.timezone.now", return_value=now),
        ):
            run_pipeline(
                case.case_id,
                llm1_system_prompt="sp1",
                llm1_user_template="ut1",
                llm2_system_prompt="sp2",
                llm2_user_template="ut2",
            )

        reloaded = _reload(case)
        assert reloaded.status == CaseStatus.WAIT_DOCTOR
        assert calls_log[0]["service_tier"] == "flex"
        assert calls_log[1] == {"model": "gemini-2.5-pro", "service_tier": "standard", "timeout_seconds": 120}
        assert calls_log[2] == {"model": "gemini-2.5-flash", "service_tier": "standard", "timeout_seconds": 120}
        assert reloaded.llm_execution_metadata["flex_fallback_used"] is True
        assert reloaded.llm_execution_metadata["flex_retry"]["fallback_active"] is True
        assert reloaded.llm_execution_metadata["flex_retry"]["completed"] is True
        assert CaseEvent.objects.filter(case=reloaded, event_type="CASE_LLM_FALLBACK_STANDARD").count() == 1

    def test_post_fallback_standard_allows_single_30s_retry_then_fails(self, django_user_model, settings: Any) -> None:
        _configure_flex(settings, GEMINI_FLEX_SLA_SECONDS=900)
        user = django_user_model.objects.create_user(username="flex_post_fb", password="pw")
        case = _make_case_at_llm_struct(user)
        started_at = datetime(2026, 12, 26, 14, 44, 0, tzinfo=UTC)  # SLA expired (remaining = 0)
        now = datetime(2026, 12, 26, 15, 0, 0, tzinfo=UTC)
        case.llm_execution_metadata = {
            "provider": "gemini",
            "flex_retry": {
                "started_at": started_at.isoformat(),
                "attempts": 2,
                "standard_attempts": 0,
                "fallback_active": False,
                "completed": False,
            },
        }
        case.save(update_fields=["llm_execution_metadata"])

        err503 = LlmError("Gemini 503", kind="other", transient=True, status_code=503)
        calls_log: list[dict[str, Any]] = []
        c1 = _FakeFlexClient(model="gemini-2.5-pro", outcomes=[err503, err503], calls_log=calls_log)
        c2 = _FakeFlexClient(model="gemini-2.5-flash", outcomes=[], calls_log=calls_log)

        # Pass 1: proactive fallback to standard (<30s SLA) -> 503 -> schedules 1st standard retry (30s)
        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
            patch("django.utils.timezone.now", return_value=now),
        ):
            run_pipeline(case.case_id, llm1_system_prompt="sp1", llm1_user_template="ut1")

        mid = _reload(case)
        assert mid.status == CaseStatus.LLM_STRUCT
        assert mid.llm_execution_metadata["flex_fallback_used"] is True
        assert mid.llm_execution_metadata["flex_retry"]["standard_attempts"] == 1
        assert CaseEvent.objects.filter(case=mid, event_type="CASE_LLM_FALLBACK_STANDARD").count() == 1
        sched = Schedule.objects.get(name=f"llm-flex-retry:{case.case_id}")
        assert sched.next_run == now + timedelta(seconds=30)
        sched.delete()

        # Pass 2 (after 30s retry): 2nd 503 in standard -> immediate FAILED
        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
            patch("django.utils.timezone.now", return_value=now + timedelta(seconds=30)),
        ):
            run_pipeline(case.case_id, llm1_system_prompt="sp1", llm1_user_template="ut1")

        failed = _reload(case)
        assert failed.status == CaseStatus.FAILED
        assert failed.lock_token is None
        assert not Schedule.objects.filter(name=f"llm-flex-retry:{case.case_id}").exists()
        assert CaseEvent.objects.filter(case=failed, event_type="CASE_LLM_FALLBACK_STANDARD").count() == 1
        assert CaseEvent.objects.filter(case=failed, event_type="PIPELINE_FAILED").exists()

    def test_permanent_400_error_fails_immediately_in_flex_mode(self, django_user_model, settings: Any) -> None:
        _configure_flex(settings)
        user = django_user_model.objects.create_user(username="flex_perm_400", password="pw")
        case = _make_case_at_llm_struct(user)

        c1 = _FakeFlexClient(
            model="gemini-2.5-pro",
            outcomes=[LlmError("Gemini 400", kind="other", transient=False, status_code=400)],
        )
        c2 = _FakeFlexClient(model="gemini-2.5-flash", outcomes=[])

        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
        ):
            run_pipeline(case.case_id, llm1_system_prompt="sp1", llm1_user_template="ut1")

        reloaded = _reload(case)
        assert reloaded.status == CaseStatus.FAILED
        assert reloaded.lock_token is None
        assert not Schedule.objects.filter(name=f"llm-flex-retry:{case.case_id}").exists()
        assert not CaseEvent.objects.filter(case=reloaded, event_type="CASE_LLM_RETRY_SCHEDULED").exists()

    def test_sla_exhausted_with_fallback_disabled_fails_immediately(self, django_user_model, settings: Any) -> None:
        _configure_flex(settings, GEMINI_FLEX_SLA_SECONDS=900, GEMINI_FLEX_FALLBACK_TO_STANDARD=False)
        user = django_user_model.objects.create_user(username="flex_no_fb", password="pw")
        case = _make_case_at_llm_struct(user)
        started_at = datetime(2026, 12, 26, 14, 45, 20, tzinfo=UTC)  # 20s remaining
        now = datetime(2026, 12, 26, 15, 0, 0, tzinfo=UTC)
        case.llm_execution_metadata = {
            "provider": "gemini",
            "flex_retry": {
                "started_at": started_at.isoformat(),
                "attempts": 0,
                "standard_attempts": 0,
                "fallback_active": False,
                "completed": False,
            },
        }
        case.save(update_fields=["llm_execution_metadata"])

        c1 = _FakeFlexClient(
            model="gemini-2.5-pro",
            outcomes=[LlmError("Gemini 503", kind="other", transient=True, status_code=503)],
        )
        c2 = _FakeFlexClient(model="gemini-2.5-flash", outcomes=[])

        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
            patch("django.utils.timezone.now", return_value=now),
        ):
            run_pipeline(case.case_id, llm1_system_prompt="sp1", llm1_user_template="ut1")

        reloaded = _reload(case)
        assert reloaded.status == CaseStatus.FAILED
        assert reloaded.lock_token is None
        assert not Schedule.objects.filter(name=f"llm-flex-retry:{case.case_id}").exists()
        assert not CaseEvent.objects.filter(case=reloaded, event_type="CASE_LLM_FALLBACK_STANDARD").exists()

    def test_non_flex_standard_mode_fails_immediately_without_schedule_or_worker_lock(
        self, django_user_model, settings: Any
    ) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-std-test-key"
        settings.GEMINI_MODEL = "gemini-2.5-flash"
        settings.LLM1_MODEL = "gemini-2.5-pro"
        settings.LLM2_MODEL = "gemini-2.5-flash"
        settings.GEMINI_SERVICE_TIER = "standard"

        user = django_user_model.objects.create_user(username="std_503", password="pw")
        case = _make_case_at_llm_struct(user)

        c1 = _FakeFlexClient(
            model="gemini-2.5-pro",
            service_tier="standard",
            outcomes=[LlmError("Gemini 503", kind="other", transient=True, status_code=503)],
        )
        c2 = _FakeFlexClient(model="gemini-2.5-flash", service_tier="standard", outcomes=[])

        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
            patch("apps.pipeline.orchestrator.claim_worker_case_lock") as claim_mock,
        ):
            run_pipeline(case.case_id, llm1_system_prompt="sp1", llm1_user_template="ut1")

        claim_mock.assert_not_called()
        reloaded = _reload(case)
        assert reloaded.status == CaseStatus.FAILED
        assert not Schedule.objects.filter(name=f"llm-flex-retry:{case.case_id}").exists()

    def test_resets_flex_retry_cycle_when_completed_is_true(self, django_user_model, settings: Any) -> None:
        _configure_flex(settings)
        user = django_user_model.objects.create_user(username="flex_reset_completed", password="pw")
        case = _make_case_at_llm_struct(user)
        old_started = datetime(2026, 12, 25, 10, 0, 0, tzinfo=UTC)
        now = datetime(2026, 12, 26, 15, 0, 0, tzinfo=UTC)
        case.llm_execution_metadata = {
            "provider": "gemini",
            "flex_fallback_used": True,
            "flex_retry": {
                "started_at": old_started.isoformat(),
                "attempts": 4,
                "standard_attempts": 1,
                "fallback_active": True,
                "completed": True,
            },
        }
        case.save(update_fields=["llm_execution_metadata"])

        calls_log: list[dict[str, Any]] = []
        c1 = _FakeFlexClient(model="gemini-2.5-pro", outcomes=[_llm1_payload()], calls_log=calls_log)
        c2 = _FakeFlexClient(model="gemini-2.5-flash", outcomes=[_llm2_payload(str(case.case_id))], calls_log=calls_log)

        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
            patch("django.utils.timezone.now", return_value=now),
        ):
            run_pipeline(
                case.case_id,
                llm1_system_prompt="sp1",
                llm1_user_template="ut1",
                llm2_system_prompt="sp2",
                llm2_user_template="ut2",
            )

        reloaded = _reload(case)
        assert reloaded.status == CaseStatus.WAIT_DOCTOR
        assert calls_log[0]["service_tier"] == "flex"
        assert calls_log[1]["service_tier"] == "flex"
        assert "flex_fallback_used" not in reloaded.llm_execution_metadata
        flex_state = reloaded.llm_execution_metadata["flex_retry"]
        assert flex_state["started_at"] == now.isoformat()
        assert flex_state["attempts"] == 0
        assert flex_state["standard_attempts"] == 0
        assert flex_state["fallback_active"] is False
        assert flex_state["completed"] is True

    def test_uses_real_google_genai_client_with_overrides_on_fallback(self, django_user_model, settings: Any) -> None:
        _configure_flex(settings, GEMINI_FLEX_SLA_SECONDS=900, GEMINI_STANDARD_TIMEOUT_SECONDS=120)
        user = django_user_model.objects.create_user(username="flex_real_client", password="pw")
        case = _make_case_at_llm_struct(user)
        started_at = datetime(2026, 12, 26, 14, 59, 40, tzinfo=UTC)  # 20s left -> <30s proactive fallback
        # Wait: sla_seconds=900 -> to have 20s left, started_at must be 880s ago
        started_at = datetime(2026, 12, 26, 14, 45, 20, tzinfo=UTC)
        now = datetime(2026, 12, 26, 15, 0, 0, tzinfo=UTC)
        case.llm_execution_metadata = {
            "provider": "gemini",
            "flex_retry": {
                "started_at": started_at.isoformat(),
                "attempts": 0,
                "standard_attempts": 0,
                "fallback_active": False,
                "completed": False,
            },
        }
        case.save(update_fields=["llm_execution_metadata"])

        sdk1_flex = MagicMock()
        sdk2_flex = MagicMock()
        sdk1_std = MagicMock()
        sdk1_std.models.generate_content.return_value = MagicMock(text=_llm1_payload())
        sdk2_std = MagicMock()
        sdk2_std.models.generate_content.return_value = MagicMock(text=_llm2_payload(str(case.case_id)))

        with (
            patch("google.genai.Client", side_effect=[sdk1_flex, sdk2_flex, sdk1_std, sdk2_std]) as client_ctor,
            patch("django.utils.timezone.now", return_value=now),
        ):
            run_pipeline(
                case.case_id,
                llm1_system_prompt="sp1",
                llm1_user_template="ut1",
                llm2_system_prompt="sp2",
                llm2_user_template="ut2",
            )

        reloaded = _reload(case)
        assert reloaded.status == CaseStatus.WAIT_DOCTOR
        assert reloaded.llm_execution_metadata["flex_fallback_used"] is True
        assert reloaded.llm_execution_metadata["llm1"]["service_tier"] == "standard"
        assert reloaded.llm_execution_metadata["llm2"]["service_tier"] == "standard"
        # First two calls from create_llm{1,2}_v4_client (420s), next two from with_overrides (120s)
        assert client_ctor.call_args_list[2].kwargs["http_options"] == {"timeout": 120_000}
        assert client_ctor.call_args_list[3].kwargs["http_options"] == {"timeout": 120_000}


class TestFlexEventLabelsAndDots:
    """R5: EVENT_LABELS and EVENT_DOT_CSS expose pt-BR labels and system dot."""

    def test_flex_events_registered_in_intake_views(self) -> None:
        assert EVENT_LABELS["CASE_LLM_RETRY_SCHEDULED"] == "Nova tentativa de análise agendada (Flex)"
        assert EVENT_LABELS["CASE_LLM_FALLBACK_STANDARD"] == "Fallback automático para tier padrão"
        assert EVENT_DOT_CSS["CASE_LLM_RETRY_SCHEDULED"] == "system"
        assert EVENT_DOT_CSS["CASE_LLM_FALLBACK_STANDARD"] == "system"
