from datetime import date, datetime, timezone
from decimal import Decimal
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.field import PromiseToPay, BorrowerNote
from app.models.case import RecoveryCase
from app.models.loan import LoanAccount
from app.models.finance import Payment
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

    expired_ptps = (await db.execute(stmt.with_for_update())).scalars().all()
    escalated_count = 0
    for ptp in expired_ptps:
        case = (
            await db.execute(
                select(RecoveryCase).where(RecoveryCase.id == ptp.case_id).with_for_update()
            )
        ).scalar_one_or_none()
        if not case:
            continue

        loan = (
            await db.execute(select(LoanAccount).where(LoanAccount.id == case.loan_id))
        ).scalar_one_or_none()
        if loan and Decimal(str(loan.overdue_amount)) <= Decimal("0.00"):
            ptp.state = "FULFILLED"
            await log_audit_event(
                db,
                ptp.tenant_id,
                "SYSTEM_PTP_WORKER",
                "PTP_FULFILLED_RECONCILIATION",
                "PromiseToPay",
                ptp.id,
                {"case_id": case.id, "reason": "OVERDUE_BALANCE_CLEARED"},
            )
            continue

        pending_payment = (
            await db.execute(
                select(Payment.id).where(
                    Payment.tenant_id == ptp.tenant_id,
                    Payment.case_id == case.id,
                    Payment.status == "INTENT_CREATED",
                )
            )
        ).scalar_one_or_none()
        if pending_payment or case.state == "PAYMENT_PENDING":
            continue

        ptp.state = "BROKEN"
        if case.state == "PTP_ACTIVE":
            await transition_case_state(
                db, case, "IN_PROGRESS", actor_id="SYSTEM_WORKER", reason="PTP_EXPIRED_BROKEN", source="REDIS_WORKER"
            )
        await log_audit_event(
            db, ptp.tenant_id, "SYSTEM_WORKER", "PTP_BROKEN_ESCALATED", "PromiseToPay", ptp.id,
            {"case_id": case.id, "promised_amount": str(ptp.promised_amount), "promised_date": ptp.promised_date.isoformat()}
        )
        escalated_count += 1
    await db.commit()
    return escalated_count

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


async def process_voice_note_transcription(db: AsyncSession, payload: dict) -> dict:
    from app.intelligence.speech_sentiment import transcribe_and_analyze_note

    note_id = payload.get("note_id")
    tenant_id = payload.get("tenant_id")
    note = (
        await db.execute(
            select(BorrowerNote)
            .where(BorrowerNote.id == note_id, BorrowerNote.tenant_id == tenant_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not note:
        return {"status": "NOTE_NOT_FOUND"}
    if note.transcript_status == "APPROVED":
        return {"status": "ALREADY_APPROVED", "note_id": note.id}

    ai_result = await transcribe_and_analyze_note(
        raw_text=note.raw_text,
        audio_path=note.audio_path,
        language=note.language,
    )
    note.transcript = ai_result.get("transcript") or note.raw_text
    note.sentiment_label = ai_result.get("sentiment", "UNCERTAIN")
    note.reason_category = ai_result.get("reason_category", "UNKNOWN")
    note.sentiment_confidence = float(ai_result.get("confidence", 0.5))
    note.transcript_status = "PENDING_AGENT_REVIEW"
    await log_audit_event(
        db,
        note.tenant_id,
        "SYSTEM_VOICE_WORKER",
        "VOICE_NOTE_TRANSCRIBED",
        "BorrowerNote",
        note.id,
        {"transcript_status": note.transcript_status, "sentiment": note.sentiment_label},
    )
    await db.commit()
    return {"status": "TRANSCRIBED_PENDING_REVIEW", "note_id": note.id}