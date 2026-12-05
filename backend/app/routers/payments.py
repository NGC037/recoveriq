import uuid
import json
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Request, Header
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.core.config import settings
from app.core.database import get_db
from app.core.security import get_current_user
from app.core.permissions import authorize_case_access
from app.models.tenant import Tenant, User
from app.models.case import RecoveryCase
from app.models.loan import LoanAccount, Borrower
from app.models.finance import Payment
from app.integrations.razorpay import razorpay_gateway
from app.services.payment_svc import (
    generate_cryptographic_otp,
    hash_otp,
    verify_otp_hash,
    generate_receipt_hash,
)
from app.services.receipt_pdf import build_payment_receipt_pdf
from app.services.state_machine import transition_case_state
from app.services.audit_logger import log_audit_event

router = APIRouter(tags=["Payments & Reconciliation"])


class PaymentIntentRequest(BaseModel):
    case_id: str
    amount: Decimal = Field(gt=Decimal("0.00"), max_digits=14, decimal_places=2)
    mode: Literal["UPI", "RAZORPAY_LINK", "SPOT_CASH_OTP"]


class SpotCashConfirmRequest(BaseModel):
    payment_id: str
    otp: str = Field(min_length=6, max_length=6)


@router.post("/payments/intents")
async def create_payment_intent(
    body: PaymentIntentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    case, loan, _ = await authorize_case_access(db, body.case_id, current_user, require_write=True, lock_row=True)

    current_overdue = Decimal(str(loan.overdue_amount)).quantize(Decimal("0.01"))
    if body.amount > current_overdue:
        raise HTTPException(
            status_code=400,
            detail=f"Payment amount ({body.amount}) exceeds current overdue balance ({current_overdue}).",
        )

    otp_code = None
    otp_digest = None
    otp_expiry = None
    gateway_ref = f"cash_{uuid.uuid4().hex[:14]}"
    checkout_url = None

    if body.mode in {"UPI", "RAZORPAY_LINK"}:
        amount_paise = int((body.amount * 100).to_integral_value())
        rzp_order = razorpay_gateway.create_order(
            amount_paise=amount_paise,
            receipt=f"rcpt_{case.id[:12]}_{uuid.uuid4().hex[:6]}",
            notes={"tenant_id": current_user.tenant_id, "case_id": case.id},
        )
        gateway_ref = rzp_order["id"]
        checkout_url = f"https://rzp.io/i/{gateway_ref}"
    elif body.mode == "SPOT_CASH_OTP":
        otp_code = generate_cryptographic_otp()
        otp_digest = hash_otp(otp_code)
        otp_expiry = datetime.now(timezone.utc) + timedelta(seconds=settings.OTP_EXPIRY_SECONDS)

    payment = Payment(
        tenant_id=current_user.tenant_id,
        case_id=case.id,
        amount=body.amount,
        currency="INR",
        mode=body.mode,
        status="INTENT_CREATED",
        gateway_ref=gateway_ref,
        otp_hash=otp_digest,
        otp_expires_at=otp_expiry,
    )
    db.add(payment)
    await db.flush()
    await transition_case_state(
        db, case, "PAYMENT_PENDING", actor_id=current_user.id, reason=f"PAYMENT_INTENT:{body.mode}", source="PAYMENTS"
    )

    await log_audit_event(
        db,
        current_user.tenant_id,
        current_user.id,
        "PAYMENT_INTENT_CREATED",
        "Payment",
        payment.id,
        {"mode": body.mode, "amount": str(body.amount), "gateway_ref": gateway_ref},
    )
    await db.commit()

    resp = {
        "payment_id": payment.id,
        "gateway_ref": gateway_ref,
        "checkout_url": checkout_url,
        "status": payment.status,
    }
    if settings.APP_ENV != "production" and otp_code is not None:
        resp["sandbox_borrower_otp"] = otp_code
    return resp


@router.post("/payments/spot-cash/confirm")
async def confirm_spot_cash_otp(
    body: SpotCashConfirmRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(Payment)
        .where(Payment.id == body.payment_id, Payment.tenant_id == current_user.tenant_id)
        .with_for_update()
    )
    payment = (await db.execute(stmt)).scalar_one_or_none()
    if not payment or payment.mode != "SPOT_CASH_OTP":
        raise HTTPException(status_code=404, detail="Spot-cash payment intent not found")

    case, loan, _ = await authorize_case_access(db, payment.case_id, current_user, require_write=True, lock_row=True)

    if payment.status == "SETTLED":
        return {
            "status": "ALREADY_SETTLED",
            "payment_id": payment.id,
            "receipt_hash": payment.receipt_hash,
            "remaining_overdue": str(loan.overdue_amount),
        }

    if payment.status == "OTP_LOCKED":
        raise HTTPException(status_code=400, detail="Spot-cash OTP locked due to too many failed attempts.")

    now = datetime.now(timezone.utc)
    expires_at = payment.otp_expires_at
    if expires_at and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    if not expires_at or now > expires_at:
        payment.status = "OTP_EXPIRED"
        await db.commit()
        raise HTTPException(status_code=400, detail="Borrower OTP has expired. Generate a new payment intent.")

    if payment.otp_attempts >= settings.OTP_MAX_ATTEMPTS:
        payment.status = "OTP_LOCKED"
        await db.commit()
        raise HTTPException(status_code=400, detail="Maximum OTP attempts exceeded. Payment intent locked.")

    if not payment.otp_hash or not verify_otp_hash(body.otp, payment.otp_hash):
        payment.otp_attempts += 1
        if payment.otp_attempts >= settings.OTP_MAX_ATTEMPTS:
            payment.status = "OTP_LOCKED"
        await db.commit()
        raise HTTPException(
            status_code=400,
            detail=f"Invalid borrower OTP ({settings.OTP_MAX_ATTEMPTS - payment.otp_attempts} attempts remaining).",
        )

    payment.status = "SETTLED"
    payment.otp_hash = None
    payment.settled_at = now
    payment.receipt_hash = generate_receipt_hash(payment.id, case.id, payment.amount, payment.gateway_ref)

    current_overdue = Decimal(str(loan.overdue_amount)).quantize(Decimal("0.01"))
    new_overdue = max(Decimal("0.00"), current_overdue - Decimal(str(payment.amount)).quantize(Decimal("0.01")))
    loan.overdue_amount = new_overdue
    if new_overdue == Decimal("0.00"):
        loan.dpd = 0
        await transition_case_state(
            db, case, "RESOLVED", actor_id=current_user.id, reason="SPOT_CASH_FULL_SETTLEMENT", source="PAYMENTS"
        )
    else:
        await transition_case_state(
            db, case, "PARTIAL_PAID", actor_id=current_user.id, reason="SPOT_CASH_PARTIAL_SETTLEMENT", source="PAYMENTS"
        )

    await log_audit_event(
        db,
        current_user.tenant_id,
        current_user.id,
        "SPOT_CASH_SETTLED",
        "Payment",
        payment.id,
        {"amount": str(payment.amount), "remaining_overdue": str(new_overdue), "receipt_hash": payment.receipt_hash},
    )
    await db.commit()
    return {
        "status": "SETTLED",
        "receipt_hash": payment.receipt_hash,
        "remaining_overdue": str(new_overdue),
        "case_state": case.state,
    }


@router.post("/webhooks/payment")
async def payment_gateway_webhook(
    request: Request,
    x_razorpay_signature: str | None = Header(default=None, alias="X-Razorpay-Signature"),
    x_razorpay_event_id: str | None = Header(default=None, alias="X-Razorpay-Event-Id"),
    db: AsyncSession = Depends(get_db),
):
    raw_body = await request.body()

    if not x_razorpay_signature:
        raise HTTPException(status_code=401, detail="Missing X-Razorpay-Signature header")

    if not razorpay_gateway.verify_webhook_signature(raw_body, x_razorpay_signature):
        raise HTTPException(status_code=401, detail="Invalid Razorpay webhook HMAC signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Malformed webhook JSON payload")

    if not isinstance(payload, dict) or "event" not in payload:
        raise HTTPException(status_code=400, detail="Incomplete webhook envelope")

    event_type = payload.get("event")

    # Handle payment.refunded events idempotently
    if event_type == "payment.refunded":
        refund_entity = payload.get("payload", {}).get("refund", {}).get("entity")
        if not isinstance(refund_entity, dict):
            raise HTTPException(status_code=400, detail="Missing refund entity in webhook payload")

        refund_id = refund_entity.get("id")
        rzp_payment_id = refund_entity.get("payment_id")
        refund_paise = refund_entity.get("amount")
        currency = refund_entity.get("currency", "INR")

        if not refund_id or not rzp_payment_id or refund_paise is None:
            raise HTTPException(status_code=400, detail="Missing refund id, payment_id, or amount")

        if currency != "INR":
            raise HTTPException(status_code=400, detail=f"Unsupported refund currency: {currency}")

        dup_refund = (
            await db.execute(select(Payment).where(Payment.refund_id == refund_id))
        ).scalar_one_or_none()
        if dup_refund:
            return {"status": "idempotent_refund_duplicate_ignored", "payment_id": dup_refund.id}

        payment = (
            await db.execute(
                select(Payment).where(Payment.gateway_payment_id == rzp_payment_id).with_for_update()
            )
        ).scalar_one_or_none()
        if not payment:
            raise HTTPException(status_code=404, detail="Settled payment not found for refund payment_id")

        if payment.status == "REFUNDED":
            return {"status": "idempotent_refund_duplicate_ignored", "payment_id": payment.id}

        refund_inr = (Decimal(int(refund_paise)) / Decimal("100")).quantize(Decimal("0.01"))
        settled_inr = Decimal(str(payment.amount)).quantize(Decimal("0.01"))
        if refund_inr <= Decimal("0.00") or refund_inr > settled_inr:
            raise HTTPException(status_code=400, detail="Invalid refund amount relative to settled payment")

        case = (
            await db.execute(select(RecoveryCase).where(RecoveryCase.id == payment.case_id).with_for_update())
        ).scalar_one()
        loan = (
            await db.execute(select(LoanAccount).where(LoanAccount.id == case.loan_id).with_for_update())
        ).scalar_one()

        payment.refund_id = refund_id
        payment.refunded_amount = refund_inr
        payment.refunded_at = datetime.now(timezone.utc)
        payment.status = "REFUNDED" if refund_inr == settled_inr else "PARTIALLY_REFUNDED"

        restored_overdue = (Decimal(str(loan.overdue_amount)) + refund_inr).quantize(Decimal("0.01"))
        loan.overdue_amount = restored_overdue

        if case.state in {"RESOLVED", "PARTIAL_PAID"}:
            await transition_case_state(
                db,
                case,
                "IN_PROGRESS",
                actor_id="RAZORPAY_WEBHOOK",
                reason=f"PAYMENT_REFUNDED:{refund_id}",
                source="WEBHOOK",
            )

        await log_audit_event(
            db,
            payment.tenant_id,
            "RAZORPAY_WEBHOOK",
            "GATEWAY_PAYMENT_REFUNDED",
            "Payment",
            payment.id,
            {
                "refund_id": refund_id,
                "gateway_payment_id": rzp_payment_id,
                "refund_amount": str(refund_inr),
                "restored_overdue": str(restored_overdue),
                "case_state": case.state,
            },
        )
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            return {"status": "idempotent_refund_duplicate_ignored", "payment_id": payment.id}

        return {
            "status": payment.status,
            "payment_id": payment.id,
            "refund_id": refund_id,
            "restored_overdue": str(restored_overdue),
            "case_state": case.state,
        }

    if event_type != "payment.captured":
        return {"status": "ignored_event", "event": event_type}

    payment_entity = payload.get("payload", {}).get("payment", {}).get("entity")
    if not isinstance(payment_entity, dict):
        raise HTTPException(status_code=400, detail="Missing payment entity in webhook payload")

    order_id = payment_entity.get("order_id")
    rzp_payment_id = payment_entity.get("id")
    captured_status = payment_entity.get("status")
    currency = payment_entity.get("currency", "INR")
    amount_paise = payment_entity.get("amount")

    if not order_id or not rzp_payment_id or amount_paise is None:
        raise HTTPException(status_code=400, detail="Missing order_id, payment id, or amount in webhook entity")

    if captured_status != "captured":
        raise HTTPException(status_code=400, detail=f"Unexpected payment status: {captured_status}")

    if currency != "INR":
        raise HTTPException(status_code=400, detail=f"Unsupported payment currency: {currency}")

    effective_event_id = x_razorpay_event_id or f"pay_evt_{rzp_payment_id}"

    dup_stmt = select(Payment).where(
        (Payment.gateway_event_id == effective_event_id) | (Payment.gateway_payment_id == rzp_payment_id)
    )
    already_processed = (await db.execute(dup_stmt)).scalar_one_or_none()
    if already_processed:
        return {"status": "idempotent_duplicate_ignored", "payment_id": already_processed.id}

    stmt = select(Payment).where(Payment.gateway_ref == order_id).with_for_update()
    payment = (await db.execute(stmt)).scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="Unknown gateway order reference")

    if payment.status == "SETTLED":
        return {"status": "idempotent_duplicate_ignored", "payment_id": payment.id}

    expected_paise = int((Decimal(str(payment.amount)) * 100).to_integral_value())
    if int(amount_paise) != expected_paise:
        raise HTTPException(
            status_code=400,
            detail=f"Webhook amount mismatch: expected {expected_paise} paise, received {amount_paise} paise",
        )

    case = (
        await db.execute(select(RecoveryCase).where(RecoveryCase.id == payment.case_id).with_for_update())
    ).scalar_one()
    loan = (
        await db.execute(select(LoanAccount).where(LoanAccount.id == case.loan_id).with_for_update())
    ).scalar_one()

    now = datetime.now(timezone.utc)
    payment.status = "SETTLED"
    payment.gateway_event_id = effective_event_id
    payment.gateway_payment_id = rzp_payment_id
    payment.settled_at = now
    payment.receipt_hash = generate_receipt_hash(payment.id, case.id, payment.amount, order_id)

    current_overdue = Decimal(str(loan.overdue_amount)).quantize(Decimal("0.01"))
    new_overdue = max(Decimal("0.00"), current_overdue - Decimal(str(payment.amount)).quantize(Decimal("0.01")))
    loan.overdue_amount = new_overdue

    if new_overdue == Decimal("0.00"):
        loan.dpd = 0
        await transition_case_state(
            db, case, "RESOLVED", actor_id="RAZORPAY_WEBHOOK", reason="GATEWAY_FULL_SETTLEMENT", source="WEBHOOK"
        )
    else:
        await transition_case_state(
            db, case, "PARTIAL_PAID", actor_id="RAZORPAY_WEBHOOK", reason="GATEWAY_PARTIAL_SETTLEMENT", source="WEBHOOK"
        )

    await log_audit_event(
        db,
        payment.tenant_id,
        "RAZORPAY_WEBHOOK",
        "GATEWAY_PAYMENT_SETTLED",
        "Payment",
        payment.id,
        {
            "gateway_order_id": order_id,
            "gateway_payment_id": rzp_payment_id,
            "gateway_event_id": effective_event_id,
            "amount": str(payment.amount),
            "remaining_overdue": str(new_overdue),
            "receipt_hash": payment.receipt_hash,
        },
    )

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return {"status": "idempotent_duplicate_ignored", "payment_id": payment.id}

    return {
        "status": "SETTLED",
        "payment_id": payment.id,
        "remaining_overdue": str(new_overdue),
        "case_state": case.state,
        "receipt_hash": payment.receipt_hash,
    }


@router.get("/payments/{payment_id}/receipt")
async def get_payment_receipt(
    payment_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Payment).where(Payment.id == payment_id, Payment.tenant_id == current_user.tenant_id)
    payment = (await db.execute(stmt)).scalar_one_or_none()
    if not payment or payment.status not in {"SETTLED", "REFUNDED", "PARTIALLY_REFUNDED"}:
        raise HTTPException(status_code=404, detail="Settled receipt not found")

    await authorize_case_access(db, payment.case_id, current_user, require_write=False)

    return {
        "receipt_id": payment.id,
        "case_id": payment.case_id,
        "amount_inr": str(payment.amount),
        "status": payment.status,
        "mode": payment.mode,
        "gateway_ref": payment.gateway_ref,
        "gateway_payment_id": payment.gateway_payment_id,
        "settled_at": payment.settled_at.isoformat() if payment.settled_at else None,
        "verification_sha256": payment.receipt_hash,
        "pdf_download_url": f"/api/v1/payments/{payment.id}/receipt.pdf",
    }


@router.get("/payments/{payment_id}/receipt.pdf")
async def download_payment_receipt_pdf(
    payment_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Payment).where(Payment.id == payment_id, Payment.tenant_id == current_user.tenant_id)
    payment = (await db.execute(stmt)).scalar_one_or_none()
    if not payment or payment.status not in {"SETTLED", "REFUNDED", "PARTIALLY_REFUNDED"}:
        raise HTTPException(status_code=404, detail="Settled receipt not found")

    case, loan, borrower = await authorize_case_access(db, payment.case_id, current_user, require_write=False)
    tenant = (await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))).scalar_one()

    pdf_bytes = build_payment_receipt_pdf(
        receipt_id=payment.id,
        institution_name=tenant.institution_name,
        case_id=case.id,
        loan_ref=loan.lender_loan_ref,
        borrower_name=borrower.full_name,
        amount_inr=payment.amount,
        mode=payment.mode,
        gateway_ref=payment.gateway_ref,
        gateway_payment_id=payment.gateway_payment_id,
        settled_at_iso=payment.settled_at.isoformat() if payment.settled_at else "",
        verification_sha256=payment.receipt_hash or "",
    )

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="recoveriq_receipt_{payment.id[:8]}.pdf"'},
    )