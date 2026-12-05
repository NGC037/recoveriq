from datetime import date, datetime, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.field import PromiseToPay
from app.models.case import RecoveryCase
from app.models.settlement import SettlementOffer
from app.models.consent import CommunicationLog
from app.services.state_machine import transition_case_state
from app.services.audit_logger import log_audit_event

async def process_expired_ptps(db: AsyncSession, tenant_id: str | None = None) -> int:
    today = date.today()
    stmt = select(PromiseToPay).where(
        PromiseToPay.state == "ACTIVE",
        PromiseToPay.promised_date < today,
    )
    if tenant_id:
        stmt = stmt.where(PromiseToPay.tenant_id == tenant_id)

    expired_ptps = (await db.execute(stmt)).scalars().all()
    count = 0
    for ptp in expired_ptps:
        ptp.state = "BROKEN"
        case = (await db.execute(select(RecoveryCase).where(RecoveryCase.id == ptp.case_id))).scalar_one_or_none()
        if case and case.state == "PTP_ACTIVE":
            await transition_case_state(
                db, case, "IN_PROGRESS", actor_id="SYSTEM_WORKER", reason="PTP_EXPIRED_BROKEN", source="REDIS_WORKER"
            )
        await log_audit_event(
            db, ptp.tenant_id, "SYSTEM_WORKER", "PTP_MARKED_BROKEN", "PromiseToPay", ptp.id,
            {"case_id": ptp.case_id, "promised_date": ptp.promised_date.isoformat()}
        )
        count += 1
    await db.commit()
    return count

async def process_expired_settlements(db: AsyncSession, tenant_id: str | None = None) -> int:
    today = date.today()
    stmt = select(SettlementOffer).where(
        SettlementOffer.status == "PENDING_APPROVAL",
        SettlementOffer.valid_until < today,
    )
    if tenant_id:
        stmt = stmt.where(SettlementOffer.tenant_id == tenant_id)

    offers = (await db.execute(stmt)).scalars().all()
    count = 0
    for offer in offers:
        offer.status = "EXPIRED"
        await log_audit_event(
            db, offer.tenant_id, "SYSTEM_WORKER", "SETTLEMENT_EXPIRED", "SettlementOffer", offer.id,
            {"case_id": offer.case_id, "valid_until": offer.valid_until.isoformat()}
        )
        count += 1
    await db.commit()
    return count

async def reconcile_delivery_receipt(db: AsyncSession, payload: dict) -> dict:
    msg_id = payload.get("provider_message_id")
    delivery_status = payload.get("status", "DELIVERED").upper()
    if not msg_id:
        return {"updated": False}

    log_row = (
        await db.execute(select(CommunicationLog).where(CommunicationLog.provider_message_id == msg_id))
    ).scalar_one_or_none()
    if not log_row:
        return {"updated": False}

    if delivery_status in {"DELIVERED", "FAILED", "RETRYING"}:
        log_row.status = delivery_status
        if delivery_status == "FAILED":
            log_row.block_reason = payload.get("error_reason", "PROVIDER_DELIVERY_FAILED")
        await db.commit()
    return {"updated": True, "communication_id": log_row.id, "status": log_row.status}