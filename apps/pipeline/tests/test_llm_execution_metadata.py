"""Tests for Case.llm_execution_metadata, LLM1_OK/LLM2_OK metadata, and CLEANED survival."""

from __future__ import annotations

import copy
import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from apps.cases.models import Case, CaseEvent, CaseStatus
from apps.cases.procedures import set_declared_procedures
from apps.pipeline.llm import GoogleGenAIClient, OpenAiLlmClient, RecordingLlmClient
from apps.pipeline.orchestrator import run_pipeline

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
    user: Any, *, extracted_text: str = HEADER_TEXT, declared: tuple[str, ...] = ("eda",)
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


@pytest.mark.django_db
class TestLlmExecutionMetadata:
    """R1–R3: technical execution metadata on Case and LLM1_OK/LLM2_OK without PHI."""

    def test_case_defaults_to_empty_dict_and_persists_metadata(self, django_user_model) -> None:
        user = django_user_model.objects.create_user(username="meta_model_user", password="pw")
        case = Case.objects.create(created_by=user, agency_record_number="999")
        assert case.llm_execution_metadata == {}

        expected = {
            "provider": "gemini",
            "llm1": {"model": "gemini-2.5-pro", "service_tier": "standard"},
            "llm2": {"model": "gemini-2.5-flash", "service_tier": ""},
        }
        case.llm_execution_metadata = expected
        case.save()

        reloaded = _reload(case)
        assert reloaded.llm_execution_metadata == expected

    def test_orchestrator_records_gemini_metadata_and_event_payloads_without_phi(
        self, django_user_model, settings: Any
    ) -> None:
        user = django_user_model.objects.create_user(username="meta_gemini_user", password="pw")
        case = _make_case_at_llm_struct(user)

        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-secret-do-not-persist"
        settings.GEMINI_MODEL = "gemini-2.5-flash"
        settings.LLM1_MODEL = "gemini-2.5-pro"
        settings.LLM2_MODEL = ""
        settings.GEMINI_SERVICE_TIER = "standard"

        mock_sdk_client_1 = MagicMock()
        mock_sdk_client_1.models.generate_content.return_value = MagicMock(text=_llm1_payload())
        mock_sdk_client_2 = MagicMock()
        mock_sdk_client_2.models.generate_content.return_value = MagicMock(text=_llm2_payload(str(case.case_id)))

        with patch("google.genai.Client", side_effect=[mock_sdk_client_1, mock_sdk_client_2]):
            run_pipeline(
                case.case_id,
                llm1_system_prompt="sp1",
                llm1_user_template="ut1",
                llm2_system_prompt="sp2",
                llm2_user_template="ut2",
            )

        case = _reload(case)
        assert case.status == CaseStatus.WAIT_DOCTOR
        assert case.llm_execution_metadata == {
            "provider": "gemini",
            "llm1": {"model": "gemini-2.5-pro", "service_tier": "standard"},
            "llm2": {"model": "gemini-2.5-flash", "service_tier": "standard"},
        }

        llm1_ok = CaseEvent.objects.filter(case=case, event_type="LLM1_OK").latest("timestamp")
        llm2_ok = CaseEvent.objects.filter(case=case, event_type="LLM2_OK").latest("timestamp")
        assert llm1_ok.payload["provider"] == "gemini"
        assert llm1_ok.payload["model"] == "gemini-2.5-pro"
        assert llm2_ok.payload["provider"] == "gemini"
        assert llm2_ok.payload["model"] == "gemini-2.5-flash"

        for serialized in (
            json.dumps(case.llm_execution_metadata),
            json.dumps(llm1_ok.payload),
            json.dumps(llm2_ok.payload),
        ):
            assert NAME not in serialized
            assert "Maria Clara" not in serialized
            assert CNS not in serialized
            assert "gm-secret-do-not-persist" not in serialized

    def test_orchestrator_records_openai_metadata_on_default_provider(self, django_user_model, settings: Any) -> None:
        user = django_user_model.objects.create_user(username="meta_openai_user", password="pw")
        case = _make_case_at_llm_struct(user)

        settings.LLM_PROVIDER = "openai"
        settings.OPENAI_API_KEY = "sk-secret-do-not-persist"
        settings.OPENAI_MODEL = "gpt-4o"
        settings.LLM1_MODEL = ""
        settings.LLM2_MODEL = "gpt-4o-mini"

        openai_sdk_1 = MagicMock()
        openai_sdk_1.chat.completions.create.return_value = MagicMock(
            choices=[MagicMock(message=MagicMock(content=_llm1_payload()))]
        )
        openai_sdk_2 = MagicMock()
        openai_sdk_2.chat.completions.create.return_value = MagicMock(
            choices=[MagicMock(message=MagicMock(content=_llm2_payload(str(case.case_id))))]
        )

        client1 = OpenAiLlmClient(openai_sdk_1, "gpt-4o", "llm1_response", {})
        client2 = OpenAiLlmClient(openai_sdk_2, "gpt-4o-mini", "llm2_response", {})

        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=client1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=client2),
        ):
            run_pipeline(
                case.case_id,
                llm1_system_prompt="sp1",
                llm1_user_template="ut1",
                llm2_system_prompt="sp2",
                llm2_user_template="ut2",
            )

        case = _reload(case)
        assert case.status == CaseStatus.WAIT_DOCTOR
        assert case.llm_execution_metadata == {
            "provider": "openai",
            "llm1": {"model": "gpt-4o", "service_tier": ""},
            "llm2": {"model": "gpt-4o-mini", "service_tier": ""},
        }
        llm1_ok = CaseEvent.objects.filter(case=case, event_type="LLM1_OK").latest("timestamp")
        llm2_ok = CaseEvent.objects.filter(case=case, event_type="LLM2_OK").latest("timestamp")
        assert llm1_ok.payload["provider"] == "openai"
        assert llm1_ok.payload["model"] == "gpt-4o"
        assert llm2_ok.payload["provider"] == "openai"
        assert llm2_ok.payload["model"] == "gpt-4o-mini"

    def test_orchestrator_remains_compatible_with_recording_llm_client_without_metadata(
        self, django_user_model
    ) -> None:
        user = django_user_model.objects.create_user(username="meta_fake_user", password="pw")
        case = _make_case_at_llm_struct(user)
        client = RecordingLlmClient(responses=[_llm1_payload(), _llm2_payload(str(case.case_id))])

        run_pipeline(
            case.case_id,
            llm_client=client,
            llm1_system_prompt="sp1",
            llm1_user_template="ut1",
            llm2_system_prompt="sp2",
            llm2_user_template="ut2",
        )

        case = _reload(case)
        assert case.status == CaseStatus.WAIT_DOCTOR
        assert case.llm_execution_metadata == {
            "provider": "injected",
            "llm1": {"model": "", "service_tier": ""},
            "llm2": {"model": "", "service_tier": ""},
        }
        llm1_ok = CaseEvent.objects.filter(case=case, event_type="LLM1_OK").latest("timestamp")
        llm2_ok = CaseEvent.objects.filter(case=case, event_type="LLM2_OK").latest("timestamp")
        assert llm1_ok.payload["provider"] == "injected"
        assert llm1_ok.payload["model"] == ""
        assert llm2_ok.payload["provider"] == "injected"
        assert llm2_ok.payload["model"] == ""

    def test_llm_execution_metadata_survives_cleanup_completed(self, django_user_model) -> None:
        user = django_user_model.objects.create_user(username="meta_cleanup_user", password="pw")
        case = _make_case_at_llm_struct(user)

        sdk1 = MagicMock()
        sdk1.models.generate_content.return_value = MagicMock(text=_llm1_payload())
        sdk2 = MagicMock()
        sdk2.models.generate_content.return_value = MagicMock(text=_llm2_payload(str(case.case_id)))

        c1 = GoogleGenAIClient(sdk1, "gemini-2.5-pro", service_tier="standard")
        c2 = GoogleGenAIClient(sdk2, "gemini-2.5-flash", service_tier="standard")

        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
        ):
            run_pipeline(
                case.case_id,
                llm1_system_prompt="sp1",
                llm1_user_template="ut1",
                llm2_system_prompt="sp2",
                llm2_user_template="ut2",
            )

        case = _reload(case)
        expected_metadata = copy.deepcopy(case.llm_execution_metadata)
        assert expected_metadata["provider"] == "gemini"

        case.doctor_decide("deny", user=user)
        case.save()
        case.final_reply_posted(user=user)
        case.save()
        case.cleanup_triggered(user=user)
        case.save()
        case.cleanup_completed(user=user)
        case.save()

        cleaned = _reload(case)
        assert cleaned.status == CaseStatus.CLEANED
        assert cleaned.llm_execution_metadata == expected_metadata
