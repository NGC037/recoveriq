from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, desc
from app.core.database import get_db
from app.core.security import get_current_user
from app.models.tenant import User
from app.models.loan import LoanAccount, Borrower
from app.models.case import RecoveryCase
from app.models.field import VisitLog, PromiseToPay, BorrowerNote
from app.models.finance import Payment
from app.models.audit import AuditEvent

router = APIRouter(tags=["Dashboards & Audit"])

@router.get("/dashboards/summary")
async def get_dashboard_summary(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    tid = current_user.tenant_id
    base_filter = [RecoveryCase.tenant_id == tid]
    if current_user.role == "AGENT":
        base_filter.append(RecoveryCase.assigned_agent_id == current_user.id)

    total_cases = (await db.execute(select(func.count(RecoveryCase.id)).where(*base_filter))).scalar() or 0
    resolved_cases = (await db.execute(
        select(func.count(RecoveryCase.id)).where(*base_filter, RecoveryCase.state == "RESOLVED")
    )).scalar() or 0
    active_ptps = (await db.execute(
        select(func.count(PromiseToPay.id)).where(PromiseToPay.tenant_id == tid, PromiseToPay.state == "ACTIVE")
    )).scalar() or 0
    verified_recovered = (await db.execute(
        select(func.coalesce(func.sum(Payment.amount), 0.0)).where(Payment.tenant_id == tid, Payment.status == "VERIFIED")
    )).scalar() or 0.0
    total_exposure = (await db.execute(
        select(func.coalesce(func.sum(LoanAccount.overdue_amount), 0.0)).where(LoanAccount.tenant_id == tid)
    )).scalar() or 0.0

    # DPD Bucket breakdown
    loans = (await db.execute(select(LoanAccount).where(LoanAccount.tenant_id == tid))).scalars().all()
    buckets = {"0-30": 0, "31-60": 0, "61-90": 0, "90+": 0}
    for ln in loans:
        if ln.dpd <= 30:
            buckets["0-30"] += 1
        elif ln.dpd <= 60:
            buckets["31-60"] += 1
        elif ln.dpd <= 90:
            buckets["61-90"] += 1
        else:
            buckets["90+"] += 1

    # Privacy-safe City Sentiment View (k-anonymity suppression if cohort < 3)
    notes_rows = (await db.execute(
        select(Borrower.city, BorrowerNote.sentiment_label, func.count(BorrowerNote.id))
        .join(RecoveryCase, BorrowerNote.case_id == RecoveryCase.id)
        .join(LoanAccount, RecoveryCase.loan_id == LoanAccount.id)
        .join(Borrower, LoanAccount.borrower_id == Borrower.id)
        .where(BorrowerNote.tenant_id == tid)
        .group_by(Borrower.city, BorrowerNote.sentiment_label)
    )).all()

    city_totals = {}
    for city, _, cnt in notes_rows:
        city_totals[city] = city_totals.get(city, 0) + cnt

    sentiment_aggregates = []
    for city, label, cnt in notes_rows:
        if city_totals[city] >= 3:  # k-anonymity cohort threshold
            sentiment_aggregates.append({"city": city, "sentiment": label, "count": cnt})

    return {
        "kpis": {
            "total_cases": total_cases,
            "resolved_cases": resolved_cases,
            "active_ptps": active_ptps,
            "verified_recovered_inr": round(verified_recovered, 2),
            "remaining_exposure_inr": round(total_exposure, 2)
        },
        "dpd_buckets": buckets,
        "city_sentiment": sentiment_aggregates
    }

@router.get("/audit")
async def get_audit_trail(
    limit: int = 40,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    stmt = (
        select(AuditEvent)
        .where(AuditEvent.tenant_id == current_user.tenant_id)
        .order_by(desc(AuditEvent.created_at))
        .limit(limit)
    )
    events = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": e.id,
            "actor_id": e.actor_id,
            "action": e.action,
            "entity_type": e.entity_type,
            "entity_id": e.entity_id,
            "payload": e.payload,
            "prev_hash": e.prev_hash[:12] + "...",
            "curr_hash": e.curr_hash[:12] + "...",
            "created_at": e.created_at.isoformat()
        }
        for e in events
    ]