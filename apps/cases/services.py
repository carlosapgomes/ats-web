"""Case lock service — work queue lease management.

Provides atomic claim, assert, release, and expiry operations
for the Case model, using Django/PostgreSQL transactions.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, cast

from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from apps.cases.admission import (
    OPERATIONAL_NOTICE_ACK_EVENT_TYPES,
    OPERATIONAL_NOTICE_EVENT_TYPES,
    OPERATIONAL_NOTICE_FLOWS,
    is_scheduled_admission_flow,
)
from apps.cases.models import Case, CaseAttachment, CaseCommunicationMessage, CaseEvent, CaseStatus
from apps.intake.services import create_case_attachment


@dataclass(frozen=True)
class CaseLockResult:
    """Result of a lock claim operation."""

    acquired: bool
    token: uuid.UUID | None = None
    reason: str = ""
    locked_by_display: str = ""
    locked_until: datetime | None = None


_CONTEXT_LEASE_SETTINGS: dict[str, str] = {
    "doctor_decision": "CASE_LOCK_LEASE_SECONDS_DOCTOR",
    "worker_llm": "CASE_LOCK_LEASE_SECONDS_LLM",
}


def _get_lease_seconds(override: int | None = None, context: str | None = None) -> int:
    """Return the lease duration in seconds.

    Precedence: explicit override > per-context setting > CASE_LOCK_LEASE_SECONDS.
    """
    if override is not None:
        return override
    if context is not None:
        setting_name = _CONTEXT_LEASE_SETTINGS.get(context)
        if setting_name is not None:
            return cast(int, getattr(settings, setting_name))
    return getattr(settings, "CASE_LOCK_LEASE_SECONDS", 300)


def _record_event(
    case: Case,
    event_type: str,
    user: Any,
    payload: dict[str, object] | None = None,
) -> None:
    """Create a CaseEvent for the given case."""
    from apps.cases.models import CaseEvent

    CaseEvent.objects.create(
        case=case,
        event_type=event_type,
        actor=user,
        actor_type="human",
        payload=payload or {},
    )


def claim_case_lock(
    *,
    case_id: uuid.UUID,
    user: Any,
    expected_status: CaseStatus,
    context: str,
    role: str,
    lease_seconds: int | None = None,
) -> CaseLockResult:
    """Atomically claim a lease on a Case.

    Acquisition rules (in order):
    1. Case must be in the expected status.
    2. No active lock (locked_by is None or locked_until <= now).
    3. If there is an expired lock, it can be taken over.

    When taking over an expired lock, a WORK_LOCK_EXPIRED event is recorded
    with the previous owner's information.

    Args:
        case_id: UUID of the case to lock.
        user: The user claiming the lock.
        expected_status: Required CaseStatus for the lock.
        context: Operational context (e.g. 'doctor_decision').
        role: Active role of the user at claim time.
        lease_seconds: Override the default lease duration.

    Returns:
        CaseLockResult with acquired flag and token if successful.
    """
    seconds = _get_lease_seconds(lease_seconds, context=context)
    now = timezone.now()
    token = uuid.uuid4()
    locked_until = now + timedelta(seconds=seconds)

    with transaction.atomic():
        case = Case.objects.select_for_update().get(pk=case_id)

        # Status check
        if case.status != expected_status:
            return CaseLockResult(
                acquired=False,
                reason=f"Caso não está em {expected_status}",
            )

        # Lock check
        previous_locked_by = None
        if case.locked_by is not None and case.locked_until is not None:
            if case.locked_until > now:
                # Active lock belongs to someone else
                if case.locked_by_id != user.pk:
                    return CaseLockResult(
                        acquired=False,
                        reason="Caso está reservado por outro usuário",
                        locked_by_display=case.locked_by.display_name,
                        locked_until=case.locked_until,
                    )
                # Same user already holds the lock — renew it
                case.locked_at = now
                case.locked_until = locked_until
                case.lock_token = token
                case.lock_context = context
                case.lock_role = role
                case.save(
                    update_fields=[
                        "locked_at",
                        "locked_until",
                        "lock_token",
                        "lock_context",
                        "lock_role",
                    ]
                )

                _record_event(
                    case,
                    "WORK_LOCK_CLAIMED",
                    user,
                    {
                        "context": context,
                        "role": role,
                        "lease_seconds": seconds,
                    },
                )

                return CaseLockResult(
                    acquired=True,
                    token=token,
                    locked_by_display=user.display_name,
                    locked_until=locked_until,
                )
            # Lock is expired — record who had it
            previous_locked_by = {
                "id": str(case.locked_by_id),
                "display": case.locked_by.display_name if case.locked_by else "desconhecido",
                "locked_at": case.locked_at.isoformat() if case.locked_at else "",
                "locked_until": case.locked_until.isoformat(),
            }

        # Acquire lock
        case.locked_by = user
        case.locked_at = now
        case.locked_until = locked_until
        case.lock_token = token
        case.lock_context = context
        case.lock_role = role
        case.save(
            update_fields=[
                "locked_by",
                "locked_at",
                "locked_until",
                "lock_token",
                "lock_context",
                "lock_role",
            ]
        )

        # Record expiration event if we took over an expired lock
        if previous_locked_by:
            _record_event(
                case,
                "WORK_LOCK_EXPIRED",
                user,
                {
                    "context": context,
                    "role": role,
                    "expired_locked_by_id": previous_locked_by["id"],
                    "expired_locked_by_display": previous_locked_by["display"],
                    "expired_locked_at": previous_locked_by["locked_at"],
                    "expired_locked_until": previous_locked_by["locked_until"],
                },
            )

        # Record claim event
        _record_event(
            case,
            "WORK_LOCK_CLAIMED",
            user,
            {
                "context": context,
                "role": role,
                "lease_seconds": seconds,
            },
        )

    return CaseLockResult(
        acquired=True,
        token=token,
        locked_by_display=user.display_name,
        locked_until=locked_until,
    )


# ── Lock lost user message ────────────────────────────────────────────


LOCK_LOST_USER_MESSAGE = (
    "A reserva desta tela expirou ou foi liberada antes do envio. Volte à fila e abra o caso novamente."
)


def assert_case_lock(
    *,
    case: Case,
    user: Any,
    token: uuid.UUID,
    context: str,
) -> None:
    """Validate that the current user holds a valid lock on the case.

    Raises PermissionError with a descriptive message if:
    - The case is not locked.
    - The lock belongs to a different user.
    - The lock token does not match.
    - The lock context does not match.
    - The lock has expired.

    For missing or expired locks, the message is LOCK_LOST_USER_MESSAGE
    (actionable instruction: go back and reopen the case).
    """
    now = timezone.now()

    if case.locked_by is None:
        raise PermissionError(LOCK_LOST_USER_MESSAGE)

    if case.locked_by_id != user.pk:
        raise PermissionError(f"Lock pertence a outro usuário: {case.locked_by.display_name}")

    if case.lock_token is None or case.lock_token != token:
        raise PermissionError("Token de lock inválido.")

    if case.lock_context != context:
        raise PermissionError(f"Contexto de lock inválido: esperado '{context}', obtido '{case.lock_context}'")

    if case.locked_until is None or case.locked_until <= now:
        raise PermissionError(LOCK_LOST_USER_MESSAGE)


def release_case_lock(
    *,
    case_id: uuid.UUID,
    user: Any,
    token: uuid.UUID,
    context: str,
) -> bool:
    """Release a lock on a case.

    Clears all lock fields and records a WORK_LOCK_RELEASED event.
    Only succeeds if the caller holds a valid lock.
    """
    with transaction.atomic():
        case = Case.objects.select_for_update().get(pk=case_id)
        try:
            assert_case_lock(case=case, user=user, token=token, context=context)
        except PermissionError:
            return False

        _record_event(
            case,
            "WORK_LOCK_RELEASED",
            user,
            {
                "context": context,
            },
        )

        case.locked_by = None
        case.locked_at = None
        case.locked_until = None
        case.lock_token = None
        case.lock_context = ""
        case.lock_role = ""
        case.save(
            update_fields=[
                "locked_by",
                "locked_at",
                "locked_until",
                "lock_token",
                "lock_context",
                "lock_role",
            ]
        )

    return True


def renew_case_lock(
    *,
    case_id: uuid.UUID,
    user: Any,
    token: uuid.UUID,
    context: str,
    lease_seconds: int | None = None,
) -> CaseLockResult:
    """Renew an existing lock on a case (heartbeat).

    Only succeeds if:
    - The lock exists and is not expired.
    - The user matches the locked_by user.
    - The token matches the lock_token.
    - The context matches the lock_context.

    This is a heartbeat operation and does NOT create CaseEvent entries
    to avoid polluting the audit timeline.

    Returns:
        CaseLockResult with acquired=True and new locked_until if successful.
    """
    seconds = _get_lease_seconds(lease_seconds, context=context)
    now = timezone.now()
    locked_until = now + timedelta(seconds=seconds)

    with transaction.atomic():
        case = Case.objects.select_for_update().get(pk=case_id)

        # Lock must exist and be active
        if case.locked_by is None or case.locked_until is None:
            return CaseLockResult(
                acquired=False,
                reason="Caso não possui reserva ativa para renovar.",
            )

        if case.locked_until <= now:
            return CaseLockResult(
                acquired=False,
                reason="Reserva expirou. Adquira uma nova reserva.",
            )

        if case.locked_by_id != user.pk:
            return CaseLockResult(
                acquired=False,
                reason="Reserva pertence a outro usuário.",
            )

        if case.lock_token is None or case.lock_token != token:
            return CaseLockResult(
                acquired=False,
                reason="Token de reserva inválido.",
            )

        if case.lock_context != context:
            return CaseLockResult(
                acquired=False,
                reason=f"Contexto de reserva inválido: esperado '{context}', obtido '{case.lock_context}'.",
            )

        # Renew: extend locked_until, update locked_at
        case.locked_at = now
        case.locked_until = locked_until
        case.save(update_fields=["locked_at", "locked_until"])

    return CaseLockResult(
        acquired=True,
        token=token,
        locked_by_display=user.display_name,
        locked_until=locked_until,
    )


def expire_stale_locks_for_statuses(
    *,
    statuses: Iterable[CaseStatus],
) -> int:
    """Clear all expired locks for cases in the given statuses.

    This is a lazy cleanup — called before building queue context
    to ensure expired locks don't block cases.

    Returns:
        Number of locks that were cleared.
    """
    now = timezone.now()
    qs: QuerySet[Case] = Case.objects.filter(
        status__in=list(statuses),
        locked_by__isnull=False,
        locked_until__isnull=False,
        locked_until__lte=now,
    )
    count = qs.count()
    if count == 0:
        return 0

    qs.update(
        locked_by=None,
        locked_at=None,
        locked_until=None,
        lock_token=None,
        lock_context="",
        lock_role="",
    )
    return count


def claim_worker_case_lock(
    *,
    case_id: uuid.UUID,
    allowed_statuses: Iterable[CaseStatus],
    context: str = "worker_llm",
    lease_seconds: int | None = None,
) -> CaseLockResult:
    """Atomically claim a system lease on a Case for background LLM execution."""
    seconds = _get_lease_seconds(lease_seconds, context=context)
    now = timezone.now()
    token = uuid.uuid4()
    locked_until = now + timedelta(seconds=seconds)
    allowed = {str(status) for status in allowed_statuses}

    with transaction.atomic():
        case = Case.objects.select_for_update().get(pk=case_id)

        if str(case.status) not in allowed:
            return CaseLockResult(
                acquired=False,
                reason=f"Caso não está em status permitido ({case.status}).",
            )

        if case.locked_until is not None and case.locked_until > now:
            return CaseLockResult(
                acquired=False,
                reason="Caso já possui reserva ativa.",
                locked_by_display=case.locked_by.display_name if case.locked_by else "",
                locked_until=case.locked_until,
            )

        case.locked_by = None
        case.locked_at = now
        case.locked_until = locked_until
        case.lock_token = token
        case.lock_context = context
        case.lock_role = "system"
        case.save(
            update_fields=[
                "locked_by",
                "locked_at",
                "locked_until",
                "lock_token",
                "lock_context",
                "lock_role",
            ]
        )

    return CaseLockResult(
        acquired=True,
        token=token,
        locked_until=locked_until,
    )


def renew_worker_case_lock(
    *,
    case_id: uuid.UUID,
    token: uuid.UUID,
    context: str = "worker_llm",
    lease_seconds: int | None = None,
) -> bool:
    """Extend an active worker system lease when the token and context match."""
    seconds = _get_lease_seconds(lease_seconds, context=context)
    now = timezone.now()
    locked_until = now + timedelta(seconds=seconds)

    with transaction.atomic():
        case = Case.objects.select_for_update().get(pk=case_id)

        if (
            case.locked_by is not None
            or case.locked_until is None
            or case.locked_until <= now
            or case.lock_token is None
            or case.lock_token != token
            or case.lock_context != context
            or case.lock_role != "system"
        ):
            return False

        case.locked_at = now
        case.locked_until = locked_until
        case.save(update_fields=["locked_at", "locked_until"])

    return True


def release_worker_case_lock(
    *,
    case_id: uuid.UUID,
    token: uuid.UUID,
) -> bool:
    """Release a worker system lease when the matching token is held."""
    with transaction.atomic():
        case = Case.objects.select_for_update().get(pk=case_id)

        if (
            case.locked_by is not None
            or case.lock_role != "system"
            or case.lock_token is None
            or case.lock_token != token
        ):
            return False

        case.locked_by = None
        case.locked_at = None
        case.locked_until = None
        case.lock_token = None
        case.lock_context = ""
        case.lock_role = ""
        case.save(
            update_fields=[
                "locked_by",
                "locked_at",
                "locked_until",
                "lock_token",
                "lock_context",
                "lock_role",
            ]
        )

    return True


# ── Post-schedule intercurrence constants ──────────────────────────────


POST_SCHEDULE_ISSUE_STATUS_NONE = ""
POST_SCHEDULE_ISSUE_STATUS_OPENED = "opened"
POST_SCHEDULE_ISSUE_STATUS_RESPONDED = "responded"

# ── Post-acceptance intercurrence constants (Slice 002) ──────────────────

POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED = "scheduled"
POST_ACCEPTANCE_ISSUE_CONTEXT_OPERATIONAL = "operational_notice"
POST_ACCEPTANCE_ISSUE_CONTEXTS: tuple[str, str] = (
    POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED,
    POST_ACCEPTANCE_ISSUE_CONTEXT_OPERATIONAL,
)


# Official NIR reasons
POST_SCHEDULE_ISSUE_REASONS: tuple[str, ...] = (
    "death",
    "clinical_condition",
    "transport_unavailable",
    "external_regulation",
    "reschedule_request",
    "patient_absconded",
    "accepted_elsewhere",
    "origin_cancelled",
    "other",
)

# Reasons where message is optional
POST_SCHEDULE_ISSUE_REASONS_MESSAGE_OPTIONAL: tuple[str, ...] = (
    "death",
    "external_regulation",
)

# Scheduler actions
POST_SCHEDULE_ISSUE_SCHEDULER_ACTIONS: tuple[str, ...] = (
    "cancel",
    "reschedule",
    "maintain",
    "deny",
)


# Labels em português para exibição na UI
POST_SCHEDULE_ISSUE_REASON_LABELS: dict[str, str] = {
    "death": "Paciente faleceu",
    "clinical_condition": "Paciente sem condição clínica de transporte",
    "transport_unavailable": "Transporte indisponível pela unidade de origem",
    "external_regulation": "Exame realizado pela regulação estadual em outro serviço",
    "reschedule_request": "Solicitação de reagendamento pela unidade de origem",
    "patient_absconded": "Paciente evadiu-se da unidade de origem",
    "accepted_elsewhere": "Paciente aceito/transferido para unidade mais próxima",
    "origin_cancelled": "Demanda cancelada pela unidade de origem",
    "other": "Outro",
}


def get_post_schedule_issue_reason_label(reason: str) -> str:
    """Retorna label em português para um motivo de intercorrência.

    Se o motivo não for reconhecido, retorna o próprio código como fallback.
    """
    return POST_SCHEDULE_ISSUE_REASON_LABELS.get(reason, reason)


# ── Post-schedule intercurrence services ────────────────────────────────


def is_post_schedule_issue_eligible(case: Case) -> bool:
    """Legacy wrapper — delegates to is_post_acceptance_issue_eligible with context='scheduled'."""
    return is_post_acceptance_issue_eligible(case, context=POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED)


def get_post_schedule_issue_ineligibility_reason(case: Case) -> str:
    """Legacy wrapper — delegates to get_post_acceptance_issue_ineligibility_reason."""
    return get_post_acceptance_issue_ineligibility_reason(case, context=POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED)


def open_post_schedule_issue(
    *,
    case: Case,
    user: Any,
    reason: str,
    message: str = "",
) -> Case:
    """Legacy wrapper — delegates to open_post_acceptance_issue with context='scheduled'.

    All new cycles persist context, UUID and POST_ACCEPTANCE_ISSUE_* events.
    POST_SCHEDULE_ISSUE_* events are only for reading historical data.
    """
    return open_post_acceptance_issue(
        case=case,
        user=user,
        reason=reason,
        message=message,
        context=POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED,
    )


def respond_post_schedule_issue(
    *,
    case: Case,
    user: Any,
    action: str,
    response_message: str = "",
    appointment_at: str | None = None,
    appointment_location: str = "",
    appointment_instructions: str = "",
) -> Case:
    """Legacy wrapper — delegates to respond_scheduled_post_acceptance_issue.

    All new responses record POST_ACCEPTANCE_ISSUE_RESPONDED with
    before/after snapshots. POST_SCHEDULE_ISSUE_RESPONDED is only for
    reading historical data.
    """
    return respond_scheduled_post_acceptance_issue(
        case=case,
        user=user,
        action=action,
        response_message=response_message,
        appointment_at=appointment_at,
        appointment_location=appointment_location,
        appointment_instructions=appointment_instructions,
    )


def acknowledge_post_schedule_issue(
    *,
    case: Case,
    user: Any,
) -> Case:
    """Legacy wrapper — delegates to acknowledge_scheduled_post_acceptance_issue.

    All new acknowledgements record POST_ACCEPTANCE_ISSUE_ACKNOWLEDGED
    with cycle/context. POST_SCHEDULE_ISSUE_ACKNOWLEDGED is only for
    reading historical data.
    """
    return acknowledge_scheduled_post_acceptance_issue(case=case, user=user)


# ── Post-acceptance issue services (Slice 002) ────────────────────────────


def is_post_acceptance_issue_eligible(case: Case, *, context: str = "") -> bool:
    """Check if a case is eligible for opening a post-acceptance issue.

    Args:
        case: The case to check.
        context: Required context ("scheduled" or "operational_notice").
                 If empty, uses legacy fallback (scheduled only, same as before).
    """
    # Check active issue FIRST
    if case.post_schedule_issue_status:
        return False

    base_eligible = case.status == CaseStatus.CLEANED and case.doctor_decision == "accept"
    if not base_eligible:
        return False

    # Context-specific checks
    if context == POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED or not context:
        return is_scheduled_admission_flow(case.doctor_admission_flow) and case.appointment_status == "confirmed"

    if context == POST_ACCEPTANCE_ISSUE_CONTEXT_OPERATIONAL:
        return case.doctor_admission_flow in OPERATIONAL_NOTICE_FLOWS

    return False


def get_post_acceptance_issue_ineligibility_reason(case: Case, *, context: str = "") -> str:
    """Return a human-readable reason why the case is not eligible."""
    if case.post_schedule_issue_status:
        return "Já existe uma intercorrência ativa neste caso."
    if case.status != CaseStatus.CLEANED:
        return "Caso não está encerrado (CLEANED)."
    if case.doctor_decision != "accept":
        return "Caso não foi aceito pelo médico."

    effective_context = context or POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED
    if effective_context == POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED:
        if not is_scheduled_admission_flow(case.doctor_admission_flow):
            return "Fluxo de admissão não é agendado."
        if case.appointment_status != "confirmed":
            return "Agendamento não está confirmado."

    if effective_context == POST_ACCEPTANCE_ISSUE_CONTEXT_OPERATIONAL:
        if case.doctor_admission_flow not in OPERATIONAL_NOTICE_FLOWS:
            return "Fluxo de admissão não é elegível para intercorrência operacional."
        return "Caso elegível para intercorrência operacional."

    return "Motivo desconhecido."


def open_post_acceptance_issue(
    *,
    case: Case,
    user: Any,
    reason: str,
    message: str = "",
    context: str = POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED,
) -> Case:
    """Open a post-acceptance intercurrence for an eligible case.

    Args:
        case: The case (must be CLEANED and eligible for the given context).
        user: The user opening the issue.
        reason: One of POST_SCHEDULE_ISSUE_REASONS.
        message: Optional/required message depending on reason.
        context: "scheduled" or "operational_notice".

    Returns:
        The case with updated fields, saved.

    Raises:
        ValueError: If the case is not eligible, reason is invalid,
                    or message is required but empty.
    """
    if reason not in POST_SCHEDULE_ISSUE_REASONS:
        raise ValueError(f"Motivo inválido: '{reason}'. Motivos válidos: {', '.join(POST_SCHEDULE_ISSUE_REASONS)}")

    if reason not in POST_SCHEDULE_ISSUE_REASONS_MESSAGE_OPTIONAL and not message.strip():
        raise ValueError(f"Mensagem é obrigatória para o motivo '{reason}'.")

    if context not in POST_ACCEPTANCE_ISSUE_CONTEXTS:
        raise ValueError(
            f"Contexto inválido: '{context}'. Contextos válidos: {', '.join(POST_ACCEPTANCE_ISSUE_CONTEXTS)}"
        )

    with transaction.atomic():
        case = Case.objects.select_for_update().get(pk=case.pk)

        if not is_post_acceptance_issue_eligible(case, context=context):
            reason_text = get_post_acceptance_issue_ineligibility_reason(case, context=context)
            raise ValueError(f"Caso não elegível para intercorrência: {reason_text}")

        # Generate cycle id and snapshot
        cycle_id = uuid.uuid4()

        # Take a snapshot of current appointment state
        appointment_snapshot: dict[str, object] = {
            "status": case.appointment_status,
            "appointment_at": case.appointment_at.isoformat() if case.appointment_at else None,
            "appointment_location": case.appointment_location or "",
            "appointment_instructions": case.appointment_instructions or "",
        }

        now = timezone.now()

        # Fill legacy storage fields
        case.post_schedule_issue_status = POST_SCHEDULE_ISSUE_STATUS_OPENED
        case.post_schedule_issue_reason = reason
        case.post_schedule_issue_message = message
        case.post_schedule_issue_opened_by = user
        case.post_schedule_issue_opened_at = now
        case.post_schedule_issue_response_action = ""
        case.post_schedule_issue_response_message = ""
        case.post_schedule_issue_responded_by = None
        case.post_schedule_issue_responded_at = None

        # Fill new generic fields
        case.post_acceptance_issue_context = context
        case.post_acceptance_issue_cycle_id = cycle_id

        if context == POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED:
            # FSM transition CLEANED → WAIT_APPT (scheduled only)
            case.open_post_schedule_issue(user=user)
        # operational_notice: stay CLEANED, no FSM transition

        case.save()

        # Record the new generic audit event with appointment snapshot
        _record_event(
            case,
            "POST_ACCEPTANCE_ISSUE_OPENED",
            user,
            {
                "reason": reason,
                "message": message,
                "context": context,
                "cycle_id": str(cycle_id),
                "admission_flow": case.doctor_admission_flow,
                "appointment_snapshot": appointment_snapshot,
            },
        )

    return Case.objects.get(pk=case.pk)


def respond_scheduled_post_acceptance_issue(
    *,
    case: Case,
    user: Any,
    action: str,
    response_message: str = "",
    appointment_at: str | None = None,
    appointment_location: str = "",
    appointment_instructions: str = "",
) -> Case:
    """Respond to an opened scheduled post-acceptance intercurrence.

    Args:
        case: The case with an opened issue.
        user: The scheduler user responding.
        action: One of POST_SCHEDULE_ISSUE_SCHEDULER_ACTIONS.
        response_message: Optional message from the scheduler.
        appointment_at: New appointment datetime (required for reschedule).
        appointment_location: New location (for reschedule).
        appointment_instructions: New instructions (for reschedule).

    Returns:
        The case with updated fields, saved.

    Raises:
        ValueError: If the case has no opened issue, action is invalid,
                    or reschedule is missing required fields.
    """
    if action not in POST_SCHEDULE_ISSUE_SCHEDULER_ACTIONS:
        raise ValueError(
            f"Ação inválida: '{action}'. Ações válidas: {', '.join(POST_SCHEDULE_ISSUE_SCHEDULER_ACTIONS)}"
        )

    with transaction.atomic():
        case = Case.objects.select_for_update().get(pk=case.pk)

        if case.post_schedule_issue_status != POST_SCHEDULE_ISSUE_STATUS_OPENED:
            raise ValueError("Caso não possui intercorrência aberta para responder.")

        # Domain defense: validate context and cycle_id (Slice 002 C4)
        if case.post_acceptance_issue_context != POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED:
            raise ValueError(f"Contexto incorreto para resposta scheduled: '{case.post_acceptance_issue_context}'")
        if case.post_acceptance_issue_cycle_id is None:
            raise ValueError("Ciclo da intercorrência não identificado (cycle_id ausente).")

        now = timezone.now()

        # Snapshot BEFORE
        appointment_before: dict[str, object] = {
            "status": case.appointment_status,
            "appointment_at": case.appointment_at.isoformat() if case.appointment_at else None,
            "appointment_location": case.appointment_location or "",
            "appointment_instructions": case.appointment_instructions or "",
        }

        # Apply action
        if action == "cancel":
            case.appointment_status = "cancelled"
        elif action == "reschedule":
            case.appointment_status = "confirmed"
            if appointment_at:
                from datetime import datetime as dt_mod
                from zoneinfo import ZoneInfo

                try:
                    parsed = dt_mod.fromisoformat(appointment_at)
                except ValueError:
                    parsed = dt_mod.fromisoformat(appointment_at.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=ZoneInfo("UTC"))
                case.appointment_at = parsed
            case.appointment_location = appointment_location
            case.appointment_instructions = appointment_instructions
        elif action == "maintain":
            case.appointment_status = "confirmed"
        elif action == "deny":
            case.appointment_status = "confirmed"

        # Snapshot AFTER
        appointment_after: dict[str, object] = {
            "status": case.appointment_status,
            "appointment_at": case.appointment_at.isoformat() if case.appointment_at else None,
            "appointment_location": case.appointment_location or "",
            "appointment_instructions": case.appointment_instructions or "",
        }

        cycle_id = case.post_acceptance_issue_cycle_id
        admission_flow = case.doctor_admission_flow

        case.post_schedule_issue_status = POST_SCHEDULE_ISSUE_STATUS_RESPONDED
        case.post_schedule_issue_response_action = action
        case.post_schedule_issue_response_message = response_message
        case.post_schedule_issue_responded_by = user
        case.post_schedule_issue_responded_at = now

        # FSM transition through final_reply_posted to WAIT_R1_CLEANUP_THUMBS
        case.final_reply_posted(user=user)
        case.save()

        # Record new generic audit event with before/after snapshots
        _record_event(
            case,
            "POST_ACCEPTANCE_ISSUE_RESPONDED",
            user,
            {
                "action": action,
                "response_message": response_message,
                "context": POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED,
                "cycle_id": str(cycle_id) if cycle_id else None,
                "admission_flow": admission_flow,
                "appointment_before": appointment_before,
                "appointment_after": appointment_after,
            },
        )

    return Case.objects.get(pk=case.pk)


def acknowledge_scheduled_post_acceptance_issue(
    *,
    case: Case,
    user: Any,
) -> Case:
    """Acknowledge a responded scheduled post-acceptance intercurrence.

    Uses direct FSM transition WAIT_R1_CLEANUP_THUMBS → CLEANED.
    Records POST_ACCEPTANCE_ISSUE_ACKNOWLEDGED with cycle/context
    in payload BEFORE clearing the active fields.

    Args:
        case: The case with a responded issue.
        user: The NIR user acknowledging.

    Returns:
        The case with cleared issue fields, back to CLEANED.

    Raises:
        ValueError: If the case has no responded issue.
    """
    with transaction.atomic():
        case = Case.objects.select_for_update().get(pk=case.pk)

        if case.post_schedule_issue_status != POST_SCHEDULE_ISSUE_STATUS_RESPONDED:
            raise ValueError("Caso não possui intercorrência respondida para confirmar ciência.")

        # Domain defense: validate context and cycle_id (Slice 002 C4)
        if case.post_acceptance_issue_context != POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED:
            raise ValueError(f"Contexto incorreto para ACK scheduled: '{case.post_acceptance_issue_context}'")
        if case.post_acceptance_issue_cycle_id is None:
            raise ValueError("Ciclo da intercorrência não identificado (cycle_id ausente).")

        # Capture cycle/context BEFORE clearing
        cycle_id = case.post_acceptance_issue_cycle_id
        context = case.post_acceptance_issue_context or POST_ACCEPTANCE_ISSUE_CONTEXT_SCHEDULED
        admission_flow = case.doctor_admission_flow

        # Clear legacy issue fields
        case.post_schedule_issue_status = POST_SCHEDULE_ISSUE_STATUS_NONE
        case.post_schedule_issue_reason = ""
        case.post_schedule_issue_message = ""
        case.post_schedule_issue_opened_by = None
        case.post_schedule_issue_opened_at = None
        case.post_schedule_issue_response_action = ""
        case.post_schedule_issue_response_message = ""
        case.post_schedule_issue_responded_by = None
        case.post_schedule_issue_responded_at = None

        # Clear new generic fields
        case.post_acceptance_issue_context = ""
        case.post_acceptance_issue_cycle_id = None

        # FSM transition WAIT_R1_CLEANUP_THUMBS → CLEANED
        # Use the legacy method to avoid duplicate events
        case.post_schedule_issue_acknowledged(user=user)
        case.save()

        # Record new generic audit event WITH cycle/context BEFORE clearing
        _record_event(
            case,
            "POST_ACCEPTANCE_ISSUE_ACKNOWLEDGED",
            user,
            {
                "context": context,
                "cycle_id": str(cycle_id) if cycle_id else None,
                "admission_flow": admission_flow,
            },
        )

    return Case.objects.get(pk=case.pk)


# ── Operational post-acceptance issue (Slice 003) ───────────────────────


def acknowledge_operational_post_acceptance_issue(
    *,
    case: Case,
    user: Any,
) -> Case:
    """Acknowledge an opened operational post-acceptance intercurrence.

    Stays CLEANED throughout. No FSM transition. No appointment changes.
    Records POST_ACCEPTANCE_ISSUE_ACKNOWLEDGED with cycle/context/flux
    BEFORE clearing active fields.

    Args:
        case: The case with an opened operational issue.
        user: The scheduler user acknowledging.

    Returns:
        The case with cleared issue fields, still CLEANED.

    Raises:
        ValueError: If no opened operational issue exists or context mismatch.
    """
    with transaction.atomic():
        case = Case.objects.select_for_update().get(pk=case.pk)

        if case.post_schedule_issue_status != POST_SCHEDULE_ISSUE_STATUS_OPENED:
            raise ValueError("Caso não possui intercorrência aberta para confirmar ciência.")

        if case.post_acceptance_issue_context != POST_ACCEPTANCE_ISSUE_CONTEXT_OPERATIONAL:
            raise ValueError(f"Contexto incorreto para ACK operacional: '{case.post_acceptance_issue_context}'")
        if case.post_acceptance_issue_cycle_id is None:
            raise ValueError("Ciclo da intercorrência não identificado (cycle_id ausente).")

        # Capture BEFORE clearing
        cycle_id = case.post_acceptance_issue_cycle_id
        context = case.post_acceptance_issue_context
        admission_flow = case.doctor_admission_flow

        # Clear legacy issue fields
        case.post_schedule_issue_status = POST_SCHEDULE_ISSUE_STATUS_NONE
        case.post_schedule_issue_reason = ""
        case.post_schedule_issue_message = ""
        case.post_schedule_issue_opened_by = None
        case.post_schedule_issue_opened_at = None
        case.post_schedule_issue_response_action = ""
        case.post_schedule_issue_response_message = ""
        case.post_schedule_issue_responded_by = None
        case.post_schedule_issue_responded_at = None

        # Clear new generic fields
        case.post_acceptance_issue_context = ""
        case.post_acceptance_issue_cycle_id = None

        # Stay CLEANED — no FSM transition
        case.save()

        # Record ACK event WITH cycle/context BEFORE clearing
        _record_event(
            case,
            "POST_ACCEPTANCE_ISSUE_ACKNOWLEDGED",
            user,
            {
                "context": context,
                "cycle_id": str(cycle_id) if cycle_id else None,
                "admission_flow": admission_flow,
            },
        )

    return Case.objects.get(pk=case.pk)


def unacknowledged_operational_issue_qs() -> QuerySet[Case]:
    """Casos com intercorrencia operacional aberta aguardando ciencia do CHD.

    Fonte unica do criterio "fila de ciencia operacional pós-aceitação",
    compartilhada entre renderizacao da fila do scheduler e contador do badge.

    - post_schedule_issue_status == 'opened'
    - post_acceptance_issue_context == 'operational_notice'
    """
    return Case.objects.filter(
        post_schedule_issue_status=POST_SCHEDULE_ISSUE_STATUS_OPENED,
        post_acceptance_issue_context=POST_ACCEPTANCE_ISSUE_CONTEXT_OPERATIONAL,
    )


# ── Case communication services ──────────────────────────────────────────────


ALLOWED_COMMUNICATION_ROLES = {"nir", "doctor", "scheduler", "manager", "admin"}
CASE_COMMUNICATION_MAX_LENGTH = 2000


class CaseCommunicationError(ValueError):
    pass


def post_case_communication_message(
    *,
    case: Case,
    author: Any,
    author_role: str,
    body: str,
    allow_cleaned: bool = False,
) -> CaseCommunicationMessage:
    """Cria uma mensagem de comunicação operacional em um Case.

    Regras de validação:
    1. author_role deve estar em ALLOWED_COMMUNICATION_ROLES.
    2. body não pode ser vazio/apenas espaços.
    3. body é normalizado com strip().
    4. body não pode exceder CASE_COMMUNICATION_MAX_LENGTH.
    5. Caso CLEANED rejeita post, a menos que allow_cleaned=True (opt-in explícito).

    Em caso de sucesso:
    - Cria CaseCommunicationMessage.
    - Cria CaseEvent CASE_COMMUNICATION_MESSAGE_POSTED.
    """
    from apps.accounts.services import create_case_communication_notifications
    from apps.cases.models import CaseEvent

    # Validação 1: papel permitido
    if author_role not in ALLOWED_COMMUNICATION_ROLES:
        raise CaseCommunicationError(f"Papel '{author_role}' não permitido para comunicação operacional.")

    # Validação 2: body não vazio
    stripped_body = body.strip()
    if not stripped_body:
        raise CaseCommunicationError("A mensagem não pode estar vazia ou conter apenas espaços.")

    # Validação 4: tamanho máximo
    if len(stripped_body) > CASE_COMMUNICATION_MAX_LENGTH:
        raise CaseCommunicationError(f"A mensagem excede o limite de {CASE_COMMUNICATION_MAX_LENGTH} caracteres.")

    # Validação 5: caso CLEANED bloqueia post a menos que allow_cleaned=True
    if case.status == CaseStatus.CLEANED and not allow_cleaned:
        raise CaseCommunicationError("Não é possível enviar mensagens em um caso encerrado (CLEANED).")

    # Criar a mensagem
    msg = CaseCommunicationMessage.objects.create(
        case=case,
        author=author,
        author_role=author_role,
        body=stripped_body,
    )

    # Criar notificações para menções (se houver)
    notification_result = create_case_communication_notifications(message=msg)

    # Criar evento auditável com dados de notificações
    CaseEvent.objects.create(
        case=case,
        event_type="CASE_COMMUNICATION_MESSAGE_POSTED",
        actor=author,
        actor_type="human",
        payload={
            "message_id": str(msg.message_id),
            "author_role": author_role,
            "body_preview": stripped_body[:120],
            "mentioned_roles": list(notification_result.mentioned_roles),
            "mentioned_usernames": list(notification_result.mentioned_usernames),
            "notification_count": notification_result.notification_count,
        },
    )

    return msg


def compute_lock_display(case: Case, user: Any = None) -> dict[str, Any]:
    """Compute lock display info for a case card.

    Returns a dict with is_locked, is_locked_by_current_user,
    locked_by_display, locked_until, and lock_context.

    If the lock has expired, all fields indicate "not locked".
    """
    now = timezone.now()
    is_locked = case.locked_by is not None and case.locked_until is not None and case.locked_until > now
    return {
        "is_locked": is_locked,
        "is_locked_by_current_user": bool(is_locked and user is not None and case.locked_by_id == user.pk),
        "locked_by_display": case.locked_by.display_name if is_locked and case.locked_by else "",
        "locked_until": case.locked_until.isoformat() if is_locked and case.locked_until else "",
        "lock_context": case.lock_context if is_locked else "",
    }


# ── Administrative Closure ───────────────────────────────────────────────


ADMINISTRATIVE_CLOSURE_REASONS: dict[str, str] = {
    "processing_error": "Erro de processamento",
    "llm_failure": "Falha do LLM",
    "system_bug": "Bug do sistema",
    "stuck_lock": "Reserva/lock travado",
    "duplicate_reprocess": "Duplicado/reapresentação manual",
    "not_evaluated_by_doctor": "Não avaliado pelo médico — rotina 06:00",
    "other": "Outro",
}

ADMINISTRATIVE_CLOSURE_REASON_CHOICES: list[tuple[str, str]] = [
    (k, v) for k, v in ADMINISTRATIVE_CLOSURE_REASONS.items()
]


def administratively_close_case(
    *,
    case: Case,
    user: Any = None,
    reason_code: str,
    reason_text: str,
    active_role: str,
) -> Case:
    """Encerra um caso administrativamente.

    Transição excepcional para CLEANED, disponível apenas para manager/admin
    (caminho manual) ou para a rotina sistema (rotina 06h de casos não
    avaliados). Registra evento CASE_ADMINISTRATIVELY_CLOSED com payload
    auditável. Limpa lock operacional e intercorrência pós-agendamento, se houver.

    Args:
        case: O caso a ser encerrado (não pode ser CLEANED).
        user: Usuário que está encerrando, ou None para a rotina sistema
            (gera evento com actor None e actor_type "system").
        reason_code: Código do motivo (chave em ADMINISTRATIVE_CLOSURE_REASONS).
        reason_text: Texto descritivo do motivo (obrigatório, não vazio).
        active_role: Papel ativo no momento ("system" quando user é None).

    Returns:
        O caso recarregado, agora em CLEANED.

    Raises:
        ValueError: Se validações falharem.
    """
    if user is None and active_role != "system":
        raise ValueError("Encerramento sem usuário exige active_role='system'.")
    if not reason_text.strip():
        raise ValueError("Motivo obrigatório: forneça uma descrição do encerramento.")

    if not reason_code:
        raise ValueError("Código de motivo obrigatório.")

    if reason_code not in ADMINISTRATIVE_CLOSURE_REASONS:
        raise ValueError(
            f"Código de motivo inválido: '{reason_code}'. "
            f"Códigos válidos: {', '.join(ADMINISTRATIVE_CLOSURE_REASONS.keys())}"
        )

    with transaction.atomic():
        case = Case.objects.select_for_update().get(pk=case.pk)

        if case.status == CaseStatus.CLEANED:
            raise ValueError("Caso já está encerrado (CLEANED).")

        previous_status = str(case.status)

        # Snapshot de lock
        had_lock = case.locked_by is not None
        previous_lock: dict[str, object] = {}
        if had_lock:
            previous_lock = {
                "locked_by_id": str(case.locked_by_id) if case.locked_by_id else None,
                "locked_by_display": case.locked_by.display_name if case.locked_by else "",
                "locked_at": case.locked_at.isoformat() if case.locked_at else None,
                "locked_until": case.locked_until.isoformat() if case.locked_until else None,
                "lock_token": str(case.lock_token) if case.lock_token else None,
                "lock_context": case.lock_context,
                "lock_role": case.lock_role,
            }

        # Snapshot de intercorrência pós-agendamento
        post_schedule_issue_snapshot = {
            "status": case.post_schedule_issue_status,
            "reason": case.post_schedule_issue_reason,
            "message": case.post_schedule_issue_message,
        }

        # Monta payload do evento
        payload: dict[str, object] = {
            "previous_status": previous_status,
            "reason_code": reason_code,
            "reason_text": reason_text.strip(),
            "active_role": active_role,
            "had_lock": had_lock,
            "previous_lock": previous_lock,
            "post_schedule_issue_status": case.post_schedule_issue_status,
            "post_acceptance_issue_context": case.post_acceptance_issue_context,
            "post_acceptance_issue_cycle_id": str(case.post_acceptance_issue_cycle_id)
            if case.post_acceptance_issue_cycle_id
            else None,
        }

        # Limpa lock
        case.locked_by = None
        case.locked_at = None
        case.locked_until = None
        case.lock_token = None
        case.lock_context = ""
        case.lock_role = ""

        # Limpa intercorrência pós-agendamento
        if case.post_schedule_issue_status:
            payload["post_schedule_issue_snapshot"] = post_schedule_issue_snapshot
            case.post_schedule_issue_status = ""
            case.post_schedule_issue_reason = ""
            case.post_schedule_issue_message = ""
            case.post_schedule_issue_opened_by = None
            case.post_schedule_issue_opened_at = None
            case.post_schedule_issue_response_action = ""
            case.post_schedule_issue_response_message = ""
            case.post_schedule_issue_responded_by = None
            case.post_schedule_issue_responded_at = None
            # Clean new generic fields too
            case.post_acceptance_issue_context = ""
            case.post_acceptance_issue_cycle_id = None

        # FSM transition CLEANED
        case.administratively_close(user=user, payload=payload)
        case.save()

    return Case.objects.get(pk=case.pk)


# ── Rotina 06h: casos não avaliados pelo médico (Slice 002) ───────────────


UNEVALUATED_ROUTINE_REASON_CODE = "not_evaluated_by_doctor"
UNEVALUATED_ROUTINE_REASON_TEXT = "Encerrado pela rotina diária 06:00 — sem decisão médica registrada."
UNEVALUATED_ROUTINE_ACTIVE_ROLE = "system"


@dataclass
class UnevaluatedCloseResult:
    """Resultado agregado da rotina de encerramento (dry-run ou execução)."""

    closed: int = 0
    skipped_locked: int = 0
    skipped_changed: int = 0
    closed_ids: list[str] = field(default_factory=list)
    skipped_locked_entries: list[str] = field(default_factory=list)


def _has_valid_lock(case: Case, now: Any) -> bool:
    """True quando há reserva operacional válida (de outro fluxo) no caso."""
    return case.locked_by is not None and case.locked_until is not None and case.locked_until > now


def _lock_entry(case: Case) -> str:
    """Identificação auditável (equipe, nunca clínica) de um lock válido."""
    display = case.locked_by.display_name if case.locked_by else "desconhecido"
    return f"{display} ({case.pk})"


def close_unevaluated_wait_doctor_cases(*, dry_run: bool = False) -> UnevaluatedCloseResult:
    """Encerra casos parados em WAIT_DOCTOR sem lock válido (rotina 06h).

        Escopo estrito: só `status=WAIT_DOCTOR`. Por caso, UMA única transação
    externa envolve `select_for_update()` → recheck de status → check de lock →
    chamada ao serviço (o `atomic` interno vira savepoint), eliminando o TOCTOU
    entre o recheck e o fechamento. Lock válido é pulado (nunca limpo) e
    reportado; lock expirado segue o comportamento padrão (limpeza + fechamento).
    `ValueError` do serviço (ex.: corrida para CLEANED) vira `skipped_changed`.

        Em `dry_run`, nenhuma linha é travada e nada é escrito: os mesmos
    contadores classificam o que seria feito.

        Args:
            dry_run: Quando True, só classifica e reporta, sem escrever.

        Returns:
            Agregado `{closed, skipped_locked, skipped_changed}` com ids.
    """
    result = UnevaluatedCloseResult()
    candidate_ids: list[Any] = list(Case.objects.filter(status=CaseStatus.WAIT_DOCTOR).values_list("pk", flat=True))
    for pk in candidate_ids:
        if dry_run:
            case = Case.objects.get(pk=pk)
            if case.status != CaseStatus.WAIT_DOCTOR:
                result.skipped_changed += 1
                continue
            if _has_valid_lock(case, timezone.now()):
                result.skipped_locked += 1
                result.skipped_locked_entries.append(_lock_entry(case))
                continue
            result.closed += 1
            result.closed_ids.append(str(pk))
            continue
        with transaction.atomic():
            case = Case.objects.select_for_update().get(pk=pk)
            if case.status != CaseStatus.WAIT_DOCTOR:
                result.skipped_changed += 1
                continue
            if _has_valid_lock(case, timezone.now()):
                result.skipped_locked += 1
                result.skipped_locked_entries.append(_lock_entry(case))
                continue
            try:
                administratively_close_case(
                    case=case,
                    user=None,
                    reason_code=UNEVALUATED_ROUTINE_REASON_CODE,
                    reason_text=UNEVALUATED_ROUTINE_REASON_TEXT,
                    active_role=UNEVALUATED_ROUTINE_ACTIVE_ROLE,
                )
            except ValueError:
                result.skipped_changed += 1
                continue
            result.closed += 1
            result.closed_ids.append(str(pk))
    return result


# ── Agendamento diário 06:00 America/Bahia (Slice 003) ────────────────────


AUTO_CLOSE_SCHEDULE_NAME = "auto-close-unevaluated-06h"
AUTO_CLOSE_SCHEDULE_FUNC = "apps.cases.services.close_unevaluated_wait_doctor_cases"
AUTO_CLOSE_SCHEDULE_CLUSTER = "llm"
AUTO_CLOSE_ROUTINE_HOUR = 6
AUTO_CLOSE_ROUTINE_MINUTE = 0


def next_daily_0600(now: datetime) -> datetime:
    """Próximo 06:00 local (America/Bahia) estritamente após `now`.

        Projeção pura (sem I/O): troca o relógio para 06:00 no fuso corrente e
    avança um dia se já passou. Bahia é UTC-3 fixo (sem DST), então `replace`
    é seguro.
    """
    local = timezone.localtime(now)
    candidate = local.replace(
        hour=AUTO_CLOSE_ROUTINE_HOUR,
        minute=AUTO_CLOSE_ROUTINE_MINUTE,
        second=0,
        microsecond=0,
    )
    if candidate <= local:
        candidate += timedelta(days=1)
    return candidate


def ensure_auto_close_schedule(now: datetime | None = None) -> Any:
    """Seed idempotente do agendamento diário da rotina 06h (Slice 003).

        `get_or_create` por `name`: reaplicar nunca duplica. Linhas existentes
    são preservadas (inclusive o cursor `next_run` do scheduler). DAILY com
    `repeats=-1` (para sempre); `cluster` explícito e implantado (`llm` —
    `cluster=NULL` cairia no cluster default `ats`, não implantado). Aponta
    direto para o serviço (sem wrapper em outro app).

        Args:
            now: Instante de referência (default: agora). Exposto para testes
                determinísticos do cálculo do próximo 06:00.

        Returns:
            O `Schedule` (existente ou recém-criado).
    """
    from django_q.models import Schedule

    schedule, _created = Schedule.objects.get_or_create(
        name=AUTO_CLOSE_SCHEDULE_NAME,
        defaults={
            "func": AUTO_CLOSE_SCHEDULE_FUNC,
            "schedule_type": Schedule.DAILY,
            "cluster": AUTO_CLOSE_SCHEDULE_CLUSTER,
            "repeats": -1,
            "next_run": next_daily_0600(now or timezone.now()),
        },
    )
    return schedule


# ── Supplemental attachment ────────────────────────────────────────────────


ELIGIBLE_SUPPLEMENTAL_STATUSES: frozenset[str] = frozenset(
    {
        CaseStatus.R1_ACK_PROCESSING,
        CaseStatus.EXTRACTING,
        CaseStatus.LLM_STRUCT,
        CaseStatus.LLM_SUGGEST,
        CaseStatus.R2_POST_WIDGET,
        CaseStatus.WAIT_DOCTOR,
    }
)


def add_supplemental_case_attachment(
    *,
    case: Case,
    uploaded_file: UploadedFile,
    user: Any,
    note: str,
) -> CaseAttachment:
    """Adiciona um anexo complementar a um caso antes da decisão médica.

    Regras:
    - note é obrigatório e não vazio.
    - Caso não pode ter doctor_decision preenchido.
    - Caso não pode estar CLEANED.
    - Status deve ser elegível (antes/durante avaliação médica).
    - Se status == WAIT_DOCTOR e houver lock ativo de outro usuário, bloqueia.
    - upload_phase = "supplemental"
    - uploaded_when_case_status = case.status
    - Registra CASE_ATTACHMENT_SUPPLEMENT_ADDED.
    - Operação transacional com select_for_update().

    Args:
        case: O caso ao qual adicionar o anexo.
        uploaded_file: Arquivo enviado.
        user: Usuário NIR que está adicionando.
        note: Justificativa obrigatória.

    Returns:
        O CaseAttachment criado.

    Raises:
        ValueError: Se validações falharem.
    """
    if not note.strip():
        raise ValueError("Justificativa/nota obrigatória para anexo complementar.")

    with transaction.atomic():
        case = Case.objects.select_for_update().get(pk=case.pk)

        # Elegibilidade: status não CLEANED
        if case.status == CaseStatus.CLEANED:
            raise ValueError("Caso encerrado (CLEANED) não pode receber anexos complementares.")

        # Elegibilidade: doctor_decision não preenchido
        if case.doctor_decision:
            raise ValueError(
                "Caso já possui decisão médica. Anexos complementares só são permitidos antes da decisão médica."
            )

        # Elegibilidade: status elegível
        if case.status not in ELIGIBLE_SUPPLEMENTAL_STATUSES:
            raise ValueError(
                f"Status {case.status} não é elegível para anexo complementar. "
                f"Estados elegíveis: {sorted(ELIGIBLE_SUPPLEMENTAL_STATUSES)}"
            )

        # Lock check: se WAIT_DOCTOR, verificar lock ativo de outro usuário
        if case.status == CaseStatus.WAIT_DOCTOR:
            now = timezone.now()
            if (
                case.locked_by is not None
                and case.locked_until is not None
                and case.locked_until > now
                and case.locked_by_id != user.pk
            ):
                raise ValueError(
                    f"Este caso está reservado por Dr(a). {case.locked_by.display_name}. "
                    "Aguarde a liberação ou comunique o médico."
                )

        # Defesa em profundidade: limite de anexos ativos por caso.
        # A view valida o lote inteiro antes do loop; aqui garantimos que qualquer
        # caller direto do serviço também respeite o limite.
        max_attachments = settings.INTAKE_MAX_ATTACHMENTS_PER_CASE
        existing_active = case.attachments.filter(is_suppressed=False).count()
        if existing_active + 1 > max_attachments:
            raise ValueError(
                f"Máximo de {max_attachments} anexos por caso. Já existem {existing_active} anexo(s) ativo(s)."
            )

        # Criar o anexo via helper existente
        attachment = create_case_attachment(
            case=case,
            uploaded_file=uploaded_file,
            user=user,
            upload_phase="supplemental",
        )

        # Preencher campos específicos
        attachment.note = note.strip()
        attachment.uploaded_when_case_status = case.status
        attachment.save(update_fields=["note", "uploaded_when_case_status"])

        # Registrar evento específico
        _record_event(
            case,
            "CASE_ATTACHMENT_SUPPLEMENT_ADDED",
            user,
            payload={
                "attachment_id": str(attachment.attachment_id),
                "original_filename": attachment.original_filename,
                "content_type": attachment.content_type,
                "size_bytes": attachment.size_bytes,
                "sha256": attachment.sha256,
                "note": note.strip(),
                "case_status_at_upload": case.status,
            },
        )

    return CaseAttachment.objects.get(pk=attachment.pk)


# ── Attachment suppression ────────────────────────────────────────────────


def suppress_case_attachment(
    *,
    attachment: CaseAttachment,
    user: Any,
    reason: str,
) -> CaseAttachment:
    """Suprime um anexo ativo de forma auditável.

    Operação transacional com select_for_update. Valida motivo obrigatório
    e idempotência (anexo já suprimido não pode ser suprimido novamente).

    Registra CASE_ATTACHMENT_SUPPRESSED em CaseEvent com payload contendo
    metadados mínimos (sem conteúdo clínico integral).

    Args:
        attachment: O anexo a ser suprimido (deve estar ativo).
        user: Usuário NIR que está suprimindo.
        reason: Motivo obrigatório da supressão.

    Returns:
        O anexo com campos de supressão preenchidos.

    Raises:
        ValueError: Se motivo vazio ou anexo já suprimido.
    """
    if not reason.strip():
        raise ValueError("Motivo obrigatório para supressão do anexo.")

    with transaction.atomic():
        # Lock the attachment row for update
        att = CaseAttachment.objects.select_for_update().get(pk=attachment.pk)

        if att.is_suppressed:
            raise ValueError(f"Anexo {att.attachment_id} já está suprimido.")

        now = timezone.now()
        att.is_suppressed = True
        att.suppressed_at = now
        att.suppressed_by = user
        att.suppression_reason = reason.strip()
        att.save(
            update_fields=[
                "is_suppressed",
                "suppressed_at",
                "suppressed_by",
                "suppression_reason",
            ]
        )

        # Record audit event with metadata only (no clinical content)
        _record_event(
            att.case,
            "CASE_ATTACHMENT_SUPPRESSED",
            user,
            payload={
                "attachment_id": str(att.attachment_id),
                "original_filename": att.original_filename,
                "content_type": att.content_type,
                "size_bytes": att.size_bytes,
                "sha256": att.sha256,
                "reason": reason.strip(),
            },
        )

    return CaseAttachment.objects.get(pk=att.pk)


# ── System communication notices ────────────────────────────────────────


SUPPORTED_SYSTEM_NOTICE_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "CASE_ATTACHMENT_SUPPRESSED",
        "CASE_ATTACHMENT_SUPPLEMENT_ADDED",
        "CASE_CORRECTION_CREATED",
        "CASE_MARKED_SUPERSEDED",
        # Slice 002 — eventos operacionais estruturados (legados + novos)
        "POST_SCHEDULE_ISSUE_OPENED",
        "POST_SCHEDULE_ISSUE_RESPONDED",
        "POST_ACCEPTANCE_ISSUE_OPENED",
        "POST_ACCEPTANCE_ISSUE_RESPONDED",
        "POST_ACCEPTANCE_ISSUE_ACKNOWLEDGED",
        "CASE_ADMINISTRATIVELY_CLOSED",
        # Slice 003 — troca médica (conjunto autorizado difere do detectado)
        "DOCTOR_PROCEDURE_SET_CHANGED",
        # POST_SCHEDULE_ISSUE_ACKNOWLEDGED omitido: payload legado vazio,
        # é ruído na thread. POST_ACCEPTANCE_ISSUE_ACKNOWLEDGED incluído
        # pois possui cycle_id, context e admission_flow úteis (Slice 002 C6).
    }
)
"""Eventos suportados que geram mensagens sistêmicas na thread.

Slice 001: artefatos clínicos e reenvio corrigido.
Slice 002: fluxos operacionais estruturados (intercorrência, encerramento).

POST_SCHEDULE_ISSUE_ACKNOWLEDGED foi avaliado e omitido:
- payload vazio ({}) sem conteúdo significativo para a thread;
- é passo interno de workflow;
- NIR ver a resposta na thread já representa a 'ciência'.
"""


# Máximo de caracteres para o corpo de uma mensagem sistêmica
SYSTEM_NOTICE_BODY_MAX_LENGTH = 500


def _format_attachment_suppressed(payload: dict[str, object]) -> str:
    """Formata corpo para CASE_ATTACHMENT_SUPPRESSED."""
    filename = str(payload.get("original_filename", "") or "")
    reason = str(payload.get("reason", "") or "")
    parts = ["Anexo suprimido pelo NIR"]
    if filename:
        parts.append(filename)
    if reason:
        parts.append(f"— motivo: {reason}")
    return " ".join(parts).strip()


def _format_attachment_supplement_added(payload: dict[str, object]) -> str:
    """Formata corpo para CASE_ATTACHMENT_SUPPLEMENT_ADDED."""
    filename = str(payload.get("original_filename", "") or "")
    note = str(payload.get("note", "") or "")
    parts = ["Anexo complementar adicionado pelo NIR"]
    if filename:
        parts.append(filename)
    if note:
        parts.append(f"— observação: {note}")
    return " ".join(parts).strip()


def _format_correction_created(payload: dict[str, object]) -> str:
    """Formata corpo para CASE_CORRECTION_CREATED."""
    reason = str(payload.get("correction_reason", "") or "")
    parts = ["Reenvio corrigido criado pelo NIR para este caso."]
    if reason:
        parts.append(f"Motivo: {reason}")
    return " ".join(parts).strip()


def _format_marked_superseded(payload: dict[str, object]) -> str:
    """Formata corpo para CASE_MARKED_SUPERSEDED."""
    reason = str(payload.get("correction_reason", "") or "")
    parts = ["Este caso foi corrigido por novo envio."]
    if reason:
        parts.append(f"Motivo: {reason}")
    return " ".join(parts).strip()


def _format_post_schedule_issue_opened(payload: dict[str, object]) -> str:
    """Formata corpo para POST_SCHEDULE_ISSUE_OPENED (legado)."""
    reason = str(payload.get("reason", "") or "")
    message = str(payload.get("message", "") or "")
    label = get_post_schedule_issue_reason_label(reason)
    parts = ["Intercorrência pós-aceitação aberta pelo NIR"]
    if label:
        parts.append(f"— {label}")
    if message:
        parts.append(f"Mensagem: {message}")
    return " ".join(parts).strip()


POST_SCHEDULE_ISSUE_ACTION_LABELS: dict[str, str] = {
    "cancel": "Cancelado",
    "reschedule": "Reagendado",
    "maintain": "Mantido",
    "deny": "Solicitação negada",
}


def _format_post_schedule_issue_responded(payload: dict[str, object]) -> str:
    """Formata corpo para POST_SCHEDULE_ISSUE_RESPONDED (legado)."""
    action = str(payload.get("action", "") or "")
    response_message = str(payload.get("response_message", "") or "")
    action_label = POST_SCHEDULE_ISSUE_ACTION_LABELS.get(action, action)
    parts = ["Intercorrência respondida pelo agendador"]
    if action:
        parts.append(f"— {action_label}")
    if response_message:
        parts.append(f"Mensagem: {response_message}")
    return " ".join(parts).strip()


def _format_post_acceptance_issue_opened(payload: dict[str, object]) -> str:
    """Formata corpo para POST_ACCEPTANCE_ISSUE_OPENED.

    Slice 003 C6/F1: inclui contexto traduzido, fluxo de admissao
    traduzido e cycle_id completo do payload. Nao consulta Case nem
    campos ativos.
    """
    from apps.cases.admission import ADMISSION_FLOW_MAP

    reason = str(payload.get("reason", "") or "")
    message = str(payload.get("message", "") or "")
    context = str(payload.get("context", "") or "")
    admission_flow = str(payload.get("admission_flow", "") or "")
    cycle_id = str(payload.get("cycle_id", "") or "")

    label = get_post_schedule_issue_reason_label(reason)
    flow_label = ADMISSION_FLOW_MAP.get(admission_flow, admission_flow)
    context_label = "apenas para ciência" if context == "operational_notice" else "com agendamento"

    parts = ["Intercorrência pós-aceitação aberta pelo NIR"]
    if label:
        parts.append(f"— {label}")
    if flow_label:
        parts.append(f"Fluxo: {flow_label}")
    if context_label:
        parts.append(f"Modo: {context_label}")
    if cycle_id:
        parts.append(f"Ciclo: {cycle_id}")
    if message:
        parts.append(f"Mensagem: {message}")
    return " ".join(parts).strip()


def _format_post_acceptance_issue_responded(payload: dict[str, object]) -> str:
    """Formata corpo para POST_ACCEPTANCE_ISSUE_RESPONDED."""
    action = str(payload.get("action", "") or "")
    response_message = str(payload.get("response_message", "") or "")
    action_label = POST_SCHEDULE_ISSUE_ACTION_LABELS.get(action, action)
    parts = ["Intercorrência respondida pelo agendador"]
    if action:
        parts.append(f"— {action_label}")
    if response_message:
        parts.append(f"Mensagem: {response_message}")
    return " ".join(parts).strip()


def _format_post_acceptance_issue_acknowledged(payload: dict[str, object]) -> str:
    """Formata corpo para POST_ACCEPTANCE_ISSUE_ACKNOWLEDGED.

    Projecao pura do payload — nao consulta Case.appointment_at mutavel.
    Incluido (diferente do legado POST_SCHEDULE_ISSUE_ACKNOWLEDGED) pois
    o payload contem cycle_id, context e admission_flow (Slice 002 C6).

    Slice 003 C6/F1: inclui contexto traduzido, fluxo de admissao
    traduzido e cycle_id completo.
    """
    from apps.cases.admission import ADMISSION_FLOW_MAP

    context = str(payload.get("context", "") or "")
    admission_flow = str(payload.get("admission_flow", "") or "")
    cycle_id = str(payload.get("cycle_id", "") or "")
    flow_label = ADMISSION_FLOW_MAP.get(admission_flow, admission_flow)
    context_label = "apenas para ciência" if context == "operational_notice" else "com agendamento"

    parts = ["Ciência da intercorrência pós-aceitação confirmada."]
    if flow_label:
        parts.append(f"Fluxo: {flow_label}.")
    if context_label:
        parts.append(f"Modo: {context_label}.")
    if cycle_id:
        parts.append(f"Ciclo: {cycle_id}.")
    return " ".join(parts).strip()


def _format_administratively_closed(payload: dict[str, object]) -> str:
    """Formata corpo para CASE_ADMINISTRATIVELY_CLOSED."""
    reason_code = str(payload.get("reason_code", "") or "")
    reason_text = str(payload.get("reason_text", "") or "")
    previous_status = str(payload.get("previous_status", "") or "")
    reason_label = ADMINISTRATIVE_CLOSURE_REASONS.get(reason_code, reason_code)
    parts = ["Caso encerrado administrativamente"]
    if reason_label:
        parts.append(f"— motivo: {reason_label}")
    if reason_text and reason_text != reason_label:
        parts.append(f"({reason_text})")
    if previous_status:
        parts.append(f"Status anterior: {previous_status}")
    return " ".join(parts).strip()


def _procedure_labels_for_notice(procedure_types: Any) -> str:
    """Labels de procedimento para mensagem sistêmica — total, nunca levanta.

    Diferente de ``format_procedure_selection`` (que valida a matriz e falha
    fechado para escrita), a projeção de evento precisa renderizar payloads
    históricos ou vazios sem quebrar a transação de origem — um conjunto
    vazio é legítimo (negativa integral).
    """
    from apps.cases.models import ProcedureType
    from apps.cases.procedures import PROCEDURE_ORDER

    values = {str(raw) for raw in (procedure_types or [])}
    ordered = sorted(values, key=lambda t: PROCEDURE_ORDER.get(t, len(PROCEDURE_ORDER)))
    return " + ".join(ProcedureType(t).label if t in ProcedureType.values else t for t in ordered)


def _format_doctor_procedure_set_changed(payload: dict[str, object]) -> str:
    """Formata corpo para DOCTOR_PROCEDURE_SET_CHANGED (D11).

    Projeta a transformação detectado → autorizado com labels do catálogo.
    Não copia texto clínico: a razão autoritativa permanece em
    ``CaseProcedure.doctor_reason``; aqui só se registra a presença.
    """
    detected_label = _procedure_labels_for_notice(payload.get("detected")) or "nenhum procedimento"
    approved_label = _procedure_labels_for_notice(payload.get("approved")) or "nenhum procedimento"
    parts = [f"Procedimento autorizado alterado pelo médico: {detected_label} → {approved_label}."]
    if payload.get("reason_present"):
        parts.append("Motivo registrado na decisão médica.")
    return " ".join(parts).strip()


_SYSTEM_NOTICE_FORMATTERS: dict[str, Callable[[dict[str, object]], str]] = {
    "CASE_ATTACHMENT_SUPPRESSED": _format_attachment_suppressed,
    "CASE_ATTACHMENT_SUPPLEMENT_ADDED": _format_attachment_supplement_added,
    "CASE_CORRECTION_CREATED": _format_correction_created,
    "CASE_MARKED_SUPERSEDED": _format_marked_superseded,
    # Slice 002 — legados + novos
    "POST_SCHEDULE_ISSUE_OPENED": _format_post_schedule_issue_opened,
    "POST_SCHEDULE_ISSUE_RESPONDED": _format_post_schedule_issue_responded,
    "POST_ACCEPTANCE_ISSUE_OPENED": _format_post_acceptance_issue_opened,
    "POST_ACCEPTANCE_ISSUE_RESPONDED": _format_post_acceptance_issue_responded,
    "POST_ACCEPTANCE_ISSUE_ACKNOWLEDGED": _format_post_acceptance_issue_acknowledged,
    "CASE_ADMINISTRATIVELY_CLOSED": _format_administratively_closed,
    # Slice 003 — troca médica
    "DOCTOR_PROCEDURE_SET_CHANGED": _format_doctor_procedure_set_changed,
}


def build_system_notice_body(event: CaseEvent) -> str | None:
    """Constrói o corpo da mensagem sistêmica para um CaseEvent.

    Retorna None se o evento não for suportado.
    O corpo é truncado em SYSTEM_NOTICE_BODY_MAX_LENGTH.
    """
    fmt = _SYSTEM_NOTICE_FORMATTERS.get(event.event_type)
    if fmt is None:
        return None
    body: str = fmt(event.payload or {})
    if len(body) > SYSTEM_NOTICE_BODY_MAX_LENGTH:
        body = body[: SYSTEM_NOTICE_BODY_MAX_LENGTH - 3] + "..."
    return body


def create_system_communication_notice_for_event(event: CaseEvent) -> CaseCommunicationMessage | None:
    """Projeta um CaseEvent suportado em CaseCommunicationMessage sistêmica.

    Regras:
    - Retorna None para evento não suportado.
    - Se já existir event.communication_notice, retorna a existente (idempotente).
    - Cria CaseCommunicationMessage com message_type="system".
    - author=None, author_role="".
    - Não cria notificação individual.
    - Não cria CaseEvent adicional.
    """
    from apps.cases.models import CaseCommunicationMessage

    # Ignorar eventos não suportados
    if event.event_type not in SUPPORTED_SYSTEM_NOTICE_EVENT_TYPES:
        return None

    # Ignorar events de comunicação (evitar loop/ruído)
    if event.event_type == "CASE_COMMUNICATION_MESSAGE_POSTED":
        return None

    # Idempotência: verificar se já existe
    try:
        return event.communication_notice
    except CaseCommunicationMessage.DoesNotExist:
        pass

    # Construir corpo
    body = build_system_notice_body(event)
    if body is None:
        return None

    # Criar mensagem sistêmica (sem notificações)
    msg = CaseCommunicationMessage.objects.create(
        case=event.case,
        message_type="system",
        author=None,
        author_role="",
        body=body,
        source_event=event,
        system_event_type=event.event_type,
    )

    return msg


# ── Shared day window and operational-notice queries ───────────────────


def local_day_bounds(day: date | None = None) -> tuple[datetime, datetime]:
    """Início e fim do dia local (timezone-aware) para filtros ORM.

    Usa o fuso horário configurado no Django (TIME_ZONE), não a data UTC de
    ``timezone.now().date()``. Isso evita o bug de fronteira UTC/local onde
    ``timezone.now()`` já está no dia seguinte UTC enquanto o fuso local
    ainda está no dia anterior.

    Exemplo:
        timezone.now()  = 2026-06-01 01:00 UTC
        localdate(Bahia)= 2026-05-31 22:00 BRT
        day=None        → bounds de 2026-05-31 00:00 até 2026-06-01 00:00 BRT
    """
    local_day = day or timezone.localdate()
    current_tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(local_day, time.min), current_tz)
    end = start + timedelta(days=1)
    return start, end


def unacknowledged_operational_notice_qs() -> QuerySet[Case]:
    """Casos com aviso operacional (fluxo sem agendamento) aguardando ciencia do CHD.

    Fonte unica do criterio "fila de ciencia operacional", compartilhada entre
    a renderizacao da fila do scheduler e o contador do badge/avatar — assim
    badge e fila nunca divergem.

    Slice 001: o filtro diario foi removido para que notices operacionais
    iniciais persistam ate ACK, independentemente da data de criacao.
    O historico "ciencias confirmadas hoje" continua filtrado pelo timestamp
    do ACK, nao pelo timestamp do notice.

    Slice 003: exclui casos com intercorrencia operacional ativa
    (post_acceptance_issue_context='operational_notice' + opened) para
    evitar duplicidade — o card mais recente substitui o inicial.

    - fluxo em ``OPERATIONAL_NOTICE_FLOWS``
      (immediate/pre_icu/ward_icu_backup/pediatric_em);
    - existe evento de aviso (novo ``ADMISSION_FLOW_OPERATIONAL_NOTICE`` ou
      legado ``IMMEDIATE_ADMISSION_OPERATIONAL_NOTICE``) sem restricao de data;
    - caso nao esta em ``WAIT_APPT``;
    - sem evento de ack (novo ``SCHEDULER_OPERATIONAL_NOTICE_ACK`` ou legado
      ``SCHEDULER_IMMEDIATE_ACK``);
    - sem intercorrencia operacional ativa (evita duplicidade Slice 003).
    """
    return (
        Case.objects.filter(
            doctor_admission_flow__in=OPERATIONAL_NOTICE_FLOWS,
            events__event_type__in=OPERATIONAL_NOTICE_EVENT_TYPES,
        )
        .exclude(status=CaseStatus.WAIT_APPT)
        .exclude(events__event_type__in=OPERATIONAL_NOTICE_ACK_EVENT_TYPES)
        .exclude(
            post_schedule_issue_status=POST_SCHEDULE_ISSUE_STATUS_OPENED,
            post_acceptance_issue_context=POST_ACCEPTANCE_ISSUE_CONTEXT_OPERATIONAL,
        )
        .distinct()
    )
