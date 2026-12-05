from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.case import RecoveryCase
from app.services.audit_logger import log_audit_event

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "NEW": {"SCORED", "ALLOCATED", "ASSIGNED", "IN_PROGRESS", "HUMAN_REVIEW", "CLOSED_EXTERNAL_LMS"},
    "SCORED": {"ALLOCATED", "ASSIGNED", "FIELD_ASSIGNED", "IN_PROGRESS", "HUMAN_REVIEW", "CLOSED_EXTERNAL_LMS"},
    "ALLOCATED": {"FIELD_ASSIGNED", "ASSIGNED", "IN_PROGRESS", "PTP_ACTIVE", "DISPUTED", "HARDSHIP", "HUMAN_REVIEW", "CLOSED_EXTERNAL_LMS"},
    "ASSIGNED": {"FIELD_ASSIGNED", "IN_PROGRESS", "PTP_ACTIVE", "PAYMENT_PENDING", "DISPUTED", "HARDSHIP", "HUMAN_REVIEW", "CLOSED_EXTERNAL_LMS"},
    "FIELD_ASSIGNED": {"IN_PROGRESS", "PTP_ACTIVE", "PAYMENT_PENDING", "DISPUTED", "HARDSHIP", "HUMAN_REVIEW", "CLOSED_EXTERNAL_LMS"},
    "IN_PROGRESS": {"PTP_ACTIVE", "PAYMENT_PENDING", "PARTIAL_PAID", "RESOLVED", "DISPUTED", "HARDSHIP", "HUMAN_REVIEW", "CLOSED_EXTERNAL_LMS"},
    "PTP_ACTIVE": {"IN_PROGRESS", "PAYMENT_PENDING", "PARTIAL_PAID", "RESOLVED", "DISPUTED", "HARDSHIP", "HUMAN_REVIEW", "CLOSED_EXTERNAL_LMS"},
    "PAYMENT_PENDING": {"PARTIAL_PAID", "RESOLVED", "IN_PROGRESS", "DISPUTED", "HUMAN_REVIEW", "CLOSED_EXTERNAL_LMS"},
    "PARTIAL_PAID": {"PTP_ACTIVE", "PAYMENT_PENDING", "RESOLVED", "DISPUTED", "HARDSHIP", "HUMAN_REVIEW", "CLOSED_EXTERNAL_LMS"},
    "DISPUTED": {"HUMAN_REVIEW", "IN_PROGRESS", "RESOLVED", "CLOSED_EXTERNAL_LMS"},
    "HARDSHIP": {"HUMAN_REVIEW", "IN_PROGRESS", "PTP_ACTIVE", "RESOLVED", "CLOSED_EXTERNAL_LMS"},
    "HUMAN_REVIEW": {"IN_PROGRESS", "FIELD_ASSIGNED", "PTP_ACTIVE", "DISPUTED", "HARDSHIP", "RESOLVED", "CLOSED_EXTERNAL_LMS"},
    "RESOLVED": {"IN_PROGRESS"},
    "CLOSED_EXTERNAL_LMS": set(),
}

async def transition_case_state(
    db: AsyncSession,
    case: RecoveryCase,
    new_state: str,
    actor_id: str,
    reason: str,
    source: str = "API"
) -> RecoveryCase:
    prev_state = case.state
    if prev_state == new_state:
        return case

    allowed = ALLOWED_TRANSITIONS.get(prev_state, set())
    if new_state not in allowed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Invalid case state transition from '{prev_state}' to '{new_state}'."
        )

    case.state = new_state
    case.version += 1

    await log_audit_event(
        db=db,
        tenant_id=case.tenant_id,
        actor_id=actor_id,
        action="CASE_STATE_TRANSITION",
        entity_type="RecoveryCase",
        entity_id=case.id,
        payload={
            "previous_state": prev_state,
            "new_state": new_state,
            "reason": reason,
            "source": source,
            "version": case.version,
        },
    )
    return case