"""Tests for widened excerpt max_length guards (Gemini) and safe Pydantic log summaries."""

from __future__ import annotations

import logging
import uuid

import pytest
from django.contrib.auth import get_user_model
from pydantic import ValidationError

from apps.cases.models import Case, CaseStatus
from apps.pipeline.llm1_service_v4 import Llm1V4ValidationError
from apps.pipeline.orchestrator import _pydantic_validation_summary, _record_pipeline_failure
from apps.pipeline.schemas.llm1 import Llm1Comorbidity, Llm1Medication
from apps.pipeline.schemas.llm1_v2 import Llm1ProcedureEvidenceSpanV2
from apps.pipeline.schemas.llm1_v3 import AbdominalImagingEvidenceV3
from apps.pipeline.schemas.llm1_v4 import DilationDetailV4
from apps.pipeline.schemas.llm2 import Llm2Rationale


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
