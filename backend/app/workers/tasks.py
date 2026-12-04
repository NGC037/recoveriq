from datetime import date
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.field import PromiseToPay
from app.models.case import RecoveryCase
from app.services.state_machine import transition_case_state
from app.services.audit_logger import log_audit_event

async def process_expired_ptps(db: AsyncSession, tenant_id: str) -> int:
    """Marks overdue active PTPs as BROKEN and transitions cases back to IN_PROGRESS for escalation."""
    today = date.today()
    stmt = select(PromiseToPay).where(
        PromiseToPay.tenant_id == tenant_id,
        PromiseToPay.state == "ACTIVE",
        PromiseToPay.promised_date < today,
    )
    expired_ptps = (await db.execute(stmt)).scalars().all()
    count = 0
    for ptp in expired_ptps:
        ptp.state = "BROKEN"
        case = (await db.execute(select(RecoveryCase).where(RecoveryCase.id == ptp.case_id))).scalar_one_or_none()
        if case and case.state == "PTP_ACTIVE":
            await transition_case_state(
                db, case, "IN_PROGRESS", actor_id="SYSTEM_WORKER", reason="PTP_EXPIRED_BROKEN", source="REDIS_SCHEDULER"
            )
        await log_audit_event(
            db, tenant_id, "SYSTEM_WORKER", "PTP_MARKED_BROKEN", "PromiseToPay", ptp.id,
            {"case_id": ptp.case_id, "promised_date": ptp.promised_date.isoformat()}
        )
        count += 1
    await db.commit()
    return count