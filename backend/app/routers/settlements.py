from decimal import Decimal
from datetime import date, datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from app.core.database import get_db
from app.core.security import get_current_user, require_roles
from app.core.permissions import authorize_case_access
from app.models.tenant import User
from app.models.settlement import SettlementOffer
from app.models.policy import CompliancePolicy
from app.services.audit_logger import log_audit_event

router = APIRouter(tags=["Settlements & Waivers"])

MAX_L2_WAIVER_PCT = Decimal("25.00")
MAX_L1_WAIVER_PCT = Decimal("50.00")

class SettlementCreateRequest(BaseModel):
    case_id: str
    proposed_settlement_amount: Decimal = Field(gt=Decimal("0.00"), max_digits=14, decimal_places=2)
    valid_until: date
    request_reason: str = Field(min_length=5, max_length=1000)

class SettlementDecisionRequest(BaseModel):
    decision: str = Field(pattern="^(APPROVED|REJECTED)$")
    rejection_reason: str | None = Field(default=None, max_length=1000)

@router.get("/settlements")
async def list_settlements(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    rows = (
        await db.execute(
            select(SettlementOffer)
            .where(SettlementOffer.tenant_id == current_user.tenant_id)
            .order_by(desc(SettlementOffer.created_at))
        )
    ).scalars().all()
    return [
        {
            "id": s.id,
            "case_id": s.case_id,
            "original_overdue_amount": str(s.original_overdue_amount),
            "proposed_settlement_amount": str(s.proposed_settlement_amount),
            "waiver_amount": str(s.waiver_amount),
            "waiver_percentage": str(s.waiver_percentage),
            "valid_until": s.valid_until.isoformat(),
            "status": s.status,
            "request_reason": s.request_reason,
            "created_at": s.created_at.isoformat(),
        }
        for s in rows
    ]

@router.post("/settlements")
async def request_settlement_offer(
    body: SettlementCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    case, loan, _ = await authorize_case_access(db, body.case_id, current_user, require_write=True)

    if body.valid_until < date.today():
        raise HTTPException(status_code=400, detail="Settlement validity date cannot be in the past.")

    orig = Decimal(str(loan.overdue_amount)).quantize(Decimal("0.01"))
    if orig <= Decimal("0.00"):
        raise HTTPException(status_code=400, detail="Loan has zero overdue balance.")

    if body.proposed_settlement_amount >= orig:
        raise HTTPException(status_code=400, detail="Settlement amount must be less than current overdue balance.")

    waiver_amt = (orig - body.proposed_settlement_amount).quantize(Decimal("0.01"))
    waiver_pct = ((waiver_amt / orig) * Decimal("100")).quantize(Decimal("0.01"))

    if waiver_pct > MAX_L1_WAIVER_PCT:
        raise HTTPException(
            status_code=400,
            detail=f"Requested waiver ({waiver_pct}%) exceeds institutional maximum ({MAX_L1_WAIVER_PCT}%)."
        )

    offer = SettlementOffer(
        tenant_id=current_user.tenant_id,
        case_id=case.id,
        original_overdue_amount=orig,
        proposed_settlement_amount=body.proposed_settlement_amount,
        waiver_amount=waiver_amt,
        waiver_percentage=waiver_pct,
        valid_until=body.valid_until,
        status="PENDING_APPROVAL",
        requested_by=current_user.id,
        request_reason=body.request_reason,
    )
    db.add(offer)
    await db.flush()
    await log_audit_event(
        db, current_user.tenant_id, current_user.id, "SETTLEMENT_OFFER_REQUESTED", "SettlementOffer", offer.id,
        {"case_id": case.id, "waiver_pct": str(waiver_pct), "proposed_amount": str(body.proposed_settlement_amount)}
    )
    await db.commit()
    return {
        "settlement_id": offer.id,
        "status": offer.status,
        "waiver_percentage": str(offer.waiver_percentage),
        "waiver_amount": str(offer.waiver_amount),
    }

@router.post("/settlements/{settlement_id}/decide")
async def decide_settlement_offer(
    settlement_id: str,
    body: SettlementDecisionRequest,
    current_user: User = Depends(require_roles(["L2_MANAGER", "L1_MANAGER", "ADMIN"])),
    db: AsyncSession = Depends(get_db)
):
    offer = (
        await db.execute(
            select(SettlementOffer)
            .where(SettlementOffer.id == settlement_id, SettlementOffer.tenant_id == current_user.tenant_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not offer:
        raise HTTPException(status_code=404, detail="Settlement offer not found.")

    # Enforce tenant + branch authorization on the underlying case
    _, loan, _ = await authorize_case_access(db, offer.case_id, current_user, require_write=True, lock_row=True)
    policy = (
        await db.execute(
            select(CompliancePolicy).where(CompliancePolicy.tenant_id == current_user.tenant_id)
        )
    ).scalar_one_or_none()
    l2_limit = policy.l2_max_waiver_pct if policy else MAX_L2_WAIVER_PCT
    l1_limit = policy.l1_max_waiver_pct if policy else MAX_L1_WAIVER_PCT

    if offer.status != "PENDING_APPROVAL":
        raise HTTPException(status_code=400, detail=f"Settlement offer already finalized ({offer.status}).")

    # Reject expired offers deterministically
    if offer.valid_until < date.today():
        offer.status = "EXPIRED"
        await log_audit_event(
            db, current_user.tenant_id, current_user.id, "SETTLEMENT_EXPIRED", "SettlementOffer", offer.id,
            {"valid_until": offer.valid_until.isoformat()}
        )
        await db.commit()
        raise HTTPException(status_code=400, detail="Settlement offer has expired and cannot be approved.")

    # Re-validate against latest overdue balance before approving
    latest_overdue = Decimal(str(loan.overdue_amount)).quantize(Decimal("0.01"))
    if body.decision == "APPROVED" and offer.proposed_settlement_amount >= latest_overdue:
        raise HTTPException(
            status_code=400,
            detail=f"Proposed settlement ({offer.proposed_settlement_amount}) is no longer below latest overdue balance ({latest_overdue})."
        )

    if body.decision == "APPROVED":
        if current_user.role == "L2_MANAGER" and offer.waiver_percentage > l2_limit:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"L2_MANAGER approval limit is {l2_limit}%; escalate {offer.waiver_percentage}% waiver to L1_MANAGER."
            )
        if current_user.role == "L1_MANAGER" and offer.waiver_percentage > l1_limit:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"L1_MANAGER approval limit is {l1_limit}%; escalate {offer.waiver_percentage}% waiver to ADMIN."
            )

    if body.decision == "REJECTED":
        if not body.rejection_reason or len(body.rejection_reason.strip()) < 5:
            raise HTTPException(status_code=400, detail="A meaningful rejection reason (at least 5 characters) is required.")
        offer.rejection_reason = body.rejection_reason.strip()

    now = datetime.now(timezone.utc)
    offer.status = body.decision
    offer.approved_by = current_user.id
    offer.approved_at = now

    await log_audit_event(
        db, current_user.tenant_id, current_user.id, f"SETTLEMENT_{body.decision}", "SettlementOffer", offer.id,
        {
            "waiver_pct": str(offer.waiver_percentage),
            "approver_role": current_user.role,
            "rejection_reason": offer.rejection_reason,
        }
    )
    await db.commit()
    return {"settlement_id": offer.id, "status": offer.status, "approved_by": current_user.id}