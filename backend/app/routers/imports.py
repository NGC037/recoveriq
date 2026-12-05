import csv
import io
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, timezone
from typing import Literal
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from sqlalchemy.exc import IntegrityError
from app.core.database import get_db
from app.core.security import require_roles, get_current_user
from app.models.tenant import Tenant, User
from app.models.loan import Borrower, LoanAccount
from app.models.case import RecoveryCase, RiskAssessment, AgentAssignment
from app.models.field import PromiseToPay
from app.models.intake import ImportBatch, LmsReconciliationRecord
from app.services.risk_engine import calculate_risk_and_channel
from app.services.allocator import recommend_agents_for_case
from app.services.state_machine import transition_case_state
from app.services.audit_logger import log_audit_event

router = APIRouter(tags=["Case Intake & LMS Reconciliation"])

REQUIRED_CSV_COLUMNS = {
    "loan_account_id",
    "borrower_ref",
    "borrower_name",
    "phone",
    "emi_amount",
    "overdue_amount",
    "due_date",
    "dpd",
    "pin_code",
}


def _parse_strict_decimal(raw_val: str | None, field_name: str, allow_zero: bool = False) -> Decimal:
    cleaned = (raw_val or "").strip()
    if not cleaned:
        raise ValueError(f"Missing required monetary value for {field_name}")
    try:
        val = Decimal(cleaned).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise ValueError(f"Invalid decimal format for {field_name}: '{cleaned}'")
    if val.is_nan() or val.is_infinite():
        raise ValueError(f"Non-finite decimal value for {field_name}")
    if allow_zero and val < Decimal("0.00"):
        raise ValueError(f"{field_name} cannot be negative")
    if not allow_zero and val <= Decimal("0.00"):
        raise ValueError(f"{field_name} must be strictly positive")
    return val


class LmsDeltaItem(BaseModel):
    loan_account_id: str = Field(min_length=1, max_length=80)
    external_txn_ref: str = Field(min_length=3, max_length=120)
    amount_paid: Decimal = Field(gt=Decimal("0.00"), max_digits=14, decimal_places=2)
    channel: Literal["NACH", "BRANCH_CASH", "NEFT_RTGS", "LMS_ADJUSTMENT"] = "NACH"
    paid_at: datetime | None = None


class LmsDeltaBatchRequest(BaseModel):
    items: list[LmsDeltaItem] = Field(min_length=1, max_length=500)


@router.get("/imports/batches")
async def list_import_batches(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        await db.execute(
            select(ImportBatch)
            .where(ImportBatch.tenant_id == current_user.tenant_id)
            .order_by(desc(ImportBatch.created_at))
            .limit(50)
        )
    ).scalars().all()
    return [
        {
            "batch_id": b.id,
            "source_type": b.source_type,
            "source_filename": b.source_filename,
            "status": b.status,
            "total_rows": b.total_rows,
            "created": b.created_count,
            "updated": b.updated_count,
            "quarantined": b.quarantined_count,
            "quarantine_report": b.quarantine_report,
            "created_at": b.created_at.isoformat(),
        }
        for b in rows
    ]


@router.post("/imports/csv")
async def import_overdue_csv(
    file: UploadFile = File(...),
    auto_allocate: bool = Query(default=True),
    current_user: User = Depends(require_roles(["ADMIN", "L1_MANAGER", "L2_MANAGER"])),
    db: AsyncSession = Depends(get_db),
):
    raw_bytes = await file.read()
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="CSV file must be UTF-8 encoded")

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or not REQUIRED_CSV_COLUMNS.issubset(set(reader.fieldnames)):
        missing = sorted(REQUIRED_CSV_COLUMNS - set(reader.fieldnames or []))
        raise HTTPException(status_code=400, detail=f"Missing required CSV columns: {', '.join(missing)}")

    batch = ImportBatch(
        tenant_id=current_user.tenant_id,
        source_type="CSV_UPLOAD",
        source_filename=file.filename or "upload.csv",
        status="PROCESSING",
        initiated_by=current_user.id,
    )
    db.add(batch)
    await db.flush()

    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))
    ).scalar_one()

    created_count = 0
    updated_count = 0
    quarantined: list[dict] = []
    seen_loan_refs: set[str] = set()
    duplicates_in_file = 0
    total_rows = 0

    for row_num, row in enumerate(reader, start=2):
        total_rows += 1
        loan_ref = (row.get("loan_account_id") or "").strip()
        if loan_ref and loan_ref in seen_loan_refs:
            duplicates_in_file += 1
            continue
        if loan_ref:
            seen_loan_refs.add(loan_ref)

        row_created = False
        row_updated = False
        try:
            async with db.begin_nested():
                borrower_ref = (row.get("borrower_ref") or "").strip()
                borrower_name = (row.get("borrower_name") or "").strip()
                phone = (row.get("phone") or "").strip()
                pin_code = (row.get("pin_code") or "").strip()

                if not loan_ref or not borrower_ref or not borrower_name or not phone or not pin_code:
                    raise ValueError("Missing mandatory identifier or contact field")

                if len(pin_code) != 6 or not pin_code.isdigit():
                    raise ValueError(f"Invalid 6-digit Indian PIN code: '{pin_code}'")

                emi_amount = _parse_strict_decimal(row.get("emi_amount"), "emi_amount", allow_zero=False)
                overdue_amount = _parse_strict_decimal(row.get("overdue_amount"), "overdue_amount", allow_zero=False)
                due_date = date.fromisoformat((row.get("due_date") or "").strip())
                dpd = int((row.get("dpd") or "0").strip())
                if dpd < 0:
                    raise ValueError("DPD cannot be negative")

                missed_emis = int((row.get("missed_emi_count") or "1").strip())
                repayment_consistency = Decimal((row.get("repayment_consistency") or "0.50").strip())
                language = (row.get("language") or "hi").strip().lower() or "hi"
                city = (row.get("city") or "").strip() or None
                state = (row.get("state") or "").strip() or None
                branch_code = (row.get("branch_code") or "").strip() or current_user.branch_code
                email = (row.get("email") or "").strip() or None

                # 1. Upsert Borrower without blank-overwriting existing attributes
                b_stmt = select(Borrower).where(
                    Borrower.tenant_id == current_user.tenant_id,
                    Borrower.external_borrower_ref == borrower_ref,
                )
                borrower = (await db.execute(b_stmt)).scalar_one_or_none()
                if not borrower:
                    borrower = Borrower(
                        tenant_id=current_user.tenant_id,
                        external_borrower_ref=borrower_ref,
                        full_name=borrower_name,
                        phone=phone,
                        email=email,
                        preferred_language=language,
                        pin_code=pin_code,
                        city=city,
                        state=state,
                        branch_code=branch_code,
                    )
                    db.add(borrower)
                    await db.flush()
                else:
                    borrower.full_name = borrower_name
                    borrower.phone = phone
                    borrower.pin_code = pin_code
                    if email:
                        borrower.email = email
                    if city:
                        borrower.city = city
                    if state:
                        borrower.state = state
                    if branch_code:
                        borrower.branch_code = branch_code

                # 2. Upsert LoanAccount by (tenant_id, lender_loan_ref)
                l_stmt = select(LoanAccount).where(
                    LoanAccount.tenant_id == current_user.tenant_id,
                    LoanAccount.lender_loan_ref == loan_ref,
                )
                loan = (await db.execute(l_stmt)).scalar_one_or_none()
                if not loan:
                    loan = LoanAccount(
                        tenant_id=current_user.tenant_id,
                        borrower_id=borrower.id,
                        lender_loan_ref=loan_ref,
                        emi_amount=emi_amount,
                        overdue_amount=overdue_amount,
                        due_date=due_date,
                        dpd=dpd,
                        missed_emi_count=missed_emis,
                        repayment_consistency_score=float(repayment_consistency),
                    )
                    db.add(loan)
                    await db.flush()
                else:
                    loan.emi_amount = emi_amount
                    loan.overdue_amount = overdue_amount
                    loan.due_date = due_date
                    loan.dpd = dpd
                    loan.missed_emi_count = missed_emis

                # 3. Deduplicate active RecoveryCase for (tenant_id, loan_id)
                c_stmt = (
                    select(RecoveryCase)
                    .where(
                        RecoveryCase.tenant_id == current_user.tenant_id,
                        RecoveryCase.loan_id == loan.id,
                        RecoveryCase.state.notin_(["RESOLVED", "CLOSED_EXTERNAL_LMS"]),
                    )
                    .with_for_update()
                )
                case = (await db.execute(c_stmt)).scalar_one_or_none()
                is_new_case = False
                if not case:
                    case = RecoveryCase(
                        tenant_id=current_user.tenant_id,
                        loan_id=loan.id,
                        state="NEW",
                    )
                    db.add(case)
                    await db.flush()
                    is_new_case = True
                    row_created = True
                else:
                    row_updated = True

                # 4. Run Explainable Risk Engine & State Machine Transition
                risk_result = calculate_risk_and_channel(
                    loan,
                    borrower,
                    case,
                    tenant.policy_config,
                )
                case.priority_score = risk_result["score"]
                case.priority_band = risk_result["band"]
                case.data_confidence = risk_result["confidence"]
                case.recommended_channel = risk_result["recommended_channel"]

                if is_new_case:
                    await transition_case_state(
                        db,
                        case,
                        "SCORED",
                        actor_id=current_user.id,
                        reason=f"CSV_BATCH_SCORED:{batch.id}",
                        source="INTAKE",
                    )

                assessment = RiskAssessment(
                    tenant_id=current_user.tenant_id,
                    case_id=case.id,
                    score=risk_result["score"],
                    band=risk_result["band"],
                    confidence=risk_result["confidence"],
                    factor_breakdown=risk_result["factor_breakdown"],
                    reasons=risk_result["reasons"],
                )
                db.add(assessment)

                # 5. Geo-Workload Allocation if eligible & unassigned
                if (
                    auto_allocate
                    and risk_result["recommended_channel"] == "FIELD_WORK_QUEUE"
                    and not case.assigned_agent_id
                ):
                    candidates = await recommend_agents_for_case(db, current_user.tenant_id, borrower, loan, top_k=1)
                    if candidates:
                        top_agent = candidates[0]
                        case.assigned_agent_id = top_agent["agent_id"]
                        await transition_case_state(
                            db,
                            case,
                            "FIELD_ASSIGNED",
                            actor_id=current_user.id,
                            reason=f"AUTO_ALLOCATED:{top_agent['agent_id']}",
                            source="ALLOCATOR",
                        )
                        db.add(
                            AgentAssignment(
                                tenant_id=current_user.tenant_id,
                                case_id=case.id,
                                agent_id=top_agent["agent_id"],
                                assigned_by=current_user.id,
                                suitability_score=top_agent["suitability_score"],
                                override_reason="AUTO_ALLOCATION: " + "; ".join(top_agent["reasons"]),
                            )
                        )

            created_count += int(row_created)
            updated_count += int(row_updated)
        except Exception as exc:
            quarantined.append({"row": row_num, "loan_ref": row.get("loan_account_id"), "error": str(exc)})

    batch.total_rows = total_rows
    batch.created_count = created_count
    batch.updated_count = updated_count
    batch.quarantined_count = len(quarantined)
    batch.quarantine_report = quarantined
    batch.completed_at = datetime.now(timezone.utc)
    if total_rows > 0 and created_count == 0 and updated_count == 0:
        batch.status = "FAILED"
    elif quarantined:
        batch.status = "PARTIAL_WITH_QUARANTINE"
    else:
        batch.status = "COMPLETED"

    await log_audit_event(
        db=db,
        tenant_id=current_user.tenant_id,
        actor_id=current_user.id,
        action="CSV_PORTFOLIO_IMPORT",
        entity_type="ImportBatch",
        entity_id=batch.id,
        payload={
            "filename": batch.source_filename,
            "status": batch.status,
            "created": created_count,
            "updated": updated_count,
            "quarantined": len(quarantined),
        },
    )
    await db.commit()

    return {
        "batch_id": batch.id,
        "status": batch.status,
        "total_rows": total_rows,
        "created": created_count,
        "updated": updated_count,
        "quarantined": len(quarantined),
        "duplicates_in_file": duplicates_in_file,
        "rejected": quarantined,
        "quarantine_report": quarantined,
    }


@router.post("/imports/lms-delta")
async def reconcile_lms_delta_payments(
    body: LmsDeltaBatchRequest,
    current_user: User = Depends(require_roles(["ADMIN", "L1_MANAGER", "L2_MANAGER"])),
    db: AsyncSession = Depends(get_db),
):
    """
    Reconciles external LMS payments (branch cash counter, NACH auto-debit, NEFT/RTGS)
    idempotently by (tenant_id, external_txn_ref), deducts overdue balance, cancels active PTPs
    when satisfied, and closes fully paid cases via CLOSED_EXTERNAL_LMS.
    """
    reconciled = 0
    duplicates_ignored = 0
    not_found: list[str] = []

    for item in body.items:
        existing_txn = (
            await db.execute(
                select(LmsReconciliationRecord).where(
                    LmsReconciliationRecord.tenant_id == current_user.tenant_id,
                    LmsReconciliationRecord.external_txn_ref == item.external_txn_ref,
                )
            )
        ).scalar_one_or_none()
        if existing_txn:
            duplicates_ignored += 1
            continue

        loan = (
            await db.execute(
                select(LoanAccount)
                .where(
                    LoanAccount.tenant_id == current_user.tenant_id,
                    LoanAccount.lender_loan_ref == item.loan_account_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not loan:
            not_found.append(item.loan_account_id)
            continue

        case = (
            await db.execute(
                select(RecoveryCase)
                .where(
                    RecoveryCase.tenant_id == current_user.tenant_id,
                    RecoveryCase.loan_id == loan.id,
                    RecoveryCase.state.notin_(["RESOLVED", "CLOSED_EXTERNAL_LMS"]),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not case:
            not_found.append(item.loan_account_id)
            continue

        current_overdue = Decimal(str(loan.overdue_amount)).quantize(Decimal("0.01"))
        applied_amount = item.amount_paid.quantize(Decimal("0.01"))
        new_overdue = max(Decimal("0.00"), current_overdue - applied_amount)
        loan.overdue_amount = new_overdue

        # Cancel or fulfill active PTPs covered by the external LMS payment
        active_ptps = (
            await db.execute(
                select(PromiseToPay)
                .where(
                    PromiseToPay.tenant_id == current_user.tenant_id,
                    PromiseToPay.case_id == case.id,
                    PromiseToPay.state == "ACTIVE",
                )
                .with_for_update()
            )
        ).scalars().all()
        for ptp in active_ptps:
            if new_overdue == Decimal("0.00") or applied_amount >= Decimal(str(ptp.promised_amount)):
                ptp.state = "FULFILLED"

        if new_overdue == Decimal("0.00"):
            loan.dpd = 0
            await transition_case_state(
                db,
                case,
                "CLOSED_EXTERNAL_LMS",
                actor_id=current_user.id,
                reason=f"LMS_DELTA_FULL_SETTLEMENT:{item.external_txn_ref}",
                source="LMS_DELTA",
            )
        elif case.state not in {"DISPUTED", "HARDSHIP", "HUMAN_REVIEW"}:
            await transition_case_state(
                db,
                case,
                "PARTIAL_PAID",
                actor_id=current_user.id,
                reason=f"LMS_DELTA_PARTIAL:{item.external_txn_ref}",
                source="LMS_DELTA",
            )

        rec = LmsReconciliationRecord(
            tenant_id=current_user.tenant_id,
            loan_id=loan.id,
            case_id=case.id,
            external_txn_ref=item.external_txn_ref,
            channel=item.channel,
            amount_reconciled=str(applied_amount),
            reconciled_by=current_user.id,
        )
        db.add(rec)
        await log_audit_event(
            db,
            current_user.tenant_id,
            current_user.id,
            "LMS_DELTA_RECONCILED",
            "RecoveryCase",
            case.id,
            {
                "loan_ref": item.loan_account_id,
                "external_txn_ref": item.external_txn_ref,
                "channel": item.channel,
                "amount_reconciled": str(applied_amount),
                "remaining_overdue": str(new_overdue),
                "case_state": case.state,
            },
        )
        reconciled += 1

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Concurrent duplicate LMS transaction reference detected.")

    return {
        "reconciled": reconciled,
        "duplicates_ignored": duplicates_ignored,
        "not_found_loans": not_found,
    }