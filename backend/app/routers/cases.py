from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from app.core.database import get_db
from app.core.security import get_current_user, require_roles, mask_phone, mask_account
from app.models.tenant import User
from app.models.loan import Borrower, LoanAccount
from app.models.case import RecoveryCase, RiskAssessment, AgentAssignment
from app.services.allocator import is_agent_certified, recommend_agents_for_case
from app.services.audit_logger import log_audit_event
from app.services.state_machine import transition_case_state

router = APIRouter(prefix="/cases", tags=["Cases & Allocation"])

class ReassignRequest(BaseModel):
    agent_id: str
    override_reason: str

@router.get("")
async def list_cases(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    stmt = (
        select(RecoveryCase, LoanAccount, Borrower)
        .join(LoanAccount, RecoveryCase.loan_id == LoanAccount.id)
        .join(Borrower, LoanAccount.borrower_id == Borrower.id)
        .where(RecoveryCase.tenant_id == current_user.tenant_id)
        .order_by(desc(RecoveryCase.priority_score))
    )
    # Agents only see their own assigned cases
    if current_user.role == "AGENT":
        stmt = stmt.where(RecoveryCase.assigned_agent_id == current_user.id)

    rows = (await db.execute(stmt)).all()
    results = []
    for case, loan, borrower in rows:
        is_assigned_agent = (current_user.role == "AGENT" and case.assigned_agent_id == current_user.id)
        results.append({
            "case_id": case.id,
            "state": case.state,
            "priority_score": case.priority_score,
            "priority_band": case.priority_band,
            "data_confidence": case.data_confidence,
            "recommended_channel": case.recommended_channel,
            "assigned_agent_id": case.assigned_agent_id,
            "version": case.version,
            "loan": {
                "lender_loan_ref": loan.lender_loan_ref if is_assigned_agent else mask_account(loan.lender_loan_ref),
                "product_type": loan.product_type,
                "emi_amount": loan.emi_amount,
                "overdue_amount": loan.overdue_amount,
                "dpd": loan.dpd,
                "missed_emi_count": loan.missed_emi_count,
                "is_operational_default": loan.is_operational_default
            },
            "borrower": {
                "id": borrower.id,
                "full_name": borrower.full_name,
                "phone": (
                    borrower.phone
                    if is_assigned_agent and current_user.role != "EXECUTIVE"
                    else mask_phone(borrower.phone)
                ),
                "pin_code": borrower.pin_code,
                "city": borrower.city,
                "preferred_language": borrower.preferred_language
            }
        })
    return results

@router.get("/{case_id}")
async def get_case_detail(
    case_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    stmt = (
        select(RecoveryCase, LoanAccount, Borrower)
        .join(LoanAccount, RecoveryCase.loan_id == LoanAccount.id)
        .join(Borrower, LoanAccount.borrower_id == Borrower.id)
        .where(RecoveryCase.id == case_id, RecoveryCase.tenant_id == current_user.tenant_id)
    )
    row = (await db.execute(stmt)).first()
    if not row:
        raise HTTPException(status_code=404, detail="Case not found")

    case, loan, borrower = row
    if current_user.role == "AGENT" and case.assigned_agent_id != current_user.id:
        raise HTTPException(status_code=403, detail="Case not assigned to you")

    latest_risk = (await db.execute(
        select(RiskAssessment)
        .where(RiskAssessment.case_id == case.id)
        .order_by(desc(RiskAssessment.created_at))
        .limit(1)
    )).scalar_one_or_none()

    candidates = await recommend_agents_for_case(db, current_user.tenant_id, borrower, loan)

    return {
        "case": {
            "id": case.id,
            "state": case.state,
            "priority_score": case.priority_score,
            "priority_band": case.priority_band,
            "data_confidence": case.data_confidence,
            "recommended_channel": case.recommended_channel,
            "assigned_agent_id": case.assigned_agent_id,
            "version": case.version
        },
        "loan": {
            "lender_loan_ref": loan.lender_loan_ref,
            "emi_amount": loan.emi_amount,
            "overdue_amount": loan.overdue_amount,
            "dpd": loan.dpd,
            "missed_emi_count": loan.missed_emi_count,
            "is_operational_default": loan.is_operational_default
        },
        "borrower": {
            "id": borrower.id,
            "full_name": borrower.full_name,
            "phone": (
                mask_phone(borrower.phone)
                if current_user.role == "EXECUTIVE"
                else borrower.phone
            ),
            "pin_code": borrower.pin_code,
            "city": borrower.city,
            "state": borrower.state,
            "preferred_language": borrower.preferred_language,
            "consent_state": borrower.consent_state
        },
        "latest_risk_assessment": {
            "score": latest_risk.score,
            "band": latest_risk.band,
            "confidence": latest_risk.confidence,
            "factor_breakdown": latest_risk.factor_breakdown,
            "reasons": latest_risk.reasons,
            "rule_version": latest_risk.rule_version
        } if latest_risk else None,
        "recommended_agents": candidates
    }

@router.post("/{case_id}/reassign")
async def reassign_case(
    case_id: str,
    body: ReassignRequest,
    current_user: User = Depends(require_roles(["L2_MANAGER", "L1_MANAGER", "ADMIN"])),
    db: AsyncSession = Depends(get_db)
):
    if len(body.override_reason.strip()) < 5:
        raise HTTPException(status_code=400, detail="A clear override reason is mandatory for audit.")

    case_row = (await db.execute(
        select(RecoveryCase, Borrower)
        .join(LoanAccount, RecoveryCase.loan_id == LoanAccount.id)
        .join(Borrower, LoanAccount.borrower_id == Borrower.id)
        .where(RecoveryCase.id == case_id, RecoveryCase.tenant_id == current_user.tenant_id)
    )).first()
    if not case_row:
        raise HTTPException(status_code=404, detail="Case not found")
    case, borrower = case_row

    if (
        current_user.role == "L2_MANAGER"
        and current_user.branch_code
        and borrower.branch_code
        and borrower.branch_code != current_user.branch_code
    ):
        raise HTTPException(status_code=403, detail="Access denied: Case belongs to another branch.")

    agent = (await db.execute(
        select(User).where(User.id == body.agent_id, User.tenant_id == current_user.tenant_id, User.role == "AGENT")
    )).scalar_one_or_none()
    if not agent or agent.is_on_leave or not agent.is_active:
        raise HTTPException(status_code=400, detail="Target agent is ineligible or on leave.")
    if borrower.branch_code and agent.branch_code not in {borrower.branch_code, None}:
        raise HTTPException(status_code=400, detail="Target agent is not eligible for the case branch.")

    certified, certification_status = await is_agent_certified(db, current_user.tenant_id, agent.id)
    if not certified:
        raise HTTPException(
            status_code=400,
            detail=f"Target agent is not certified: {certification_status}.",
        )

    prev_agent = case.assigned_agent_id
    case.assigned_agent_id = agent.id
    version_before = case.version
    if case.state in {"NEW", "SCORED", "ALLOCATED"}:
        await transition_case_state(
            db, case, "FIELD_ASSIGNED", actor_id=current_user.id,
            reason=f"ASSIGNED_TO_AGENT:{agent.id}", source="ALLOCATION"
        )
    if case.version == version_before:
        case.version += 1

    db.add(AgentAssignment(
        tenant_id=current_user.tenant_id,
        case_id=case.id,
        agent_id=agent.id,
        assigned_by=current_user.id,
        override_reason=body.override_reason
    ))
    await log_audit_event(
        db, current_user.tenant_id, current_user.id,
        "MANAGER_CASE_REASSIGN", "RecoveryCase", case.id,
        {"previous_agent_id": prev_agent, "new_agent_id": agent.id, "reason": body.override_reason}
    )
    await db.commit()
    return {"status": "reassigned", "case_id": case.id, "assigned_agent_id": agent.id}