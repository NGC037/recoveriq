import csv
import io
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from app.core.database import get_db
from app.core.security import get_current_user, require_roles, mask_phone, mask_account
from app.models.tenant import Tenant, User
from app.models.loan import Borrower, LoanAccount
from app.models.case import RecoveryCase, RiskAssessment, AgentAssignment
from app.services.allocator import recommend_agents_for_case
from app.services.audit_logger import log_audit_event
from app.services.risk_engine import calculate_risk_and_channel

router = APIRouter(prefix="/imports", tags=["Portfolio Imports"])

class ReassignRequest(BaseModel):
    agent_id: str
    override_reason: str


@router.post("/csv")
async def import_csv(
    auto_allocate: bool = True,
    file: UploadFile = File(...),
    current_user: User = Depends(require_roles(["L2_MANAGER", "L1_MANAGER", "EXECUTIVE", "ADMIN"])),
    db: AsyncSession = Depends(get_db),
):
    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="A CSV file is required")

    content = (await file.read()).decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(content))
    required = {
        "loan_account_id", "borrower_ref", "borrower_name", "phone",
        "emi_amount", "overdue_amount", "due_date", "dpd",
        "missed_emi_count", "pin_code", "city", "state", "language",
    }
    missing = required.difference(reader.fieldnames or [])
    if missing:
        raise HTTPException(status_code=400, detail=f"Missing CSV columns: {', '.join(sorted(missing))}")

    created = 0
    updated = 0
    duplicates = 0
    rejected = []
    seen_refs = set()

    for row_number, row in enumerate(reader, start=2):
        loan_ref = (row.get("loan_account_id") or "").strip()
        borrower_ref = (row.get("borrower_ref") or "").strip()
        try:
            if not loan_ref or not borrower_ref:
                raise ValueError("loan_account_id and borrower_ref are required")
            branch_code = (row.get("branch_code") or "").strip()
            if current_user.role == "L2_MANAGER":
                if branch_code and branch_code != current_user.branch_code:
                    raise ValueError("branch_code must match the importing manager's branch")
                branch_code = current_user.branch_code
            branch_code = branch_code or current_user.branch_code
            if loan_ref in seen_refs:
                duplicates += 1
                continue
            seen_refs.add(loan_ref)

            loan = (await db.execute(
                select(LoanAccount).where(
                    LoanAccount.tenant_id == current_user.tenant_id,
                    LoanAccount.lender_loan_ref == loan_ref,
                )
            )).scalar_one_or_none()

            if loan:
                borrower = await db.get(Borrower, loan.borrower_id)
                if borrower:
                    borrower.full_name = row["borrower_name"].strip()
                    borrower.phone = row["phone"].strip()
                    borrower.pin_code = row["pin_code"].strip()
                    borrower.city = row["city"].strip()
                    borrower.state = row["state"].strip()
                    borrower.preferred_language = row["language"].strip()
                loan.emi_amount = float(row["emi_amount"])
                loan.overdue_amount = float(row["overdue_amount"])
                loan.due_date = date.fromisoformat(row["due_date"])
                loan.dpd = int(row["dpd"])
                loan.missed_emi_count = int(row["missed_emi_count"])
                case = (await db.execute(
                    select(RecoveryCase).where(RecoveryCase.loan_id == loan.id)
                )).scalar_one_or_none()
                updated += 1
            else:
                borrower = (await db.execute(
                    select(Borrower).where(
                        Borrower.tenant_id == current_user.tenant_id,
                        Borrower.external_borrower_ref == borrower_ref,
                    )
                )).scalar_one_or_none()
                if not borrower:
                    borrower = Borrower(
                        tenant_id=current_user.tenant_id,
                        external_borrower_ref=borrower_ref,
                        full_name=row["borrower_name"].strip(),
                        phone=row["phone"].strip(),
                        pin_code=row["pin_code"].strip(),
                        branch_code=branch_code,
                        city=row["city"].strip(),
                        state=row["state"].strip(),
                        preferred_language=row["language"].strip(),
                    )
                    db.add(borrower)
                    await db.flush()

                loan = LoanAccount(
                    tenant_id=current_user.tenant_id,
                    borrower_id=borrower.id,
                    lender_loan_ref=loan_ref,
                    emi_amount=float(row["emi_amount"]),
                    overdue_amount=float(row["overdue_amount"]),
                    due_date=date.fromisoformat(row["due_date"]),
                    dpd=int(row["dpd"]),
                    missed_emi_count=int(row["missed_emi_count"]),
                )
                db.add(loan)
                await db.flush()

                case = RecoveryCase(tenant_id=current_user.tenant_id, loan_id=loan.id)
                db.add(case)
                await db.flush()
                created += 1

            tenant = await db.get(Tenant, current_user.tenant_id)
            evaluation = calculate_risk_and_channel(loan, borrower, case, tenant.policy_config if tenant else {})
            case.priority_score = evaluation["score"]
            case.priority_band = evaluation["band"]
            case.data_confidence = evaluation["confidence"]
            case.recommended_channel = evaluation["recommended_channel"]

            db.add(RiskAssessment(
                tenant_id=current_user.tenant_id,
                case_id=case.id,
                score=evaluation["score"],
                band=evaluation["band"],
                confidence=evaluation["confidence"],
                factor_breakdown=evaluation["factor_breakdown"],
                reasons=evaluation["reasons"],
            ))

            if auto_allocate and evaluation["recommended_channel"] == "FIELD_WORK_QUEUE":
                candidates = await recommend_agents_for_case(db, current_user.tenant_id, borrower, loan)
                if candidates:
                    case.assigned_agent_id = candidates[0]["agent_id"]
                    case.state = "ASSIGNED"
                    db.add(AgentAssignment(
                        tenant_id=current_user.tenant_id,
                        case_id=case.id,
                        agent_id=candidates[0]["agent_id"],
                        assigned_by=current_user.id,
                        suitability_score=candidates[0]["suitability_score"],
                    ))
        except Exception as exc:
            rejected.append({"row": row_number, "error": str(exc)})

    await db.commit()
    await log_audit_event(
        db, current_user.tenant_id, current_user.id,
        "PORTFOLIO_CSV_IMPORTED", "Tenant", current_user.tenant_id,
        {"created": created, "updated": updated, "duplicates": duplicates, "rejected": len(rejected)},
    )
    await db.commit()

    return {
        "total_rows": created + updated + duplicates + len(rejected),
        "created": created,
        "updated": updated,
        "duplicates_in_file": duplicates,
        "rejected": rejected,
    }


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
                "full_name": borrower.full_name,
                "phone": borrower.phone if is_assigned_agent else mask_phone(borrower.phone),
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
            "full_name": borrower.full_name,
            "phone": borrower.phone,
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

    case = (await db.execute(
        select(RecoveryCase).where(RecoveryCase.id == case_id, RecoveryCase.tenant_id == current_user.tenant_id)
    )).scalar_one_or_none()
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")

    agent = (await db.execute(
        select(User).where(User.id == body.agent_id, User.tenant_id == current_user.tenant_id, User.role == "AGENT")
    )).scalar_one_or_none()
    if not agent or agent.is_on_leave or not agent.is_active:
        raise HTTPException(status_code=400, detail="Target agent is ineligible or on leave.")

    prev_agent = case.assigned_agent_id
    case.assigned_agent_id = agent.id
    case.state = "ASSIGNED"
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