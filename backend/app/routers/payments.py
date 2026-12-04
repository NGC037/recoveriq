import json
import os
import uuid
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Request, Header
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.core.database import get_db
from app.core.security import get_current_user
from app.models.tenant import User
from app.models.loan import LoanAccount, Borrower
from app.models.case import RecoveryCase
from app.models.field import PromiseToPay
from app.models.finance import Payment
from app.services.payment_svc import (
    verify_razorpay_signature, generate_spot_cash_otp,
    verify_spot_cash_otp, generate_qr_signed_receipt
)
from app.services.audit_logger import log_audit_event

router = APIRouter(tags=["Payments & Reconciliation"])

class PaymentIntentRequest(BaseModel):
    case_id: str
    amount: float
    mode: str = "RAZORPAY_LINK"  # RAZORPAY_LINK or SPOT_CASH_OTP

class SpotCashConfirmRequest(BaseModel):
    payment_id: str
    otp: str

@router.post("/payments/intents")
async def create_payment_intent(
    body: PaymentIntentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    row = (await db.execute(
        select(RecoveryCase, LoanAccount, Borrower)
        .join(LoanAccount, RecoveryCase.loan_id == LoanAccount.id)
        .join(Borrower, LoanAccount.borrower_id == Borrower.id)
        .where(RecoveryCase.id == body.case_id, RecoveryCase.tenant_id == current_user.tenant_id)
    )).first()
    if not row:
        raise HTTPException(status_code=404, detail="Case not found")

    case, loan, borrower = row
    if body.amount <= 0:
        raise HTTPException(status_code=400, detail="Payment amount must be positive")

    gateway_ref = f"order_{uuid.uuid4().hex[:14]}"
    idem_key = f"idem_{uuid.uuid4().hex}"
    otp_plain, otp_hash = (generate_spot_cash_otp() if body.mode == "SPOT_CASH_OTP" else (None, None))

    payment = Payment(
        tenant_id=current_user.tenant_id,
        case_id=case.id,
        gateway_ref=gateway_ref,
        idempotency_key=idem_key,
        payment_mode=body.mode,
        amount=body.amount,
        status="PENDING",
        spot_otp_hash=otp_hash
    )
    db.add(payment)
    await db.flush()
    case.state = "PAYMENT_PENDING"
    case.version += 1

    await log_audit_event(
        db, current_user.tenant_id, current_user.id, "PAYMENT_INTENT_CREATED", "Payment", payment.id,
        {"mode": body.mode, "amount": body.amount, "gateway_ref": gateway_ref}
    )
    await db.commit()

    resp = {
        "payment_id": payment.id,
        "gateway_ref": gateway_ref,
        "amount": body.amount,
        "status": "PENDING",
        "payment_link": f"https://rzp.io/i/{gateway_ref}"
    }
    if otp_plain:
        # In production this is dispatched via SMS/WhatsApp to borrower; returned in sandbox for demo testing
        resp["sandbox_borrower_otp"] = otp_plain
    return resp

@router.post("/payments/spot-cash/confirm")
async def confirm_spot_cash(
    body: SpotCashConfirmRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    payment = (await db.execute(
        select(Payment).where(Payment.id == body.payment_id, Payment.tenant_id == current_user.tenant_id)
    )).scalar_one_or_none()
    if not payment or payment.payment_mode != "SPOT_CASH_OTP":
        raise HTTPException(status_code=404, detail="Spot-cash payment not found")
    if payment.status == "VERIFIED":
        return {"status": "already_verified", "payment_id": payment.id}

    if not payment.spot_otp_hash or not verify_spot_cash_otp(body.otp, payment.spot_otp_hash):
        raise HTTPException(status_code=400, detail="Invalid borrower confirmation OTP")

    return await _settle_verified_payment(db, payment, current_user.id)

@router.post("/webhooks/payment")
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db)
):
    raw_body = await request.body()
    if x_razorpay_signature and not verify_razorpay_signature(raw_body, x_razorpay_signature):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    payload = json.loads(raw_body.decode("utf-8"))
    entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
    order_id = entity.get("order_id") or payload.get("gateway_ref")

    payment = (await db.execute(select(Payment).where(Payment.gateway_ref == order_id))).scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="Matching payment intent not found")

    # Idempotency guard: replay of duplicate webhook must NOT double-post
    if payment.status == "VERIFIED":
        return {"status": "idempotent_duplicate_ignored", "payment_id": payment.id}

    return await _settle_verified_payment(db, payment, "RAZORPAY_WEBHOOK")

async def _settle_verified_payment(db: AsyncSession, payment: Payment, actor_id: str) -> dict:
    row = (await db.execute(
        select(RecoveryCase, LoanAccount, Borrower)
        .join(LoanAccount, RecoveryCase.loan_id == LoanAccount.id)
        .join(Borrower, LoanAccount.borrower_id == Borrower.id)
        .where(RecoveryCase.id == payment.case_id)
    )).first()
    case, loan, borrower = row

    now = datetime.now(timezone.utc)
    payment.status = "VERIFIED"
    payment.verified_at = now

    # Deduct verified payment from overdue amount once
    loan.overdue_amount = max(0.0, round(loan.overdue_amount - payment.amount, 2))
    case.state = "RESOLVED" if loan.overdue_amount == 0 else "PARTIAL_PAID"
    case.version += 1

    # Fulfill active PTPs automatically
    active_ptps = (await db.execute(
        select(PromiseToPay).where(PromiseToPay.case_id == case.id, PromiseToPay.state == "ACTIVE")
    )).scalars().all()
    for ptp in active_ptps:
        ptp.state = "FULFILLED"

    _, qr_hash = generate_qr_signed_receipt(
        payment.id, payment.gateway_ref, loan.lender_loan_ref, borrower.full_name, payment.amount, now
    )
    payment.receipt_qr_hash = qr_hash

    await log_audit_event(
        db, payment.tenant_id, actor_id, "PAYMENT_VERIFIED_SETTLED", "Payment", payment.id,
        {"amount": payment.amount, "remaining_overdue": loan.overdue_amount, "case_state": case.state, "qr_hash": qr_hash[:16]}
    )
    await db.commit()
    return {
        "status": "verified",
        "payment_id": payment.id,
        "case_state": case.state,
        "remaining_overdue": loan.overdue_amount,
        "receipt_url": f"/api/v1/payments/{payment.id}/receipt"
    }

@router.get("/payments/{payment_id}/receipt")
async def download_receipt(payment_id: str):
    pdf_path = f"receipts/{payment_id}.pdf"
    if not os.path.exists(pdf_path):
        raise HTTPException(status_code=404, detail="Receipt PDF not found")
    return FileResponse(pdf_path, media_type="application/pdf", filename=f"RecoverIQ_Receipt_{payment_id}.pdf")