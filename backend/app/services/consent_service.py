from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, desc
from app.models.consent import BorrowerConsent, CommunicationLog
from app.services.compliance import is_within_contact_window
from app.services.audit_logger import log_audit_event

async def record_borrower_consent(
    db: AsyncSession,
    tenant_id: str,
    borrower_id: str,
    channel: str,
    status: str,
    source: str,
    recorded_by: str,
    purpose: str = "COLLECTIONS_OUTREACH",
    policy_version: str = "DPDP-v1.0",
    evidence_ref: str | None = None,
) -> BorrowerConsent:
    now = datetime.now(timezone.utc)
    entry = BorrowerConsent(
        tenant_id=tenant_id,
        borrower_id=borrower_id,
        purpose=purpose,
        channel=channel.upper(),
        status=status.upper(),
        source=source,
        policy_version=policy_version,
        evidence_ref=evidence_ref,
        recorded_by=recorded_by,
        withdrawn_at=now if status.upper() == "WITHDRAWN" else None,
    )
    db.add(entry)
    await log_audit_event(
        db,
        tenant_id,
        recorded_by,
        f"BORROWER_CONSENT_{status.upper()}",
        "Borrower",
        borrower_id,
        {"channel": channel.upper(), "purpose": purpose, "source": source, "policy_version": policy_version},
    )
    return entry

async def verify_live_dispatch_policy(
    db: AsyncSession,
    tenant_id: str,
    borrower_id: str,
    case_state: str,
    channel: str,
    local_hour_24: int,
    daily_cap: int = 2,
) -> tuple[bool, str]:
    if case_state in {"DISPUTED", "HARDSHIP", "PAYMENT_PENDING", "RESOLVED", "CLOSED_EXTERNAL_LMS"}:
        return False, f"BLOCKED_CASE_STATE:{case_state}"

    latest_consent = (
        await db.execute(
            select(BorrowerConsent)
            .where(
                BorrowerConsent.tenant_id == tenant_id,
                BorrowerConsent.borrower_id == borrower_id,
                BorrowerConsent.channel == channel.upper(),
            )
            .order_by(desc(BorrowerConsent.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()

    if not latest_consent or latest_consent.status != "GRANTED":
        return False, f"BLOCKED_NO_ACTIVE_CONSENT:{channel.upper()}"

    if not is_within_contact_window(local_hour_24):
        return False, "BLOCKED_QUIET_HOURS"

    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    sent_today = (
        await db.execute(
            select(func.count(CommunicationLog.id)).where(
                CommunicationLog.tenant_id == tenant_id,
                CommunicationLog.borrower_id == borrower_id,
                CommunicationLog.status == "SENT",
                CommunicationLog.created_at >= today_start,
            )
        )
    ).scalar() or 0

    if sent_today >= daily_cap:
        return False, "BLOCKED_DAILY_FREQUENCY_CAP"

    return True, "PERMITTED"