"""Pipeline orchestrator — runs the procedure-neutral v4 LLM pipeline for a case.

Ties together: LLM1 v4 extraction → detection/reconciliation →
per-component preop policy → prior context per procedure →
LLM2 v4 suggestion → support synthesis → FSM transitions.

Cutover 4.0 (design D5/D14 / ADR-0010): o caminho executável é EXCLUSIVAMENTE o
contrato 4.0 (dez identidades atômicas). Serviços/schemas 3.0 permanecem como
leitores históricos e para rollback anterior ao primeiro write 4.0, mas nunca
são chamados por um job novo. Casos sem procedimentos declarados válidos em
``CaseProcedure`` falham de modo explícito/auditável (R1), nunca caem em perfil
singular/EDA.
"""

from __future__ import annotations

import copy
import json
import logging
import uuid
from collections.abc import Callable, Container
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.cases.exam_profiles import require_exam_profile
from apps.cases.models import Case, CaseEvent, CaseStatus, ProcedureType
from apps.cases.priority_signals import resolve_priority_signals
from apps.cases.procedure_review import REVIEW_APPLIED_EVENT, consume_valid_confirmation, latest_confirmation_event
from apps.cases.procedures import (
    ALLOWED_PROCEDURE_SETS,
    PROCEDURE_CATALOG,
    PROCEDURE_ORDER,
    get_detected_procedure_types,
    set_detected_procedures,
)
from apps.cases.services import claim_worker_case_lock, release_worker_case_lock, renew_worker_case_lock
from apps.intake.patient_identity import (
    PatientIdentity,
    assert_no_identity_leaks,
    build_patient_identity_review_payload,
    count_identity_occurrences,
    extract_patient_identity,
    identity_from_stored_fields,
    mask_identity_in_value,
    mask_patient_identity,
    require_maskable,
)
from apps.llm.models import PromptTemplate
from apps.pipeline.flex_retry import (
    MIN_FLEX_CALL_BUDGET_SECONDS,
    compute_flex_call_timeout,
    compute_remaining_sla,
    decide_retry_action,
)
from apps.pipeline.imaging_evidence import normalize_evidence_text, verify_abdominal_imaging_evidence
from apps.pipeline.infection_review import (
    INFECTION_EVIDENCE_ARTIFACT_KEY,
    INFECTION_EVIDENCE_FIELD,
    serialize_infection_review,
    verify_infection_evidence,
)
from apps.pipeline.llm import LlmClient, LlmError, resolve_llm_provider
from apps.pipeline.llm1_service_v4 import (
    LLM1_V4_DEFAULT_SYSTEM_PROMPT,
    LLM1_V4_DEFAULT_USER_PROMPT,
    Llm1ServiceV4,
    Llm1V4Result,
)
from apps.pipeline.llm2_service_v4 import (
    LLM2_V4_DEFAULT_SYSTEM_PROMPT,
    LLM2_V4_DEFAULT_USER_PROMPT,
    Llm2ServiceV4,
    Llm2V4Result,
    strictest_global_support,
)
from apps.pipeline.persistability import (
    assert_llm1_persistable,
    assert_llm2_persistable,
)
from apps.pipeline.policy import (
    EdaPolicyPrecheckInput,
    Llm2PolicyAlignmentInput,
    Llm2SuggestionInput,
    evaluate_procedure_policy,
    reconcile_eda_policy,
    synthesize_eda_support_context,
)
from apps.pipeline.prior_case import PriorCaseContext, lookup_prior_case_context
from apps.pipeline.procedure_reconciliation import (
    build_v2_review_payload,
    project_body_clues,
    reconcile_detected_procedures,
    serialize_procedure_precedence,
    serialize_procedure_precedence_rules,
)
from apps.pipeline.schemas.adapters import project_v4_to_llm1_shape, requested_procedure_for_type
from apps.pipeline.scope_detection import detect_procedure_occurrences, detect_requested_procedures_v4
from apps.pipeline.tasks import schedule_flex_retry

logger = logging.getLogger(__name__)


# D5/Slices 003/004/005: o writer 4.0 detecta as dez identidades; os pacotes EDA
# entram nos Slices 003 (Cápsula e Dilatação) e 004 (GTT), a família
# Retossigmoidoscopia no Slice 005 e os especializados no Slice 001.
_DETECTABLE_PROCEDURE_TYPES: tuple[str, ...] = (
    ProcedureType.EDA,
    ProcedureType.EDA_GASTROSTOMY,
    ProcedureType.EDA_CAPSULE,
    ProcedureType.EDA_DILATION,
    ProcedureType.COLONOSCOPY,
    ProcedureType.RECTOSIGMOIDOSCOPY,
    ProcedureType.RECTOSIGMOIDOSCOPY_DILATION,
    ProcedureType.RECTOSIGMOIDOSCOPY_ARGON,
    ProcedureType.ECHOENDOSCOPY,
    ProcedureType.CPRE,
)
_SCHEMA_VERSION = "4.0"

# ── Local informativo da dilatação (D6/R5) ──────────────────────────────────

_DILATION_ANATOMICAL_SITES: frozenset[str] = frozenset(
    {
        "esophagus",
        "pylorus",
        "duodenum",
        "anastomosis",
        "jejunum",
        "other",
    }
)
DILATION_SITE_NOT_DECLARED = "dilation_site_not_declared"
DILATION_SITE_EXCERPT_NOT_ANCHORED = "dilation_excerpt_not_anchored"
DILATION_SITE_EXCERPT_AMBIGUOUS = "dilation_excerpt_ambiguous"


@dataclass(frozen=True)
class DilationSiteProjection:
    """Projeção APRESENTÁVEL do local de dilatação (design D6).

    Informativa por definição: nunca cria pendência nem altera policy, sugestão
    ou disposição médica; ``reason_code`` é o motivo técnico enxuto da queda
    para ``unknown``.
    """

    anatomical_site: str
    reason_code: str = ""


def project_dilation_site(*, detail: object, main_report_text: str) -> DilationSiteProjection:
    """Ancora o local declarado no relatório principal (design D6/R5).

    O local só é projetado quando o ``evidence_excerpt`` ocorre de forma ÚNICA
    no relatório principal normalizado. Local ausente, não ancorado (trecho
    inventado) ou ambíguo (mais de uma ocorrência) cai para ``unknown`` com
    motivo técnico — nunca falha o pipeline nem muda policy/FSM.
    """
    if not isinstance(detail, dict):
        return DilationSiteProjection(
            anatomical_site="unknown",
            reason_code=DILATION_SITE_NOT_DECLARED,
        )
    anatomical_site = str(detail.get("anatomical_site") or "unknown")
    excerpt = detail.get("evidence_excerpt")
    if anatomical_site not in _DILATION_ANATOMICAL_SITES or not isinstance(excerpt, str) or not excerpt.strip():
        return DilationSiteProjection(
            anatomical_site="unknown",
            reason_code=DILATION_SITE_NOT_DECLARED,
        )
    normalized_excerpt = normalize_evidence_text(excerpt)
    normalized_report = normalize_evidence_text(main_report_text or "")
    if not normalized_excerpt or normalized_excerpt not in normalized_report:
        return DilationSiteProjection(
            anatomical_site="unknown",
            reason_code=DILATION_SITE_EXCERPT_NOT_ANCHORED,
        )
    if normalized_report.count(normalized_excerpt) > 1:
        return DilationSiteProjection(
            anatomical_site="unknown",
            reason_code=DILATION_SITE_EXCERPT_AMBIGUOUS,
        )
    return DilationSiteProjection(anatomical_site=anatomical_site)


def _project_detected_dilation_site(
    *,
    structured_data: dict[str, object],
    detected_procedure_types: tuple[str, ...],
    main_report_text: str,
) -> dict[str, object] | None:
    """Projeção consultiva do local, somente quando ``eda_dilation`` é detectada."""
    if ProcedureType.EDA_DILATION not in detected_procedure_types:
        return None
    item = requested_procedure_for_type(structured_data, ProcedureType.EDA_DILATION)
    projection = project_dilation_site(
        detail=item.get("dilation_detail"),
        main_report_text=main_report_text,
    )
    return {"anatomical_site": projection.anatomical_site, "reason_code": projection.reason_code}


# ── Revisão infecciosa consultiva de EDA + GTT (Slice 004, D7/D8) ───────────


def project_infection_review(
    *,
    structured_data: dict[str, object],
    detected_procedure_types: tuple[str, ...],
    main_report_text: str,
) -> dict[str, object] | None:
    """Verifica e projeta a revisão infecciosa do artefato 4.0 (D7/D8/R1).

    Existe SOMENTE para a identidade exata ``eda_gastrostomy`` — nenhuma outra
    variação de EDA herda o painel por família/sinal legado. A coleção é
    verificada contra o relatório principal (nunca anexos); ausência/falha de
    extração devolve ``None`` (seção vazia/neutra, nunca pendência). O DTO
    resultante NUNCA entra em ``failed_requirements``, ``priority_signals``,
    policy ou no reconciliador LLM2: é apresentação consultiva.
    """
    if detected_procedure_types != (ProcedureType.EDA_GASTROSTOMY,):
        return None
    item = requested_procedure_for_type(structured_data, ProcedureType.EDA_GASTROSTOMY)
    view = verify_infection_evidence(
        entries=item.get(INFECTION_EVIDENCE_FIELD),
        main_report_text=main_report_text,
    )
    if view.empty:
        return None
    return serialize_infection_review(view)


class _FlexHaltError(Exception):
    """Internal control-flow signal when Flex execution stops cleanly (retry scheduled or CLEANED)."""


@dataclass
class _FlexCycleState:
    started_at: datetime
    attempts: int = 0
    standard_attempts: int = 0
    fallback_active: bool = False
    completed: bool = False
    flex_fallback_used: bool = False

    @classmethod
    def from_metadata(cls, metadata: object, *, now: datetime) -> _FlexCycleState:
        raw = metadata if isinstance(metadata, dict) else {}
        flex = raw.get("flex_retry")
        if not isinstance(flex, dict) or flex.get("completed") is True:
            return cls(started_at=now)
        raw_started = flex.get("started_at")
        if not isinstance(raw_started, str) or not raw_started.strip():
            return cls(started_at=now)
        try:
            parsed = datetime.fromisoformat(raw_started)
        except ValueError:
            return cls(started_at=now)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        fallback_active = bool(flex.get("fallback_active", False))
        return cls(
            started_at=parsed,
            attempts=int(flex.get("attempts", 0) or 0),
            standard_attempts=int(flex.get("standard_attempts", 0) or 0),
            fallback_active=fallback_active,
            completed=False,
            flex_fallback_used=bool(raw.get("flex_fallback_used", False) or fallback_active),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "started_at": self.started_at.isoformat(),
            "attempts": self.attempts,
            "standard_attempts": self.standard_attempts,
            "fallback_active": self.fallback_active,
            "completed": self.completed,
        }

    def apply_to_metadata(self, metadata: dict[str, object]) -> dict[str, object]:
        updated = dict(metadata)
        updated["flex_retry"] = self.to_dict()
        if self.flex_fallback_used:
            updated["flex_fallback_used"] = True
        else:
            updated.pop("flex_fallback_used", None)
        return updated


def _is_flex_mode_enabled() -> bool:
    try:
        provider = resolve_llm_provider()
    except ValueError:
        return False
    tier = str(getattr(settings, "GEMINI_SERVICE_TIER", "") or "").strip().lower()
    return provider == "gemini" and tier == "flex"


def _assert_not_cleaned(case_id: uuid.UUID) -> None:
    status = Case.objects.filter(pk=case_id).values_list("status", flat=True).first()
    if status == CaseStatus.CLEANED:
        raise _FlexHaltError()


def _apply_client_overrides(
    client: LlmClient,
    *,
    service_tier: str | None = None,
    timeout_seconds: int | None = None,
) -> LlmClient:
    with_overrides = getattr(client, "with_overrides", None)
    if callable(with_overrides):
        return cast(LlmClient, with_overrides(service_tier=service_tier, timeout_seconds=timeout_seconds))
    return client


def _persist_flex_state(
    *,
    case: Case,
    state: _FlexCycleState,
    event_type: str | None = None,
    event_payload: dict[str, object] | None = None,
) -> None:
    with transaction.atomic():
        fresh = Case.objects.select_for_update().get(pk=case.case_id)
        if fresh.status == CaseStatus.CLEANED:
            raise _FlexHaltError()
        base_meta = dict(fresh.llm_execution_metadata) if isinstance(fresh.llm_execution_metadata, dict) else {}
        updated_meta = state.apply_to_metadata(base_meta)
        fresh.llm_execution_metadata = updated_meta
        fresh.save(update_fields=["llm_execution_metadata", "updated_at"])
        if event_type is not None:
            CaseEvent.objects.create(
                case=fresh,
                event_type=event_type,
                actor=None,
                actor_type="system",
                payload=event_payload or {},
            )
        case.llm_execution_metadata = updated_meta


def _run_flex_stage[T](
    *,
    case: Case,
    stage: Literal["llm1", "llm2"],
    base_client: LlmClient,
    state: _FlexCycleState,
    call_fn: Callable[[LlmClient], T],
) -> tuple[T, LlmClient]:
    """Execute one LLM stage under Flex SLA, 2-pass fallback, and Schedule.ONCE retry."""
    flex_timeout = int(getattr(settings, "GEMINI_FLEX_TIMEOUT_SECONDS", 420))
    standard_timeout = int(getattr(settings, "GEMINI_STANDARD_TIMEOUT_SECONDS", 120))
    sla_seconds = int(getattr(settings, "GEMINI_FLEX_SLA_SECONDS", 900))
    fallback_enabled = bool(getattr(settings, "GEMINI_FLEX_FALLBACK_TO_STANDARD", True))

    for _pass in range(2):
        _assert_not_cleaned(case.case_id)
        now = timezone.now()
        remaining_sla = compute_remaining_sla(started_at=state.started_at, now=now, sla_seconds=sla_seconds)

        if state.fallback_active:
            stage_client = _apply_client_overrides(
                base_client,
                service_tier="standard",
                timeout_seconds=standard_timeout,
            )
            effective_tier: Literal["flex", "standard"] = "standard"
        elif fallback_enabled and remaining_sla < float(MIN_FLEX_CALL_BUDGET_SECONDS):
            state.fallback_active = True
            state.flex_fallback_used = True
            _persist_flex_state(
                case=case,
                state=state,
                event_type="CASE_LLM_FALLBACK_STANDARD",
                event_payload={
                    "stage": stage,
                    "attempt": state.attempts,
                    "delay_seconds": 0,
                    "error_code": "sla_exhausted",
                    "status_code": None,
                    "remaining_sla_seconds": round(remaining_sla, 2),
                },
            )
            stage_client = _apply_client_overrides(
                base_client,
                service_tier="standard",
                timeout_seconds=standard_timeout,
            )
            effective_tier = "standard"
        else:
            call_timeout = compute_flex_call_timeout(
                flex_timeout_seconds=flex_timeout,
                remaining_sla=remaining_sla,
            )
            current_tier = str(getattr(base_client, "service_tier", "") or "").strip().lower()
            current_timeout = getattr(base_client, "timeout_seconds", None)
            if current_tier != "flex" or current_timeout != call_timeout:
                stage_client = _apply_client_overrides(
                    base_client,
                    service_tier="flex",
                    timeout_seconds=call_timeout,
                )
            else:
                stage_client = base_client
            effective_tier = "flex"

        try:
            result = call_fn(stage_client)
            _assert_not_cleaned(case.case_id)
            return result, stage_client
        except LlmError as exc:
            _assert_not_cleaned(case.case_id)
            fail_now = timezone.now()
            remaining_after = compute_remaining_sla(
                started_at=state.started_at,
                now=fail_now,
                sla_seconds=sla_seconds,
            )
            decision = decide_retry_action(
                transient=exc.transient,
                tier=effective_tier,
                attempts=state.attempts,
                standard_attempts=state.standard_attempts,
                remaining_sla=remaining_after,
                fallback_enabled=fallback_enabled,
            )
            if decision.action == "fallback_standard":
                state.fallback_active = True
                state.flex_fallback_used = True
                _persist_flex_state(
                    case=case,
                    state=state,
                    event_type="CASE_LLM_FALLBACK_STANDARD",
                    event_payload={
                        "stage": stage,
                        "attempt": state.attempts,
                        "delay_seconds": 0,
                        "error_code": exc.error_code,
                        "status_code": exc.status_code,
                        "remaining_sla_seconds": round(remaining_after, 2),
                    },
                )
                continue

            if decision.action in ("retry_flex", "retry_standard"):
                state.attempts = decision.next_attempts
                state.standard_attempts = decision.next_standard_attempts
                attempt_number = (
                    decision.next_attempts if decision.action == "retry_flex" else decision.next_standard_attempts
                )
                _persist_flex_state(
                    case=case,
                    state=state,
                    event_type="CASE_LLM_RETRY_SCHEDULED",
                    event_payload={
                        "stage": stage,
                        "tier": effective_tier,
                        "attempt": attempt_number,
                        "delay_seconds": decision.delay_seconds,
                        "error_code": exc.error_code,
                        "status_code": exc.status_code,
                        "remaining_sla_seconds": round(remaining_after, 2),
                    },
                )
                schedule_flex_retry(case.case_id, decision.delay_seconds)
                raise _FlexHaltError() from exc

            raise

    raise AssertionError("Unreachable: _run_flex_stage exceeded 2 passes")


def run_pipeline(
    case_id: uuid.UUID,
    *,
    llm_client: LlmClient | None = None,
    llm1_system_prompt: str | None = None,
    llm1_user_template: str | None = None,
    llm2_system_prompt: str | None = None,
    llm2_user_template: str | None = None,
) -> None:
    """Orchestrate the procedure-neutral v4 LLM pipeline for a case.

    FSM flow (happy path):
        LLM_STRUCT → LLM_SUGGEST → R2_POST_WIDGET → WAIT_DOCTOR
    On error at any step: → FAILED

    All injectable parameters default to production values (settings/DB).
    Override them in tests to avoid needing DB templates or real LLM calls.

    R1: o pipeline é exclusivamente 4.0. Caso sem procedimentos declarados
    válidos em ``CaseProcedure`` falha de modo explícito/auditável (PIPELINE_FAILED),
    sem cair em perfil singular/EDA nem em prompt 1.1.
    """
    flex_mode = _is_flex_mode_enabled()
    lock_token: uuid.UUID | None = None
    if flex_mode:
        lock_result = claim_worker_case_lock(
            case_id=case_id,
            allowed_statuses=(CaseStatus.LLM_STRUCT, CaseStatus.LLM_SUGGEST),
        )
        if not lock_result.acquired:
            logger.info("Skipping pipeline for case %s: %s", case_id, lock_result.reason)
            return
        lock_token = lock_result.token

    try:
        case = Case.objects.get(case_id=case_id)
        if flex_mode and case.status == CaseStatus.CLEANED:
            return

        # Use separate stage-specific clients in production mode.
        # When a single client is injected (tests), use it for both.
        if llm_client is None:
            from apps.pipeline.llm import create_llm1_v4_client, create_llm2_v4_client

            client_llm1: LlmClient = create_llm1_v4_client()
            client_llm2: LlmClient = create_llm2_v4_client()
        else:
            client_llm1 = llm_client
            client_llm2 = llm_client

        _run_v4_pipeline(
            case=case,
            client_llm1=client_llm1,
            client_llm2=client_llm2,
            llm1_system_prompt=llm1_system_prompt,
            llm1_user_template=llm1_user_template,
            llm2_system_prompt=llm2_system_prompt,
            llm2_user_template=llm2_user_template,
            flex_mode=flex_mode,
            lock_token=lock_token,
        )
    except _FlexHaltError:
        return
    except Exception as exc:
        # S1/D7: desfecho auditavel com instancia LIMPA recarregada do banco
        # (nunca regravar o objeto que falhou — pode conter artefato
        # rejeitado). Se o registro tambem falhar, a excecao sai e o worker
        # marca job failure: proibido sucesso falso.
        _record_pipeline_failure(case_id=case_id, error=exc, skip_if_cleaned=flex_mode)
    finally:
        if lock_token is not None:
            try:
                release_worker_case_lock(case_id=case_id, token=lock_token)
            except Exception:
                logger.exception("Failed to release worker_llm lock for case %s", case_id)


# ── V4 pipeline (procedure-neutral — contract 4.0) ──────────────────────────


class DeclaredProceduresMissingError(Exception):
    """Caso sem procedimentos declarados válidos na projeção ``CaseProcedure``."""


class UnsupportedDeclaredProcedureError(Exception):
    """Row de ``CaseProcedure`` com valor fora do catálogo (dado anômalo).

    Dívida herdada do Slice 001: um valor desconhecido vindo do banco falha
    explícito em vez de ser filtrado em silêncio (senão o caso pareceria ter
    procedimentos válidos).
    """


def _resolve_patient_identity(case: Case) -> PatientIdentity:
    """Identidade local do caso (PI-01): persistida ou derivada sob demanda.

    Casos históricos sem os campos preenchidos derivam do ``extracted_text``
    na hora (sem backfill); os valores derivados ficam na instância e são
    persistidos pelos saves subsequentes do pipeline.
    """
    stored = identity_from_stored_fields(
        name=case.patient_identity_name,
        social_name=case.patient_identity_social_name,
        cns=case.patient_identity_cns,
        status=case.patient_identity_status,
    )
    if stored is not None:
        return stored
    try:
        identity = extract_patient_identity(case.extracted_text or "")
    except Exception:
        identity = PatientIdentity(name=None, social_name=None, cns=None, status="failed")
    case.patient_identity_name = identity.name or ""
    case.patient_identity_social_name = identity.social_name or ""
    case.patient_identity_cns = identity.cns or ""
    case.patient_identity_status = identity.status
    return identity


def _require_declared_procedures(case: Case) -> tuple[str, ...]:
    """Declaração autoritativa de ``CaseProcedure`` (sem fallback da ponte).

    Novos jobs exigem 1–4 procedimentos declarados válidos (R1). A leitura é
    feita diretamente das rows ``declared_by_nir=True`` — não usa fallback —
    para que um caso sem projeção falhe de modo explícito/auditável em vez de
    cair em perfil singular/EDA. Um valor fora do catálogo falha explícito
    (nunca é filtrado em silêncio).
    """
    declared_values = [row.procedure_type for row in case.procedures.filter(declared_by_nir=True)]
    unknown = sorted({value for value in declared_values if value not in PROCEDURE_ORDER})
    if unknown:
        raise UnsupportedDeclaredProcedureError(
            f"Procedimento declarado fora do catálogo suportado (case_id={case.case_id}): {', '.join(unknown)}."
        )
    declared = sorted(set(declared_values), key=lambda t: PROCEDURE_ORDER[t])
    if not declared:
        raise DeclaredProceduresMissingError(
            f"Pipeline v4 exige procedimentos declarados em CaseProcedure (case_id={case.case_id}); nenhum encontrado."
        )
    return tuple(declared)


def _resolve_pipeline_signals_type(detected_procedure_types: tuple[str, ...]) -> str:
    """Profile que restringe os sinais persistidos para o conjunto detectado.

    D4: a família vem do ``profile_key`` do catálogo, então as três identidades
    de Retossigmoidoscopia reutilizam exatamente os sinais permitidos de
    Colonoscopia (e os pacotes EDA, os de EDA). EDA tem precedência histórica
    quando presente; sem conjunto detectado, o fallback é EDA.
    """
    profile_keys = {
        definition.profile_key for definition in PROCEDURE_CATALOG if definition.code in detected_procedure_types
    }
    for procedure_type in ("eda", "colonoscopy", "echoendoscopy", "cpre"):
        if procedure_type in profile_keys:
            return procedure_type
    return "eda"


# D13/D14: em writes 4.0 a Ecoendoscopia é persistida apenas como
# ``CaseProcedure`` e os pacotes atômicos cobrem os sinais equivalentes; o
# resolvedor não adiciona o MESMO código de sinal derivado.
_V4_EXCLUDED_SIGNAL_CODES: frozenset[str] = frozenset({"echoendoscopy"})

# Pacote atômico → código de sinal legado já coberto pela própria identidade.
_ATOMIC_PACKAGE_SIGNAL_CODES: dict[str, str] = {
    ProcedureType.EDA_GASTROSTOMY: "gastrostomy",
    ProcedureType.EDA_DILATION: "esophageal_dilation",
}


def _excluded_signal_codes(*, atomic_identity_types: Container[str]) -> frozenset[str]:
    """Códigos de sinal legado que um write 4.0 não persiste (design D13).

    Um sinal derivado nunca é gravado quando a identidade atômica correspondente
    já é o procedimento do caso; os artefatos históricos continuam legíveis.
    """
    return _V4_EXCLUDED_SIGNAL_CODES | {
        signal_code
        for identity_code, signal_code in _ATOMIC_PACKAGE_SIGNAL_CODES.items()
        if identity_code in atomic_identity_types
    }


def _resolve_prompt(name: str) -> tuple[str, int]:
    """Resolve conteúdo + versão de um prompt ativo (fallback com versão 0)."""
    template = PromptTemplate.get_active(name)
    if template is not None:
        return template.content, template.version
    return _get_prompt_content(name), 0


def _collect_v4_evidence_spans(structured_data: dict[str, object]) -> list[dict[str, str]]:
    """Spans comuns + por procedimento para payload enxuto de revisão (R8)."""
    spans: list[dict[str, str]] = []
    common = structured_data.get("common_preop")
    if isinstance(common, dict):
        raw = common.get("evidence_spans")
        if isinstance(raw, list):
            spans.extend(item for item in raw if isinstance(item, dict))
    if isinstance(common, dict):
        raw_imaging = common.get("abdominal_imaging")
        if isinstance(raw_imaging, list):
            for imaging in raw_imaging:
                if not isinstance(imaging, dict):
                    continue
                excerpt = imaging.get("finding_excerpt") or imaging.get("evidence_context_excerpt")
                if isinstance(excerpt, str) and excerpt.strip():
                    spans.append({"field_path": "common_preop.abdominal_imaging", "excerpt": excerpt.strip()})
    raw_procedures = structured_data.get("requested_procedures")
    if isinstance(raw_procedures, list):
        for procedure in raw_procedures:
            if not isinstance(procedure, dict):
                continue
            raw_spans = procedure.get("evidence_spans")
            if isinstance(raw_spans, list):
                spans.extend(item for item in raw_spans if isinstance(item, dict))
    return spans


def _build_llm2_structured_data_view(
    *,
    llm1_structured_data: dict[str, object],
    detected_procedure_types: tuple[str, ...],
) -> dict[str, object]:
    """Visão efêmera do LLM1 para o LLM2 (D1/ADR-0004).

    Cópia profunda com ``requested_procedures`` restrito ao conjunto
    reconciliado, na ordem canônica recebida e reaproveitando somente itens
    originais. Não muta o artefato persistido e nunca sintetiza item clínico
    ausente; campos comuns, summary e evidências são preservados.

    D7/D8: ``INFECTION_EVIDENCE_FIELD`` é removido da cópia — a coleção
    infecciosa é apresentação consultiva, nunca regra do reconciliador LLM2.
    """
    view = copy.deepcopy(llm1_structured_data)
    original_items = view.get("requested_procedures")
    if not isinstance(original_items, list):
        return view
    items_by_type: dict[str, dict[str, object]] = {}
    for item in original_items:
        if isinstance(item, dict) and isinstance(item.get("procedure_type"), str):
            item.pop(INFECTION_EVIDENCE_FIELD, None)
            items_by_type.setdefault(item["procedure_type"], item)
    view["requested_procedures"] = [
        items_by_type[procedure_type] for procedure_type in detected_procedure_types if procedure_type in items_by_type
    ]
    return view


def _extract_client_metadata(client: LlmClient) -> tuple[str, str, str]:
    """Extract strictly technical (provider, model, service_tier) from an LLM client."""
    raw_provider = getattr(client, "provider", None)
    raw_model = getattr(client, "model", None)
    raw_tier = getattr(client, "service_tier", None)
    provider = str(raw_provider).strip() if isinstance(raw_provider, str) and raw_provider.strip() else "injected"
    model = str(raw_model).strip() if isinstance(raw_model, str) and raw_model.strip() else ""
    service_tier = str(raw_tier).strip() if isinstance(raw_tier, str) and raw_tier.strip() else ""
    return provider, model, service_tier


def _run_v4_pipeline(
    *,
    case: Case,
    client_llm1: LlmClient,
    client_llm2: LlmClient,
    llm1_system_prompt: str | None,
    llm1_user_template: str | None,
    llm2_system_prompt: str | None,
    llm2_user_template: str | None,
    flex_mode: bool = False,
    lock_token: uuid.UUID | None = None,
) -> None:
    """Pipeline procedure-neutral 4.0 (uma análise conjunta por estágio).

        O LLM2 pode usar retries corretivos limitados sem dividir a análise por
        procedimento. Fluxo entregue (R1–R8): LLM1 4.0 (história comum + requested_procedures das
    dez identidades) → detecção/reconciliação D7 → projeção atômica → policy por
        componente → prior context por componente (D10) → LLM2 4.0 (conjunto exato) →
        suporte global mais restritivo → WAIT_DOCTOR com relatório neutro legível.
        Gates de revisão NIR (combined→single, mismatch, unknown) nunca executam
        LLM2.
    """
    flex_state = _FlexCycleState.from_metadata(case.llm_execution_metadata, now=timezone.now()) if flex_mode else None
    declared = _require_declared_procedures(case)

    # ── 0. Identidade local + cópia mascarada (PI-01/PI-03/PI-09) ───────
    # Fronteira única: nenhum texto derivado de ``extracted_text`` chega ao
    # LLM sem máscara. Ambiguidade/falha falha fechado antes de qualquer
    # chamada; o original permanece intacto em ``Case.extracted_text``.
    identity = _resolve_patient_identity(case)
    require_maskable(identity)
    llm_text = mask_patient_identity(case.extracted_text or "", identity)
    assert_no_identity_leaks(llm_text, identity)
    masked_counts = count_identity_occurrences(case.extracted_text or "", identity)

    resuming_llm_suggest = case.status == CaseStatus.LLM_SUGGEST
    if resuming_llm_suggest:
        if not isinstance(case.structured_data, dict):
            raise ValueError(f"Case {case.case_id} in LLM_SUGGEST is missing persisted structured_data.")
        structured_data: dict[str, object] = case.structured_data
        detected_types = get_detected_procedure_types(case)
        if not detected_types:
            raise ValueError(f"Case {case.case_id} in LLM_SUGGEST has no detected procedures persisted.")

        existing_meta: dict[str, object] = (
            dict(case.llm_execution_metadata) if isinstance(case.llm_execution_metadata, dict) else {}
        )
        raw_llm1_meta = existing_meta.get("llm1")
        llm1_meta: dict[str, object] = dict(raw_llm1_meta) if isinstance(raw_llm1_meta, dict) else {}
        raw_provider1 = existing_meta.get("provider")
        provider1 = (
            str(raw_provider1).strip() if isinstance(raw_provider1, str) and raw_provider1.strip() else "injected"
        )
        model1 = str(llm1_meta.get("model", "") or "")
        tier1 = str(llm1_meta.get("service_tier", "") or "")

        latest_detected_event = (
            CaseEvent.objects.filter(case=case, event_type="CASE_PROCEDURES_DETECTED")
            .order_by("-timestamp", "-id")
            .first()
        )
        detected_payload: dict[str, object] = (
            dict(latest_detected_event.payload)
            if latest_detected_event is not None and isinstance(latest_detected_event.payload, dict)
            else {}
        )
        raw_prec_meta = detected_payload.get("procedure_precedence")
        precedence_metadata = raw_prec_meta if isinstance(raw_prec_meta, dict) else None
        raw_prec_rules = detected_payload.get("procedure_precedence_rules")
        precedence_rules = raw_prec_rules if isinstance(raw_prec_rules, list) else []

        human_confirmation = False
        confirmation_event = None
        latest_confirm = latest_confirmation_event(case)
        if (
            latest_confirm is not None
            and CaseEvent.objects.filter(
                case=case,
                event_type=REVIEW_APPLIED_EVENT,
                payload__confirmation_event_id=latest_confirm.pk,
            ).exists()
        ):
            human_confirmation = True
            confirmation_event = latest_confirm
    else:
        # ── 1. LLM1 4.0 — uma chamada ────────────────────────────────────────
        if llm1_system_prompt is not None:
            sp1, sp1_version = llm1_system_prompt, 0
        else:
            sp1, sp1_version = _resolve_prompt("exam_llm1_system")
        if llm1_user_template is not None:
            ut1, ut1_version = llm1_user_template, 0
        else:
            ut1, ut1_version = _resolve_prompt("exam_llm1_user")

        def _invoke_llm1(stage_client: LlmClient) -> Llm1V4Result:
            return Llm1ServiceV4(stage_client).run(
                case_id=str(case.case_id),
                agency_record_number=case.agency_record_number,
                extracted_text=llm_text,
                declared_procedure_types=declared,
                system_prompt=sp1,
                user_prompt_template=ut1,
                prompt_system_version=sp1_version,
                prompt_user_version=ut1_version,
            )

        if flex_mode:
            assert flex_state is not None
            result1, used_client_llm1 = _run_flex_stage(
                case=case,
                stage="llm1",
                base_client=client_llm1,
                state=flex_state,
                call_fn=_invoke_llm1,
            )
        else:
            result1 = _invoke_llm1(client_llm1)
            used_client_llm1 = client_llm1

        # PI-06: scrub da saída do LLM1 — o modelo não é fonte de identidade.
        # O nome persistido vem da extração local (PI-02), nunca da resposta.
        scrubbed_structured = mask_identity_in_value(result1.structured_data, identity)
        if isinstance(scrubbed_structured, dict):
            result1.structured_data = scrubbed_structured
            patient = result1.structured_data.get("patient")
            if isinstance(patient, dict) and identity.name:
                patient["name"] = identity.name
        result1.summary_text = mask_patient_identity(result1.summary_text, identity)

        # S1/D7 (R1/R2): rejeitar U+0000 ANTES de qualquer write/projecao.
        # Fronteira obrigatoria tambem com clientes injetados; sem sanitizacao.
        assert_llm1_persistable(
            structured_data=result1.structured_data,
            summary_text=result1.summary_text,
        )

        if flex_mode:
            _assert_not_cleaned(case.case_id)

        structured_data = result1.structured_data
        case.structured_data = structured_data
        case.summary_text = result1.summary_text
        provider1, model1, tier1 = _extract_client_metadata(used_client_llm1)
        meta1: dict[str, object] = (
            dict(case.llm_execution_metadata) if isinstance(case.llm_execution_metadata, dict) else {}
        )
        meta1["provider"] = provider1
        meta1["llm1"] = {"model": model1, "service_tier": tier1}
        if flex_state is not None:
            meta1 = flex_state.apply_to_metadata(meta1)
        case.llm_execution_metadata = meta1

        # ── 2. Detecção + reconciliação (D7) ───────────────────────────────
        detection = detect_requested_procedures_v4(
            llm1_structured_data=structured_data,
            cleaned_text=llm_text,
        )
        occurrences = detect_procedure_occurrences(
            llm1_structured_data=structured_data,
            cleaned_text=llm_text,
        )
        strong = tuple(t for t in _DETECTABLE_PROCEDURE_TYPES if detection[t]["strong"])
        any_evidence = tuple(t for t in _DETECTABLE_PROCEDURE_TYPES if detection[t]["any"])
        # Slice 004 (R3): o item estruturado contraditado por ocorrência não-atual
        # acompanha a reconciliação. ``.get`` protege entradas sem o campo (dicts
        # derivados de v3 antes desta slice).
        conflicting = tuple(t for t in _DETECTABLE_PROCEDURE_TYPES if detection[t].get("conflicting"))
        reconciliation = reconcile_detected_procedures(
            declared=declared,
            strong=strong,
            any_evidence=any_evidence,
            occurrences=occurrences,
            conflicting=conflicting,
        )

        # ── S2/D4: confirmação humana válida define o conjunto EFETIVO ──────
        # Sem confirmação a reconciliação automática continua autoritativa
        # (ADR-0011). Com confirmação válida o conjunto confirmado substitui o
        # gate de procedimento — sem reemitir revisão pela mesma divergência.
        # União bruta e artefato LLM1 permanecem intactos; o evento APPLIED
        # registra automático × efetivo com proveniência explícita. Evento
        # legado de correção nunca tem autoridade (D8).
        effective_procedures, confirmation_event = consume_valid_confirmation(case)
        human_confirmation = effective_procedures is not None
        detected_types = effective_procedures or reconciliation.detected_procedure_types

        # ── 3. Projeção de detecção atômica (R4) ───────────────────────────
        # Slice 007/R3: a projeção só é escrita quando o conjunto detectado é
        # projetável — vazio ou pertencente a ``ALLOWED_PROCEDURE_SETS``. A
        # reconciliação pode devolver ``nir_review`` com conjunto fora da matriz
        # (ex.: duas solicitações independentes ``Solicito EDA. Solicito CPRE.``);
        # projetar esse conjunto levantaria ValueError e derrubaria o caso em
        # PIPELINE_FAILED em vez do estado de revisão NIR desenhado (D2).
        # Singletons válidos de mismatch (declarado EDA + detectado Ecoendoscopia)
        # continuam projetados e chegam à revisão. O conjunto efetivo confirmado
        # é sempre projetável (matriz validada no helper de domínio).
        if flex_mode:
            _assert_not_cleaned(case.case_id)
        if not detected_types or frozenset(detected_types) in ALLOWED_PROCEDURE_SETS:
            set_detected_procedures(
                case=case,
                detected_types=detected_types,
            )

        # Sinais prioritários por projeção compatível (R5/D7/D13): EDA quando
        # presente, senão o próprio tipo detectado restringe os códigos permitidos.
        # Em 4.0 a Ecoendoscopia e os códigos de sinal já cobertos por um pacote
        # atômico (GTT/dilatação) não são persistidos (D13/D14).
        signals_type = _resolve_pipeline_signals_type(detected_types)
        signals_projection = project_v4_to_llm1_shape(
            v4_data=structured_data,
            procedure_type=signals_type,
        )
        case.priority_signals = resolve_priority_signals(
            structured_data=signals_projection,
            source_text=llm_text,
            exam_type=signals_type,
            excluded_signal_codes=_excluded_signal_codes(atomic_identity_types=set(declared) | set(detected_types)),
        )

        # ── 4. Eventos de detecção (R8: versões de schema/prompt + conjuntos) ─
        # D3/ADR-0008: quando a precedência especializada suprimiu EDA/Colonoscopia,
        # o mesmo metadado enxuto (regra/selecionado/suprimidos, sem texto clínico)
        # acompanha o evento de detecção, a sugestão final e o payload de revisão.
        precedence_metadata = serialize_procedure_precedence(reconciliation)
        # D3/Slice 003: a lista aditiva registra TODAS as reduções aplicadas (o dict
        # acima preserva a mais significativa para os consumidores existentes).
        precedence_rules = serialize_procedure_precedence_rules(reconciliation)
        detection_payload: dict[str, object] = {
            "schema_version": _SCHEMA_VERSION,
            "declared_procedures": list(declared),
            # D3/ADR-0011 (R5): o evento registra a UNIÃO BRUTA do ponto de decisão,
            # não o conjunto reconciliado — na passada de resolução
            # ``detected_procedure_types`` carrega o declarado e não pode ser a fonte
            # do histórico append-only (a união crua vem de
            # ``conflicting_evidence_types``).
            "detected_procedures": list(reconciliation.conflicting_evidence_types),
            "reason_code": reconciliation.reason_code,
            "prompt_system_name": result1.prompt_system_name,
            "prompt_system_version": result1.prompt_system_version,
            "prompt_user_name": result1.prompt_user_name,
            "prompt_user_version": result1.prompt_user_version,
        }
        if precedence_metadata is not None:
            detection_payload["procedure_precedence"] = precedence_metadata
        if precedence_rules:
            detection_payload["procedure_precedence_rules"] = precedence_rules
        if flex_mode:
            _assert_not_cleaned(case.case_id)
        case._record_event("CASE_PROCEDURES_DETECTED", payload=detection_payload)
        case.save()
        if reconciliation.upgraded:
            case._record_event(
                "PROCEDURE_SELECTION_AUTO_UPGRADED",
                payload={
                    "schema_version": _SCHEMA_VERSION,
                    "declared_procedures": list(declared),
                    "detected_procedures": list(reconciliation.detected_procedure_types),
                    "reason_code": reconciliation.reason_code,
                },
            )
            case.save()

        # ── 5. Gate de revisão NIR (sem LLM2) ──────────────────────────────
        # S2/D4: com confirmação humana válida a divergência detector×NIR não
        # reabre identificação — o conjunto efetivo segue à análise e a
        # aplicação fica auditada (sistema) antes de continuar.
        if human_confirmation:
            assert confirmation_event is not None
            case._record_event(
                REVIEW_APPLIED_EVENT,
                payload={
                    "confirmation_event_id": confirmation_event.pk,
                    "automatic_procedures": list(reconciliation.conflicting_evidence_types),
                    "effective_procedures": list(detected_types),
                },
            )
            case.save()
        if reconciliation.action == "nir_review" and not human_confirmation:
            review_payload = build_v2_review_payload(
                case_id=str(case.case_id),
                agency_record_number=case.agency_record_number,
                reason_code=reconciliation.reason_code,
                reason_text=reconciliation.reason_text,
                declared=declared,
                detected=reconciliation.detected_procedure_types,
                evidence_spans=_collect_v4_evidence_spans(structured_data),
                body_clues=project_body_clues(occurrences),
            )
            if precedence_metadata is not None:
                review_payload = {**review_payload, "procedure_precedence": precedence_metadata}
            if precedence_rules:
                review_payload = {**review_payload, "procedure_precedence_rules": precedence_rules}
            case.suggested_action = review_payload
            case.save()
            case._record_event(
                "EDA_SCOPE_GATED_MANUAL_REVIEW",
                payload=review_payload,
            )
            case.save()
            reason_code = str(review_payload.get("reason_code", ""))
            case.scope_gate_bypass(reason_code=reason_code)
            if flex_state is not None:
                flex_state.completed = True
                meta_gate = dict(case.llm_execution_metadata) if isinstance(case.llm_execution_metadata, dict) else {}
                case.llm_execution_metadata = flex_state.apply_to_metadata(meta_gate)
            case.save()
            case._record_event("FINAL_REPLY_POSTED")
            case.save()
            return

        # ── 6. LLM1 concluído (LLM_STRUCT → LLM_SUGGEST) ──────────────────
        if flex_mode:
            _assert_not_cleaned(case.case_id)
        case.llm1_complete(
            success=True,
            user=None,
            payload=_build_v4_llm1_ok_payload(
                case,
                result1,
                identity_status=identity.status,
                masked_counts=masked_counts,
                provider=provider1,
                model=model1,
            ),
        )
        case.save()

        if flex_mode and lock_token is not None:
            _assert_not_cleaned(case.case_id)
            if not renew_worker_case_lock(case_id=case.case_id, token=lock_token):
                logger.warning("Lost worker_llm lock between LLM1 and LLM2 for case %s", case.case_id)
                raise _FlexHaltError()

    # ── 7. Policy determinística por componente (R5/D8) ────────────────
    # A imagem abdominal é verificada deterministicamente ANTES da policy: a
    # hard rule consome SOMENTE evidência ancorada no relatório principal (D6).
    latest_llm1_ok = (
        CaseEvent.objects.filter(case=case, event_type="LLM1_OK").order_by("-timestamp", "-id").first()
        if resuming_llm_suggest
        else None
    )
    common_preop = structured_data.get("common_preop")
    raw_imaging = common_preop.get("abdominal_imaging") if isinstance(common_preop, dict) else None
    verified_imaging = verify_abdominal_imaging_evidence(
        entries=raw_imaging,
        main_report_text=llm_text,
    )
    policy_results: dict[str, dict[str, object]] = {}
    for procedure_type in detected_types:
        projection = project_v4_to_llm1_shape(
            v4_data=structured_data,
            procedure_type=procedure_type,
        )
        decision = evaluate_procedure_policy(
            structured_data=projection,
            procedure_type=procedure_type,
            verified_imaging=verified_imaging.outcomes,
        )
        policy_results[procedure_type] = decision
        if (
            latest_llm1_ok is None
            or not CaseEvent.objects.filter(
                case=case,
                event_type="EDA_PREOP_POLICY_DECISION",
                timestamp__gte=latest_llm1_ok.timestamp,
                payload__procedure_type=procedure_type,
            ).exists()
        ):
            case._record_event(
                "EDA_PREOP_POLICY_DECISION",
                payload={**decision, "procedure_type": procedure_type, "schema_version": _SCHEMA_VERSION},
            )
            case.save()

    # ── 8. Prior case por componente (D10) ─────────────────────────────
    prior_contexts: dict[str, dict[str, object]] = {}
    for procedure_type in detected_types:
        context = lookup_prior_case_context(
            case_id=case.case_id,
            agency_record_number=case.agency_record_number,
            procedure_type=procedure_type,
        )
        # PI-06/PI-08: reason de caso anterior é texto livre e pode citar o
        # paciente; decided_by (autoria profissional) é preservado.
        scrubbed_prior = mask_identity_in_value(_serialize_prior_context(context), identity)
        prior_contexts[procedure_type] = scrubbed_prior if isinstance(scrubbed_prior, dict) else {}
        if context.prior_case is not None and (
            latest_llm1_ok is None
            or not CaseEvent.objects.filter(
                case=case,
                event_type="PRIOR_CASE_LOOKUP",
                timestamp__gte=latest_llm1_ok.timestamp,
                payload__procedure_type=procedure_type,
            ).exists()
        ):
            case._record_event(
                "PRIOR_CASE_LOOKUP",
                payload={
                    "procedure_type": procedure_type,
                    "schema_version": _SCHEMA_VERSION,
                    "prior_case_id": context.prior_case.prior_case_id,
                    "decision": context.prior_case.decision,
                    "reason": context.prior_case.reason,
                    "decided_at": context.prior_case.decided_at,
                    "decided_by": context.prior_case.decided_by,
                    "decided_by_role": context.prior_case.decided_by_role,
                    "prior_denial_count_7d": context.prior_denial_count_7d,
                },
            )
            case.save()

    # ── 9. LLM2 4.0 — análise conjunta com conjunto exato (R6) ──────────
    if llm2_system_prompt is not None:
        sp2, sp2_version = llm2_system_prompt, 0
    else:
        sp2, sp2_version = _resolve_prompt("exam_llm2_system")
    if llm2_user_template is not None:
        ut2, ut2_version = llm2_user_template, 0
    else:
        ut2, ut2_version = _resolve_prompt("exam_llm2_user")

    llm2_structured_data_view = _build_llm2_structured_data_view(
        llm1_structured_data=structured_data,
        detected_procedure_types=detected_types,
    )
    # PI-06: a view do LLM2 nunca carrega a identidade injetada localmente
    # no artefato persistido; guarda falha fechado antes da chamada.
    scrubbed_view = mask_identity_in_value(llm2_structured_data_view, identity)
    if isinstance(scrubbed_view, dict):
        llm2_structured_data_view = scrubbed_view
    assert_no_identity_leaks(json.dumps(llm2_structured_data_view, ensure_ascii=False), identity)
    assert_no_identity_leaks(json.dumps(prior_contexts, ensure_ascii=False), identity)
    if human_confirmation:
        # S2/D5: origem humana NO CONTEXTO DA CHAMADA (fora do JSON LLM1
        # persistido); a justificativa livre do NIR nunca vira instrução de
        # sistema. Item ausente = dado específico não extraído, sem
        # autorização para adicionar procedimentos ou inventar evidence_spans.
        assert confirmation_event is not None
        confirmed_list = ", ".join(detected_types)
        ut2 = (
            f"{ut2}\n\nContexto de origem humana: o NIR confirmou o conjunto"
            f" [{confirmed_list}] (evento {confirmation_event.pk}) após revisão"
            " manual. Itens sem dados específicos não foram extraídos —"
            " analise com dados comuns/unknown, sem adicionar procedimentos"
            " nem inventar evidence_spans."
        )

    def _invoke_llm2(stage_client: LlmClient) -> Llm2V4Result:
        return Llm2ServiceV4(stage_client).run(
            case_id=str(case.case_id),
            agency_record_number=case.agency_record_number,
            llm1_structured_data=llm2_structured_data_view,
            detected_procedure_types=detected_types,
            policy_results=policy_results,
            prior_contexts=prior_contexts,
            system_prompt=sp2,
            user_prompt_template=ut2,
        )

    if flex_mode:
        assert flex_state is not None
        result2, used_client_llm2 = _run_flex_stage(
            case=case,
            stage="llm2",
            base_client=client_llm2,
            state=flex_state,
            call_fn=_invoke_llm2,
        )
    else:
        result2 = _invoke_llm2(client_llm2)
        used_client_llm2 = client_llm2

    # S1/D7 (R1/R2): rejeitar U+0000 antes de recomendacao/WAIT_DOCTOR.
    assert_llm2_persistable(procedure_recommendations=result2.procedure_recommendations)

    # ── 10. Reconciliação por item + suporte global (D8) ──────────────
    # D6/R5: o local da dilatação é ancorado no relatório principal ANTES da
    # montagem do payload médico; local ausente/inventado/ambíguo projeta
    # ``unknown`` com motivo técnico e nunca muda policy ou disposição.
    dilation_site_projection = _project_detected_dilation_site(
        structured_data=structured_data,
        detected_procedure_types=detected_types,
        main_report_text=llm_text,
    )
    recommendations: list[dict[str, object]] = []
    for item in result2.procedure_recommendations:
        procedure_type = str(item["procedure_type"])
        projection = project_v4_to_llm1_shape(
            v4_data=structured_data,
            procedure_type=procedure_type,
        )
        profile = require_exam_profile(procedure_type)
        precheck = _build_policy_precheck(
            projection,
            allow_foreign_body_exception=profile.allows_foreign_body_exception,
        )
        reconciled = reconcile_eda_policy(precheck=precheck, llm2=_build_llm2_suggestion_input(item))
        # Invariante legada (R5/R6): a política determinística vence o LLM. Se
        # ``evaluate_procedure_policy`` negou (exames mínimos, thresholds, gates
        # condicionais), a sugestão final do item é ``deny``.
        suggestion = reconciled.suggestion
        if policy_results[procedure_type].get("decision") == "deny":
            suggestion = "deny"
        support_ctx = synthesize_eda_support_context(structured_data=projection)
        contradictions = [
            {
                "rule": c.rule,
                "field": c.field,
                "previous_value": c.previous_value,
                "reconciled_value": c.reconciled_value,
            }
            for c in reconciled.contradictions
        ]
        recommendation: dict[str, object] = {
            **item,
            "suggestion": suggestion,
            "policy_alignment": {
                "excluded_request": reconciled.policy_alignment.excluded_request,
                "labs_ok": reconciled.policy_alignment.labs_ok,
                "ecg_ok": reconciled.policy_alignment.ecg_ok,
                "pediatric_flag": reconciled.policy_alignment.pediatric_flag,
                "notes": reconciled.policy_alignment.notes,
            },
            "contradictions": contradictions,
            # Suporte por componente é recomendação (soft) do LLM2 4.0;
            # a síntese determinística de ASA segue apenas para exibição.
            "support_recommendation": item["support_recommendation"],
            "asa": {
                "bucket": support_ctx.asa_bucket,
                "display_text": support_ctx.asa_display,
            },
            "preop_decision": policy_results[procedure_type],
        }
        if dilation_site_projection is not None and procedure_type == ProcedureType.EDA_DILATION:
            recommendation["dilation_detail"] = dilation_site_projection
        recommendations.append(recommendation)

    global_support = strictest_global_support(tuple(str(r["support_recommendation"]) for r in recommendations))
    # D7/R1: a revisão infecciosa é consultiva e exclusiva de EDA + GTT; ela
    # acompanha o artefato 4.0 de apresentação, nunca a policy/priority signals.
    infection_review = project_infection_review(
        structured_data=structured_data,
        detected_procedure_types=detected_types,
        main_report_text=llm_text,
    )
    if flex_mode:
        _assert_not_cleaned(case.case_id)
    case.suggested_action = {
        "schema_version": _SCHEMA_VERSION,
        "procedure_recommendations": recommendations,
        "global_support_recommendation": global_support,
    }
    if infection_review is not None:
        case.suggested_action[INFECTION_EVIDENCE_ARTIFACT_KEY] = infection_review
    if human_confirmation:
        assert confirmation_event is not None
        case.suggested_action["nir_procedure_review"] = {
            "confirmation_event_id": confirmation_event.pk,
            "effective_procedures": list(detected_types),
        }
    if precedence_metadata is not None:
        case.suggested_action["procedure_precedence"] = precedence_metadata
    if precedence_rules:
        case.suggested_action["procedure_precedence_rules"] = precedence_rules
    provider2, model2, tier2 = _extract_client_metadata(used_client_llm2)
    top_provider = provider1 if provider1 != "injected" else provider2
    meta2: dict[str, object] = (
        dict(case.llm_execution_metadata) if isinstance(case.llm_execution_metadata, dict) else {}
    )
    meta2["provider"] = top_provider
    meta2["llm1"] = {"model": model1, "service_tier": tier1}
    meta2["llm2"] = {"model": model2, "service_tier": tier2}
    if flex_state is not None:
        flex_state.completed = True
        meta2 = flex_state.apply_to_metadata(meta2)
    case.llm_execution_metadata = meta2
    case.save()

    # ── 11. Transições finais (LLM_SUGGEST → R2_POST_WIDGET → WAIT_DOCTOR) ─
    # llm2_complete não aceita payload (ao contrário de llm1_complete); o evento
    # LLM2_OK do fluxo v2 é re-registrado com payload enxuto ANTES do save — o
    # slot _pending_event é sobrescrito, persistindo exatamente UM evento com a
    # auditoria de prompt/schema (R8), sem alterar FSM.
    case.llm2_complete(success=True, user=None)
    case._record_event(
        "LLM2_OK",
        payload=_build_v4_llm2_ok_payload(
            case=case,
            prompt_system_version=sp2_version,
            prompt_user_version=ut2_version,
            detected_procedure_types=detected_types,
            provider=provider2,
            model=model2,
        ),
    )
    case.save()
    case.ready_for_doctor()
    case.save()


def _build_v4_llm1_ok_payload(
    case: Case,
    result1: Llm1V4Result,
    *,
    identity_status: str = "",
    masked_counts: dict[str, int] | None = None,
    provider: str = "injected",
    model: str = "",
) -> dict[str, object]:
    """Payload enxuto de LLM1_OK para contrato 4.0 (sem texto clínico integral)."""
    return {
        "schema_version": _SCHEMA_VERSION,
        "patient_identity_status": identity_status,
        "patient_identity_masked_counts": masked_counts or {},
        "summary_text": case.summary_text,
        "priority_signal_codes": [signal["code"] for signal in case.priority_signals],
        "prompt_system_name": result1.prompt_system_name,
        "prompt_system_version": result1.prompt_system_version,
        "prompt_user_name": result1.prompt_user_name,
        "prompt_user_version": result1.prompt_user_version,
        "provider": provider,
        "model": model,
    }


def _build_v4_llm2_ok_payload(
    *,
    case: Case,
    prompt_system_version: int,
    prompt_user_version: int,
    detected_procedure_types: tuple[str, ...],
    provider: str = "injected",
    model: str = "",
) -> dict[str, object]:
    """Payload enxuto de LLM2_OK para contrato 4.0 (R8, sem texto clínico)."""
    return {
        "schema_version": _SCHEMA_VERSION,
        "prompt_system_name": "exam_llm2_system",
        "prompt_system_version": prompt_system_version,
        "prompt_user_name": "exam_llm2_user",
        "prompt_user_version": prompt_user_version,
        "detected_procedures": list(detected_procedure_types),
        "provider": provider,
        "model": model,
    }


def _serialize_prior_context(context: PriorCaseContext) -> dict[str, object]:
    """Serializa PriorCaseContext por componente para o prompt do LLM2 (D10)."""
    if context.prior_case is None:
        return {"prior_case": None, "prior_denial_count_7d": context.prior_denial_count_7d}
    return {
        "prior_case": {
            "prior_case_id": context.prior_case.prior_case_id,
            "decided_at": context.prior_case.decided_at,
            "decision": context.prior_case.decision,
            "reason": context.prior_case.reason,
            "decided_by": context.prior_case.decided_by,
            "decided_by_role": context.prior_case.decided_by_role,
        },
        "prior_denial_count_7d": context.prior_denial_count_7d,
    }


# ── Shared policy/reconciliation helpers ────────────────────────────────────


def _build_policy_precheck(
    structured_data: dict[str, object],
    *,
    allow_foreign_body_exception: bool = True,
) -> EdaPolicyPrecheckInput:
    """Build EdaPolicyPrecheckInput from LLM1 structured_data.

    When the profile does not allow the foreign-body exception (colonoscopy),
    the foreign-body indication does not unlock EDA's alignment overrides (R4).
    """
    eda = _get_dict(structured_data, "eda")
    preop = _get_dict(structured_data, "preop_screening")
    rulebook = _get_dict(preop, "rulebook_signals")

    excluded = _get_bool(rulebook, "excluded_from_eda_flow")
    indication = str(eda.get("indication_category", "") or "")
    if not allow_foreign_body_exception and indication == "foreign_body":
        indication = ""

    return EdaPolicyPrecheckInput(
        excluded_from_eda_flow=excluded,
        indication_category=indication,
        labs_required=_get_text(rulebook, "labs_required") == "yes",
        labs_pass=_get_text(rulebook, "labs_pass") or "unknown",  # type: ignore[arg-type]
        ecg_required=_get_text(rulebook, "ecg_required") == "yes",
        ecg_present=_get_text(rulebook, "ecg_present") or "unknown",  # type: ignore[arg-type]
        pediatric_flag=_is_pediatric(structured_data),
    )


def _build_llm2_suggestion_input(suggested_action: dict[str, object]) -> Llm2SuggestionInput:
    """Build Llm2SuggestionInput from LLM2 suggested_action dict."""
    suggestion = str(suggested_action.get("suggestion", "deny"))
    pa = _get_dict(suggested_action, "policy_alignment")

    alignment = Llm2PolicyAlignmentInput(
        excluded_request=bool(pa.get("excluded_request", False)),
        labs_ok=str(pa.get("labs_ok", "unknown")),  # type: ignore[arg-type]
        ecg_ok=str(pa.get("ecg_ok", "unknown")),  # type: ignore[arg-type]
        pediatric_flag=bool(pa.get("pediatric_flag", False)),
        notes=_get_text_or_none(pa, "notes"),
    )

    return Llm2SuggestionInput(
        suggestion=suggestion,  # type: ignore[arg-type]
        policy_alignment=alignment,
    )


# ── Prompt helpers ───────────────────────────────────────────────────────────


def _get_prompt_content(name: str) -> str:
    """Resolve prompt content from DB or return a neutral-name fallback.

    Slice 007 (R3): o fallback contém SOMENTE os quatro nomes neutros
    ``exam_llm{1,2}_{system,user}``. Os oito nomes legados saíram do caminho
    executável; seus defaults permanecem nos módulos históricos 1.1.
    """
    template = PromptTemplate.get_active(name)
    if template is not None:
        return template.content
    logger.warning("PromptTemplate %r not found — using fallback", name)
    fallbacks = {
        "exam_llm1_system": LLM1_V4_DEFAULT_SYSTEM_PROMPT,
        "exam_llm1_user": LLM1_V4_DEFAULT_USER_PROMPT,
        "exam_llm2_system": LLM2_V4_DEFAULT_SYSTEM_PROMPT,
        "exam_llm2_user": LLM2_V4_DEFAULT_USER_PROMPT,
    }
    return fallbacks.get(name, "{case_id}")


# ── Data helpers ─────────────────────────────────────────────────────────────


def _get_dict(payload: dict[str, object], key: str) -> dict[str, object]:
    value = payload.get(key)
    if isinstance(value, dict):
        return value
    return {}


def _get_text(payload: dict[str, object], key: str) -> str | None:
    value = payload.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _get_bool(payload: dict[str, object], key: str) -> bool:
    value = payload.get(key)
    return bool(value)


def _get_text_or_none(payload: dict[str, object], key: str) -> str | None:
    value = payload.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


# ── S1/D7: falha auditavel com estado limpo (R3/R4/R5/R6) ─────────────────

# Chave "error" preservada por compatibilidade com leitores/eventos
# existentes; "error_code"/"stage" dao diagnostico tecnico limitado.
_SAFE_MESSAGE_MAX_CHARS = 300


def _chains_database_error(error: BaseException) -> bool:
    """Detecta erro de banco na cadeia (CONTEXT pode conter texto clinico)."""
    from django.db import DatabaseError

    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, DatabaseError):
            return True
        current = current.__cause__ or current.__context__
    return False


def _chains_raw_input_error(error: BaseException) -> bool:
    """Detecta validacao pydantic na cadeia (input_value com texto clinico)."""
    from pydantic import ValidationError

    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ValidationError):
            return True
        current = current.__cause__ or current.__context__
    return False


def _pydantic_validation_summary(error: Exception) -> str:
    """Resumo seguro (somente ``loc:type``, ate 5 itens) de ValidationError na cadeia.

    Nunca inclui ``input``, ``msg``, ``ctx`` ou chaves desconhecidas/arbitrarias
    (``extra_forbidden``) para evitar vazamento de PHI em log.
    """
    import re

    from pydantic import ValidationError

    safe_segment_re = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ValidationError):
            parts: list[str] = []
            for err in current.errors()[:5]:
                err_type = str(err.get("type", "unknown"))
                raw_loc = list(err.get("loc", ()))
                safe_loc: list[str] = []
                for idx, item in enumerate(raw_loc):
                    seg = str(item)
                    if err_type == "extra_forbidden" and idx == len(raw_loc) - 1:
                        safe_loc.append("<extra>")
                    elif safe_segment_re.fullmatch(seg):
                        safe_loc.append(seg)
                    else:
                        safe_loc.append("<key>")
                loc = ".".join(safe_loc)
                parts.append(f"{loc}:{err_type}" if loc else err_type)
            return ", ".join(parts)
        current = current.__cause__ or current.__context__
    return ""


def _safe_failure_message(error: Exception) -> str:
    """Mensagem tecnica limitada; nunca stringifica erro de banco/validacao (R3/R6).

    Erros de dominio do pipeline (regras, guard, mismatch de conjunto com
    codigos canonicos) sao construidos pelo codigo e preservados
    (truncados). Erros de banco usam mensagem generica porque o driver
    inclui o texto recusado/clinico no CONTEXT; erros de validacao pydantic
    porque o input_value integra a mensagem.
    """
    if _chains_database_error(error):
        return "Falha tecnica de persistencia no pipeline; detalhe suprimido por seguranca."
    if _chains_raw_input_error(error):
        return "Falha de validacao de schema na resposta do LLM; detalhe suprimido por seguranca."
    return str(error)[:_SAFE_MESSAGE_MAX_CHARS]


def _identity_review_notice(error: Exception) -> dict[str, object] | None:
    """Aviso de revisão manual para identidade ambígua; ``None`` nos demais erros.

    Só ``require_maskable`` marca ``identity_status``; ``failed`` (exceção do
    parser) e ``PatientIdentityLeakError`` (guarda final) são defeitos do
    sistema, não do documento, e permanecem falha genérica (D3). Booleanos
    vêm da exceção (nunca valores — PI-10/D8).
    """
    if getattr(error, "identity_status", None) != "ambiguous":
        return None
    return build_patient_identity_review_payload(
        name_resolved=bool(getattr(error, "identity_name_resolved", False)),
        cns_resolved=bool(getattr(error, "identity_cns_resolved", False)),
    )


def _record_pipeline_failure(*, case_id: uuid.UUID, error: Exception, skip_if_cleaned: bool = False) -> None:
    """Registra PIPELINE_FAILED com instancia limpa ou propaga (S1/D7).

    Fronteira serializada curta (P1-A): recarrega o Case com row lock dentro
    de UMA transacao e confirma evento + desfecho FSM juntos. Se o registro
    do desfecho falhar, a transacao reverte o evento parcial e a excecao
    secundaria sai para o worker (django-q2 marca job failure).

    - Nunca regrava o objeto que falhou (pode conter artefato rejeitado) e
      nunca usa refresh_from_db no FSM protegido.
    - Usa a transicao FSM da etapa PERSISTIDA (LLM_STRUCT/LLM_SUGGEST).
    - Estado avancado (WAIT_DOCTOR/CLEANED/terminais): registra conflito de
      etapa sem regressao e propaga a excecao (sem sucesso falso).
    - Sem retry LLM novo e sem atribuir status diretamente.
    """
    from django.db import transaction
    from django_fsm import TransitionNotAllowed

    error_code = getattr(error, "error_code", type(error).__name__)
    stage = getattr(error, "stage", "unknown")
    safe_message = _safe_failure_message(error)
    validation_summary = _pydantic_validation_summary(error)
    validation_suffix = f" validation=[{validation_summary}]" if validation_summary else ""
    # Sem exc_info: o traceback da excecao original pode carregar str() com
    # CONTEXT clinico do driver; a mensagem aqui e sempre tecnica/segura.
    logger.error(
        "Pipeline failed for case %s: [%s stage=%s] %s%s",
        case_id,
        error_code,
        stage,
        safe_message,
        validation_suffix,
    )
    with transaction.atomic():
        fresh = Case.objects.select_for_update().get(case_id=case_id)
        persisted_status = fresh.status
        if skip_if_cleaned and persisted_status == CaseStatus.CLEANED:
            return
        payload: dict[str, object] = {
            "error": safe_message,
            "error_code": error_code,
            "stage": stage,
        }
        if validation_summary:
            payload["validation"] = validation_summary
        if persisted_status in (CaseStatus.LLM_STRUCT, CaseStatus.LLM_SUGGEST, CaseStatus.FAILED):
            # Identidade ambígua (PI-09) falha ANTES da reconciliação de
            # procedimento e nunca vira revisão NIR pelo gate de escopo; sem
            # este aviso o NIR só vê "Falha no Processamento" e reenvia o
            # mesmo documento. Publica o motivo acionável no mesmo contrato
            # ``manual_review_required`` que os presenters já renderizam,
            # sem tocar no desfecho FAILED/PIPELINE_FAILED (D1/D2).
            notice = _identity_review_notice(error)
            if notice is not None:
                fresh.suggested_action = notice
        if persisted_status in (CaseStatus.LLM_STRUCT, CaseStatus.LLM_SUGGEST):
            fresh._record_event("PIPELINE_FAILED", payload=payload)
            fresh.save()
            try:
                if persisted_status == CaseStatus.LLM_STRUCT:
                    fresh.llm1_complete(success=False, user=None)
                else:
                    fresh.llm2_complete(success=False, user=None)
                fresh.save()
                return
            except TransitionNotAllowed:
                # Defensivo: sob row lock ninguem avanca entre reload e
                # transicao; se ocorrer, o evento ja auditado confirma e a
                # propagacao acontece fora do bloco (sem sucesso falso).
                pass
        elif persisted_status == CaseStatus.FAILED:
            fresh._record_event("PIPELINE_FAILED", payload=payload)
            fresh.save()
            return
        else:
            # R5: estado avancado/terminal — conflito auditado, sem regressao
            # e sem atribuir status diretamente.
            fresh._record_event(
                "PIPELINE_FAILED",
                payload={**payload, "persisted_status": persisted_status, "stage_conflict": True},
            )
            fresh.save()
    # Fora da transacao: o desfecho auditado confirmou; propagar o erro
    # original (nunca sucesso falso). O raise aqui nao reverte a auditoria.
    raise error


def _is_pediatric(structured_data: dict[str, object]) -> bool:
    patient = _get_dict(structured_data, "patient")
    age = patient.get("age")
    if isinstance(age, bool):
        return False
    if isinstance(age, int):
        return age < 16
    return False
