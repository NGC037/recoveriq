from decimal import Decimal
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, desc, distinct
from app.core.database import get_db
from app.core.security import get_current_user
from app.models.tenant import User
from app.models.loan import LoanAccount, Borrower
from app.models.case import RecoveryCase
from app.models.field import VisitLog, PromiseToPay, BorrowerNote
from app.models.finance import Payment
from app.models.audit import AuditEvent

router = APIRouter(tags=["Dashboards & Audit"])
MIN_COHORT_DISTINCT_BORROWERS = 5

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


@router.get("/dashboards/sentiment-cohorts")
async def get_privacy_safe_sentiment_cohorts(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(
            Borrower.state,
            Borrower.city,
            BorrowerNote.sentiment_label,
            func.count(distinct(Borrower.id)).label("distinct_borrowers"),
            func.count(BorrowerNote.id).label("note_count"),
        )
        .join(RecoveryCase, RecoveryCase.id == BorrowerNote.case_id)
        .join(LoanAccount, LoanAccount.id == RecoveryCase.loan_id)
        .join(Borrower, Borrower.id == LoanAccount.borrower_id)
        .where(BorrowerNote.tenant_id == current_user.tenant_id)
        .group_by(Borrower.state, Borrower.city, BorrowerNote.sentiment_label)
    )
    rows = (await db.execute(stmt)).all()

    grouped: dict[tuple[str | None, str | None], list[tuple[str | None, int, int]]] = {}
    for state, city, sentiment, distinct_borrowers, note_count in rows:
        location = (state, city)
        grouped.setdefault(location, []).append(
            (sentiment, distinct_borrowers or 0, note_count or 0)
        )

    cohorts = []
    for (state, city), groups in grouped.items():
        if any(count < MIN_COHORT_DISTINCT_BORROWERS for _, count, _ in groups):
            cohorts.append({
                "state": state or "UNKNOWN",
                "city": city or "UNKNOWN",
                "status": "SUPPRESSED_SMALL_COHORT",
                "min_k_threshold": MIN_COHORT_DISTINCT_BORROWERS,
            })
            continue
        cohorts.extend(
            {
                "state": state or "UNKNOWN",
                "city": city or "UNKNOWN",
                "sentiment": sentiment,
                "distinct_borrowers": distinct_borrowers,
                "note_count": note_count,
                "status": "VISIBLE",
            }
            for sentiment, distinct_borrowers, note_count in groups
        )

    return {
        "min_k_threshold": MIN_COHORT_DISTINCT_BORROWERS,
        "cohorts": cohorts,
    }


@router.get("/dashboards/learning-loop")
async def get_learning_loop_outcomes(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    cases = (
        await db.execute(
            select(RecoveryCase, LoanAccount)
            .join(LoanAccount, LoanAccount.id == RecoveryCase.loan_id)
            .where(RecoveryCase.tenant_id == current_user.tenant_id)
        )
    ).all()

    bands: dict[str, dict[str, object]] = {
        "HIGH": {"total_cases": 0, "resolved_cases": 0, "total_overdue_inr": Decimal("0.00")},
        "MEDIUM": {"total_cases": 0, "resolved_cases": 0, "total_overdue_inr": Decimal("0.00")},
        "LOW": {"total_cases": 0, "resolved_cases": 0, "total_overdue_inr": Decimal("0.00")},
    }
    for case, loan in cases:
        band = case.priority_band if case.priority_band in bands else "MEDIUM"
        bands[band]["total_cases"] = int(bands[band]["total_cases"]) + 1
        if case.state in {"RESOLVED", "CLOSED_EXTERNAL_LMS"}:
            bands[band]["resolved_cases"] = int(bands[band]["resolved_cases"]) + 1
        bands[band]["total_overdue_inr"] = (
            Decimal(str(bands[band]["total_overdue_inr"]))
            + Decimal(str(loan.overdue_amount))
        )

    summary = []
    for band_name, stats in bands.items():
        total = int(stats["total_cases"])
        resolved = int(stats["resolved_cases"])
        rate = round((resolved / total) * 100, 2) if total > 0 else 0.0
        remaining_overdue = Decimal(str(stats["total_overdue_inr"]))
        summary.append({
            "risk_band": band_name,
            "total_cases": total,
            "resolved_cases": resolved,
            "resolution_rate_pct": rate,
            "remaining_overdue_inr": str(remaining_overdue.quantize(Decimal("0.01"))),
        })
    return {"bands": summary}