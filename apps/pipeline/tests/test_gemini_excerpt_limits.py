"""Tests for widened excerpt max_length guards (Gemini) and safe Pydantic log summaries."""

from __future__ import annotations

import logging
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.db import DatabaseError
from pydantic import ValidationError

from apps.cases.models import Case, CaseEvent, CaseStatus
from apps.pipeline.llm1_service_v4 import Llm1V4ValidationError
from apps.pipeline.llm2_service_v4 import Llm2V4ProcedureSetMismatchError, Llm2V4ValidationError
from apps.pipeline.orchestrator import (
    _pydantic_validation_summary,
    _record_pipeline_failure,
    _safe_failure_message,
)
from apps.pipeline.schemas import llm1_v2, llm1_v3
from apps.pipeline.schemas.llm1 import Llm1Comorbidity, Llm1Medication, Llm1Summary
from apps.pipeline.schemas.llm1_v2 import Llm1ProcedureEvidenceSpanV2
from apps.pipeline.schemas.llm1_v3 import AbdominalImagingEvidenceV3
from apps.pipeline.schemas.llm1_v4 import DilationDetailV4, Llm1ResponseV4
from apps.pipeline.schemas.llm2 import Llm2Rationale
from apps.pipeline.tests.test_llm_v4_contracts import _llm1_v4_payload


class TestWidenedExcerptLimits:
    def test_abdominal_imaging_accepts_long_excerpts_and_enforces_new_caps(self) -> None:
        item = AbdominalImagingEvidenceV3(
            modality="ct",
            anatomical_site="upper_abdomen",
            report_finding_present="yes",
            evidence_context_excerpt="c" * 1500,
            finding_excerpt="f" * 600,
        )
        assert len(item.evidence_context_excerpt) == 1500
        assert len(item.finding_excerpt or "") == 600

        with pytest.raises(ValidationError):
            AbdominalImagingEvidenceV3(
                modality="ct",
                anatomical_site="upper_abdomen",
                report_finding_present="yes",
                evidence_context_excerpt="c" * 4001,
                finding_excerpt="f" * 10,
            )

        with pytest.raises(ValidationError):
            AbdominalImagingEvidenceV3(
                modality="ct",
                anatomical_site="upper_abdomen",
                report_finding_present="yes",
                evidence_context_excerpt="c" * 10,
                finding_excerpt="f" * 2001,
            )

    def test_procedure_evidence_span_accepts_600_chars_and_rejects_over_2000_or_blank(self) -> None:
        span = Llm1ProcedureEvidenceSpanV2(field_path="indication", excerpt="e" * 600)
        assert len(span.excerpt) == 600

        with pytest.raises(ValidationError):
            Llm1ProcedureEvidenceSpanV2(field_path="indication", excerpt="e" * 2001)

        with pytest.raises(ValidationError):
            Llm1ProcedureEvidenceSpanV2(field_path="indication", excerpt="   ")

    def test_dilation_detail_accepts_600_chars_and_rejects_over_2000(self) -> None:
        detail = DilationDetailV4(anatomical_site="esophagus", evidence_excerpt="d" * 600)
        assert len(detail.evidence_excerpt or "") == 600

        with pytest.raises(ValidationError):
            DilationDetailV4(anatomical_site="esophagus", evidence_excerpt="d" * 2001)

    def test_comorbidity_medication_and_llm2_rationale_accept_widened_lengths(self) -> None:
        comorbidity = Llm1Comorbidity(name="a" * 250)
        assert len(comorbidity.name) == 250

        med = Llm1Medication(
            name="m" * 250,
            medication_class="anticoagulant",
            use_status="current",
            last_dose_or_schedule="l" * 400,
            source_text_hint="s" * 800,
        )
        assert len(med.last_dose_or_schedule or "") == 400
        assert len(med.source_text_hint) == 800

        rationale = Llm2Rationale(
            short_reason="r" * 500,
            details=["d1", "d2"],
            missing_info_questions=[],
        )
        assert len(rationale.short_reason) == 500

    def test_llm2_rationale_list_limits(self) -> None:
        for count in (1, 7, 20):
            rationale = Llm2Rationale(
                short_reason="ok",
                details=[f"d{i}" for i in range(count)],
                missing_info_questions=[],
            )
            assert len(rationale.details) == count

        with pytest.raises(ValidationError):
            Llm2Rationale(short_reason="ok", details=[], missing_info_questions=[])

        with pytest.raises(ValidationError):
            Llm2Rationale(
                short_reason="ok",
                details=[f"d{i}" for i in range(21)],
                missing_info_questions=[],
            )

        for count in (0, 7, 20):
            rationale = Llm2Rationale(
                short_reason="ok",
                details=["d1"],
                missing_info_questions=[f"q{i}" for i in range(count)],
            )
            assert len(rationale.missing_info_questions) == count

        with pytest.raises(ValidationError):
            Llm2Rationale(
                short_reason="ok",
                details=["d1"],
                missing_info_questions=[f"q{i}" for i in range(21)],
            )

    def test_llm1_summary_bullet_points_limits(self) -> None:
        for count in (1, 9, 20):
            summary = Llm1Summary(one_liner="Resumo", bullet_points=[f"b{i}" for i in range(count)])
            assert len(summary.bullet_points) == count

        with pytest.raises(ValidationError):
            Llm1Summary(one_liner="Resumo", bullet_points=[])

        with pytest.raises(ValidationError):
            Llm1Summary(one_liner="Resumo", bullet_points=[f"b{i}" for i in range(21)])

    def test_evidence_spans_per_procedure_limits_across_v2_v3_v4(self) -> None:
        assert llm1_v2.MAX_EVIDENCE_SPANS_PER_PROCEDURE == 10
        assert llm1_v3.MAX_EVIDENCE_SPANS_PER_PROCEDURE == 10

        def _spans(count: int) -> list[dict[str, str]]:
            return [{"field_path": f"requested_procedures.0.{i}", "excerpt": f"Trecho {i}"} for i in range(count)]

        for procedure_type in ("eda", "colonoscopy", "cpre", "echoendoscopy"):
            for count in (4, 10):
                payload = _llm1_v4_payload(
                    procedures=[
                        {
                            "procedure_type": procedure_type,
                            "name": procedure_type,
                            "urgency": "eletivo",
                            "evidence_spans": _spans(count),
                        }
                    ]
                )
                validated = Llm1ResponseV4.model_validate(payload)
                assert len(validated.requested_procedures[0].evidence_spans) == count

            for invalid_count in (0, 11):
                payload = _llm1_v4_payload(
                    procedures=[
                        {
                            "procedure_type": procedure_type,
                            "name": procedure_type,
                            "urgency": "eletivo",
                            "evidence_spans": _spans(invalid_count),
                        }
                    ]
                )
                with pytest.raises(ValidationError):
                    Llm1ResponseV4.model_validate(payload)


class TestSafePydanticValidationSummary:
    def test_summary_formats_loc_and_type_without_leaking_phi(self) -> None:
        phi_sentinel = "PACIENTE_SENTINELA_SIGILOSO_12345"
        try:
            AbdominalImagingEvidenceV3(
                modality="ct",
                anatomical_site="upper_abdomen",
                report_finding_present="yes",
                evidence_context_excerpt="ok",
                finding_excerpt=phi_sentinel * 200,
            )
        except ValidationError as exc:
            err = Llm1V4ValidationError("LLM1 v4 schema validation failed")
            err.__cause__ = exc
        else:
            pytest.fail("Expected ValidationError")

        summary = _pydantic_validation_summary(err)
        assert "finding_excerpt:string_too_long" in summary
        assert phi_sentinel not in summary

    def test_summary_returns_empty_for_non_validation_error(self) -> None:
        assert _pydantic_validation_summary(RuntimeError("boom")) == ""

    def test_summary_masks_extra_forbidden_keys_to_prevent_phi_leak(self) -> None:
        phi_key = "chave_clinica_sensivel_123"
        try:
            Llm1Comorbidity.model_validate({"name": "HAS", phi_key: "valor"})
        except ValidationError as exc:
            err = Llm1V4ValidationError("LLM1 v4 schema validation failed")
            err.__cause__ = exc
        else:
            pytest.fail("Expected ValidationError")

        summary = _pydantic_validation_summary(err)
        assert summary == "<extra>:extra_forbidden"
        assert phi_key not in summary

    @pytest.mark.django_db
    def test_record_pipeline_failure_logs_validation_summary_without_phi(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        phi_sentinel = "PACIENTE_LOG_SENTINELA_98765"
        user = get_user_model().objects.create_user(username=f"u_{uuid.uuid4().hex[:8]}", password="x")
        case = Case.objects.create(
            case_id=uuid.uuid4(),
            agency_record_number="123456",
            status=CaseStatus.LLM_STRUCT,
            extracted_text="texto",
            created_by=user,
        )
        try:
            AbdominalImagingEvidenceV3(
                modality="ct",
                anatomical_site="upper_abdomen",
                report_finding_present="yes",
                evidence_context_excerpt="ok",
                finding_excerpt=phi_sentinel * 200,
            )
        except ValidationError as exc:
            err = Llm1V4ValidationError("LLM1 v4 schema validation failed")
            err.__cause__ = exc
        else:
            pytest.fail("Expected ValidationError")

        with caplog.at_level(logging.ERROR, logger="apps.pipeline.orchestrator"):
            _record_pipeline_failure(case_id=case.case_id, error=err)

        combined = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "validation=[finding_excerpt:string_too_long]" in combined
        assert phi_sentinel not in combined

    def test_v4_validation_errors_expose_explicit_stage(self) -> None:
        assert Llm1V4ValidationError.stage == "llm1"
        assert Llm2V4ValidationError.stage == "llm2"
        assert Llm2V4ProcedureSetMismatchError.stage == "llm2"

    def test_safe_failure_message_distinguishes_database_and_schema_errors(self) -> None:
        phi_sentinel = "PACIENTE_MSG_SENTINELA_54321"
        db_err = DatabaseError(f"CONTEXT: {phi_sentinel}")
        db_message = _safe_failure_message(db_err)
        assert "persistencia" in db_message.lower()
        assert "validacao de schema" not in db_message.lower()
        assert phi_sentinel not in db_message

        try:
            Llm2Rationale(
                short_reason="ok",
                details=[f"{phi_sentinel}_{i}" for i in range(21)],
                missing_info_questions=[],
            )
        except ValidationError as exc:
            schema_err = Llm2V4ValidationError("LLM2 v4 schema validation failed")
            schema_err.__cause__ = exc
        else:
            pytest.fail("Expected ValidationError")

        schema_message = _safe_failure_message(schema_err)
        assert "validacao de schema" in schema_message.lower()
        assert "persistencia" not in schema_message.lower()
        assert phi_sentinel not in schema_message

        assert _safe_failure_message(RuntimeError("erro de dominio controlado")) == "erro de dominio controlado"

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("error_cls", "expected_stage", "initial_status"),
        [
            (Llm1V4ValidationError, "llm1", CaseStatus.LLM_STRUCT),
            (Llm2V4ValidationError, "llm2", CaseStatus.LLM_SUGGEST),
        ],
    )
    def test_record_pipeline_failure_records_stage_schema_message_and_validation_payload(
        self,
        caplog: pytest.LogCaptureFixture,
        error_cls: type[Exception],
        expected_stage: str,
        initial_status: CaseStatus,
    ) -> None:
        phi_sentinel = "PACIENTE_EVENTO_SENTINELA_11223"
        phi_key = "chave_extra_sensivel_9988"
        user = get_user_model().objects.create_user(username=f"u_{uuid.uuid4().hex[:8]}", password="x")
        case = Case.objects.create(
            case_id=uuid.uuid4(),
            agency_record_number="654321",
            status=initial_status,
            extracted_text="texto",
            created_by=user,
        )
        try:
            Llm2Rationale.model_validate(
                {
                    "short_reason": "ok",
                    "details": [f"{phi_sentinel}_{i}" for i in range(21)],
                    "missing_info_questions": [],
                    phi_key: phi_sentinel,
                }
            )
        except ValidationError as exc:
            err = error_cls("schema validation failed")
            err.__cause__ = exc
        else:
            pytest.fail("Expected ValidationError")

        with caplog.at_level(logging.ERROR, logger="apps.pipeline.orchestrator"):
            _record_pipeline_failure(case_id=case.case_id, error=err)

        event = CaseEvent.objects.get(case=case, event_type="PIPELINE_FAILED")
        assert event.payload["stage"] == expected_stage
        assert "validacao de schema" in str(event.payload["error"]).lower()
        assert "persistencia" not in str(event.payload["error"]).lower()
        validation = str(event.payload["validation"])
        assert "details:too_long" in validation
        assert "<extra>:extra_forbidden" in validation
        assert phi_sentinel not in str(event.payload)
        assert phi_key not in str(event.payload)

        combined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
        assert f"stage={expected_stage}" in combined_logs
        assert "details:too_long" in combined_logs
        assert "<extra>:extra_forbidden" in combined_logs
        assert phi_sentinel not in combined_logs
        assert phi_key not in combined_logs
