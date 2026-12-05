from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from app.core.database import get_db
from app.core.security import get_current_user
from app.core.permissions import authorize_case_access, authorize_borrower_access
from app.models.tenant import User
from app.models.consent import BorrowerConsent, CommunicationLog
from app.services.consent_service import record_borrower_consent, verify_live_dispatch_policy
from app.integrations.messaging import render_template, dispatch_channel_message
from app.workers.queue import enqueue_background_task

router = APIRouter(tags=["Consent & Communications"])

class ConsentUpdateRequest(BaseModel):
    borrower_id: str
    channel: Literal["WHATSAPP", "SMS", "EMAIL", "VOICE"]
    status: Literal["GRANTED", "WITHDRAWN"]
    source: str = Field(default="FIELD_AGENT_CAPTURE", max_length=60)
    evidence_ref: str | None = Field(default=None, max_length=120)

class NudgeDispatchRequest(BaseModel):
    case_id: str
    channel: Literal["WHATSAPP", "SMS", "EMAIL"]
    template_code: Literal["EMI_REMINDER", "PTP_CONFIRMATION"] = "EMI_REMINDER"
    override_local_hour: int | None = Field(default=None, ge=0, le=23)

class DeliveryStatusCallback(BaseModel):
    provider_message_id: str
    status: Literal["DELIVERED", "FAILED", "RETRYING"]
    error_reason: str | None = None

@router.post("/consent")
async def update_consent(
    body: ConsentUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    borrower = await authorize_borrower_access(db, body.borrower_id, current_user, require_write=True)
    entry = await record_borrower_consent(
        db=db,
        tenant_id=current_user.tenant_id,
        borrower_id=borrower.id,
        channel=body.channel,
        status=body.status,
        source=body.source,
        recorded_by=current_user.id,
        evidence_ref=body.evidence_ref,
    )
    await db.commit()
    return {
        "consent_id": entry.id,
        "borrower_id": entry.borrower_id,
        "channel": entry.channel,
        "status": entry.status,
        "policy_version": entry.policy_version,
    }

@router.get("/consent/{borrower_id}")
async def get_consent_history(
    borrower_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    borrower = await authorize_borrower_access(db, borrower_id, current_user, require_write=False)
    rows = (
        await db.execute(
            select(BorrowerConsent)
            .where(BorrowerConsent.tenant_id == current_user.tenant_id, BorrowerConsent.borrower_id == borrower.id)
            .order_by(desc(BorrowerConsent.created_at))
        )
    ).scalars().all()
    return [
        {
            "id": r.id,
            "channel": r.channel,
            "status": r.status,
            "source": r.source,
            "policy_version": r.policy_version,
            "evidence_ref": r.evidence_ref,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]

@router.post("/communications/nudge")
async def send_compliant_nudge(
    body: NudgeDispatchRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    case, loan, borrower = await authorize_case_access(db, body.case_id, current_user, require_write=True)

    ist_hour = (
        body.override_local_hour
        if body.override_local_hour is not None
        else datetime.now(ZoneInfo("Asia/Kolkata")).hour
    )

    permitted, reason = await verify_live_dispatch_policy(
        db=db,
        tenant_id=current_user.tenant_id,
        borrower_id=borrower.id,
        case_state=case.state,
        channel=body.channel,
        local_hour_24=ist_hour,
    )

    msg_text = render_template(
        body.template_code,
        borrower.preferred_language,
        {
            "amount": f"{loan.overdue_amount:.2f}",
            "loan_ref": loan.lender_loan_ref,
            "link": f"https://pay.recoveriq.in/c/{case.id[:8]}",
            "due_date": loan.due_date.isoformat(),
        },
    )

    if not permitted:
        blocked_log = CommunicationLog(
            tenant_id=current_user.tenant_id,
            case_id=case.id,
            borrower_id=borrower.id,
            channel=body.channel,
            template_code=body.template_code,
            language=borrower.preferred_language,
            content_preview=msg_text,
            status="BLOCKED_POLICY",
            block_reason=reason,
            sent_by=current_user.id,
        )
        db.add(blocked_log)
        await db.commit()
        raise HTTPException(status_code=403, detail=f"Communication blocked by policy: {reason}")

    recipient = borrower.email if body.channel == "EMAIL" else borrower.phone
    delivery = await dispatch_channel_message(body.channel, recipient or borrower.phone, msg_text)
    job_id = await enqueue_background_task(
        "LOG_DELIVERY_RECEIPT", {"case_id": case.id, "msg_id": delivery["provider_message_id"]}
    )

    sent_log = CommunicationLog(
        tenant_id=current_user.tenant_id,
        case_id=case.id,
        borrower_id=borrower.id,
        channel=body.channel,
        template_code=body.template_code,
        language=borrower.preferred_language,
        content_preview=msg_text,
        status=delivery["status"],
        provider_message_id=delivery["provider_message_id"],
        sent_by=current_user.id,
    )
    db.add(sent_log)
    await db.commit()

    return {
        "status": delivery["status"],
        "communication_id": sent_log.id,
        "provider_message_id": delivery["provider_message_id"],
        "background_job_id": job_id,
    }

@router.post("/webhooks/messaging/status")
async def messaging_delivery_status_webhook(
    body: DeliveryStatusCallback,
    db: AsyncSession = Depends(get_db)
):
    from app.workers.tasks import reconcile_delivery_receipt
    result = await reconcile_delivery_receipt(db, body.model_dump())
    if not result.get("updated"):
        raise HTTPException(status_code=404, detail="Communication log entry not found for provider_message_id")
    return result