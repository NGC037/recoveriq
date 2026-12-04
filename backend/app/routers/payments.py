import json
import os
import uuid
from decimal import Decimal
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Request, Header, status
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.core.config import settings
from app.core.database import get_db
from app.core.security import get_current_user
from app.core.permissions import authorize_case_access
from app.integrations.razorpay import razorpay_gateway
from app.models.tenant import User
from app.models.loan import LoanAccount, Borrower
from app.models.case import RecoveryCase
from app.models.field import PromiseToPay
from app.models.finance import Payment
from app.schemas.payment import PaymentIntentRequest, SpotCashConfirmRequest
from app.services.payment_svc import (
    generate_spot_cash_otp,
    verify_spot_cash_otp,
    generate_qr_signed_receipt
)
from app.services.audit_logger import log_audit_event

router = APIRouter(tags=["Payments & Reconciliation"])

@router.post("/payments/intents")
async def create_payment_intent(
    body: PaymentIntentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    case, loan, borrower = await authorize_case_access(
        db, body.case_id, current_user, require_write=True, lock_row=True
    )

    if body.amount > loan.overdue_amount:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Payment amount ({body.amount}) exceeds current overdue balance ({loan.overdue_amount})."
        )

    idem_key = f"idem_{uuid.uuid4().hex}"

    if body.mode == "RAZORPAY_LINK":
        rzp_order = razorpay_gateway.create_order(
            amount_inr=body.amount,
            receipt_ref=f"{loan.lender_loan_ref}-{uuid.uuid4().hex[:6]}",
            notes={"case_id": case.id, "tenant_id": current_user.tenant_id}
        )
        gateway_ref = rzp_order["id"]
        otp_plain, otp_hash, otp_expires = None, None, None
    else:
        gateway_ref = f"cash_{uuid.uuid4().hex[:16]}"
        otp_plain, otp_hash, otp_expires = generate_spot_cash_otp()

    payment = Payment(
        tenant_id=current_user.tenant_id,
        case_id=case.id,
        gateway_ref=gateway_ref,
        idempotency_key=idem_key,
        payment_mode=body.mode,
        amount=body.amount,
        status="PENDING",
        spot_otp_hash=otp_hash,
        spot_otp_expires_at=otp_expires,
        spot_otp_attempts=0
    )
    db.add(payment)
    await db.flush()
    case.state = "PAYMENT_PENDING"
    case.version += 1

    await log_audit_event(
        db, current_user.tenant_id, current_user.id, "PAYMENT_INTENT_CREATED", "Payment", payment.id,
        {"mode": body.mode, "amount": str(body.amount), "gateway_ref": gateway_ref}
    )
    await db.commit()

    resp = {
        "payment_id": payment.id,
        "gateway_ref": gateway_ref,
        "razorpay_key_id": settings.RAZORPAY_KEY_ID if body.mode == "RAZORPAY_LINK" else None,
        "amount": str(body.amount),
        "currency": "INR",
        "status": "PENDING",
    }
    if otp_plain and settings.APP_ENV != "production":
        resp["sandbox_borrower_otp"] = otp_plain
        resp["otp_expires_at"] = otp_expires.isoformat()
    return resp

@router.post("/payments/spot-cash/confirm")
async def confirm_spot_cash(
    body: SpotCashConfirmRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    stmt = (
        select(Payment)
        .where(Payment.id == body.payment_id, Payment.tenant_id == current_user.tenant_id)
        .with_for_update()
    )
    payment = (await db.execute(stmt)).scalar_one_or_none()
    if not payment or payment.payment_mode != "SPOT_CASH_OTP":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Spot-cash payment not found.")

    await authorize_case_access(db, payment.case_id, current_user, require_write=True)

    if payment.status == "VERIFIED":
        return {"status": "already_verified", "payment_id": payment.id}

    if payment.status == "FAILED":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="OTP locked due to max failed attempts.")

    now = datetime.now(timezone.utc)
    otp_expires_at = payment.spot_otp_expires_at
    if otp_expires_at and otp_expires_at.tzinfo is None:
        otp_expires_at = otp_expires_at.replace(tzinfo=timezone.utc)
    if not otp_expires_at or now > otp_expires_at:
        payment.status = "FAILED"
        await log_audit_event(
            db, payment.tenant_id, current_user.id, "SPOT_CASH_OTP_EXPIRED", "Payment", payment.id, {}
        )
        await db.commit()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Borrower OTP has expired. Initiate a new receipt.")

    if payment.spot_otp_attempts >= settings.OTP_MAX_ATTEMPTS:
        payment.status = "FAILED"
        await db.commit()
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Maximum OTP verification attempts exceeded.")

    if not payment.spot_otp_hash or not verify_spot_cash_otp(body.otp, payment.spot_otp_hash):
        payment.spot_otp_attempts += 1
        if payment.spot_otp_attempts >= settings.OTP_MAX_ATTEMPTS:
            payment.status = "FAILED"
        await log_audit_event(
            db, payment.tenant_id, current_user.id, "SPOT_CASH_OTP_FAILED", "Payment", payment.id,
            {"attempts": payment.spot_otp_attempts}
        )
        await db.commit()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid borrower confirmation OTP.")

    # Clear OTP hash after one-time consumption
    payment.spot_otp_hash = None
    return await _settle_verified_payment(db, payment, current_user.id, gateway_event_id=f"otp_{payment.id}")

@router.post("/webhooks/payment")
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: str | None = Header(default=None),
    x_razorpay_event_id: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db)
):
    raw_body = await request.body()

    # Fail closed: reject missing or invalid signature unconditionally
    if not razorpay_gateway.verify_webhook_signature(raw_body, x_razorpay_signature):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Razorpay webhook signature."
        )

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except json.JSONDecodeError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Malformed webhook JSON payload.")

    event_type = payload.get("event")
    if event_type != "payment.captured":
        return {"status": "ignored_event_type", "event": event_type}

    entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
    order_id = entity.get("order_id")
    rzp_payment_id = entity.get("id")
    captured_amount_paise = entity.get("amount")
    captured_status = entity.get("status")

    if not order_id or captured_status != "captured":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid captured payment payload.")

    event_dedupe_id = x_razorpay_event_id or rzp_payment_id or order_id

    # Deduplicate by gateway_event_id before locking
    dup_event = (await db.execute(
        select(Payment).where(Payment.gateway_event_id == event_dedupe_id)
    )).scalar_one_or_none()
    if dup_event:
        return {"status": "idempotent_duplicate_ignored", "payment_id": dup_event.id}

    # Lock the payment row to serialize concurrent webhook deliveries
    payment = (await db.execute(
        select(Payment).where(Payment.gateway_ref == order_id).with_for_update()
    )).scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Matching payment intent not found.")

    if payment.status == "VERIFIED":
        return {"status": "idempotent_duplicate_ignored", "payment_id": payment.id}

    # Verify exact amount in paise matches stored Decimal amount
    expected_paise = int((payment.amount * Decimal("100")).to_integral_value())
    if captured_amount_paise is not None and int(captured_amount_paise) != expected_paise:
        await log_audit_event(
            db, payment.tenant_id, "RAZORPAY_WEBHOOK", "PAYMENT_AMOUNT_MISMATCH", "Payment", payment.id,
            {"expected_paise": expected_paise, "received_paise": captured_amount_paise}
        )
        await db.commit()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Captured amount does not match order amount.")

    return await _settle_verified_payment(db, payment, "RAZORPAY_WEBHOOK", gateway_event_id=event_dedupe_id)

async def _settle_verified_payment(
    db: AsyncSession,
    payment: Payment,
    actor_id: str,
    gateway_event_id: str
) -> dict:
    row = (await db.execute(
        select(RecoveryCase, LoanAccount, Borrower)
        .join(LoanAccount, RecoveryCase.loan_id == LoanAccount.id)
        .join(Borrower, LoanAccount.borrower_id == Borrower.id)
        .where(RecoveryCase.id == payment.case_id)
        .with_for_update()
    )).first()
    case, loan, borrower = row

    now = datetime.now(timezone.utc)
    payment.status = "VERIFIED"
    payment.verified_at = now
    payment.gateway_event_id = gateway_event_id

    # Exact Decimal deduction
    new_overdue = (Decimal(str(loan.overdue_amount)) - Decimal(str(payment.amount))).quantize(Decimal("0.01"))
    loan.overdue_amount = max(Decimal("0.00"), new_overdue)
    case.state = "RESOLVED" if loan.overdue_amount == Decimal("0.00") else "PARTIAL_PAID"
    case.version += 1

    active_ptps = (await db.execute(
        select(PromiseToPay).where(PromiseToPay.case_id == case.id, PromiseToPay.state == "ACTIVE").with_for_update()
    )).scalars().all()
    for ptp in active_ptps:
        ptp.state = "FULFILLED"

    _, qr_hash = generate_qr_signed_receipt(
        payment.id, payment.gateway_ref, loan.lender_loan_ref, borrower.full_name, Decimal(str(payment.amount)), now
    )
    payment.receipt_qr_hash = qr_hash

    await log_audit_event(
        db, payment.tenant_id, actor_id, "PAYMENT_VERIFIED_SETTLED", "Payment", payment.id,
        {
            "amount": str(payment.amount),
            "remaining_overdue": str(loan.overdue_amount),
            "case_state": case.state,
            "gateway_event_id": gateway_event_id,
            "qr_hash": qr_hash[:16]
        }
    )
    await db.commit()
    return {
        "status": "verified",
        "payment_id": payment.id,
        "case_state": case.state,
        "remaining_overdue": str(loan.overdue_amount),
        "receipt_url": f"/api/v1/payments/{payment.id}/receipt"
    }

@router.get("/payments/{payment_id}/receipt")
async def download_receipt(
    payment_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    payment = (await db.execute(
        select(Payment).where(Payment.id == payment_id, Payment.tenant_id == current_user.tenant_id)
    )).scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Receipt not found.")

    pdf_path = f"receipts/{payment_id}.pdf"
    if not os.path.exists(pdf_path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Receipt PDF file missing.")
    return FileResponse(pdf_path, media_type="application/pdf", filename=f"RecoverIQ_Receipt_{payment_id}.pdf")