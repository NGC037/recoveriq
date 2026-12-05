from datetime import datetime, timezone, timedelta
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, desc
from app.models.consent import BorrowerConsent, CommunicationLog
from app.models.case import RecoveryCase
from app.models.policy import CompliancePolicy
from app.services.audit_logger import log_audit_event

DEFAULT_QUIET_START_HOUR = 8
DEFAULT_QUIET_END_HOUR = 19
DEFAULT_DAILY_NUDGE_CAP = 2
BLOCKED_CASE_STATES = {"DISPUTED", "HARDSHIP", "HUMAN_REVIEW", "PAYMENT_PENDING", "RESOLVED", "CLOSED_EXTERNAL_LMS"}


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
    normalized_status = status.upper()
    entry = BorrowerConsent(
        tenant_id=tenant_id,
        borrower_id=borrower_id,
        purpose=purpose,
        channel=channel.upper(),
        status=normalized_status,
        source=source,
        policy_version=policy_version,
        evidence_ref=evidence_ref,
        recorded_by=recorded_by,
        withdrawn_at=datetime.now(timezone.utc) if normalized_status == "WITHDRAWN" else None,
    )
    db.add(entry)
    await log_audit_event(
        db,
        tenant_id,
        recorded_by,
        f"BORROWER_CONSENT_{normalized_status}",
        "Borrower",
        borrower_id,
        {
            "channel": channel.upper(),
            "purpose": purpose,
            "source": source,
            "policy_version": policy_version,
        },
    )
    return entry


async def verify_live_dispatch_policy(
    db: AsyncSession,
    tenant_id: str,
    borrower_id: str,
    case_id: str,
    channel: str,
    override_local_hour: int | None = None,
) -> tuple[bool, str]:
    policy = (
        await db.execute(select(CompliancePolicy).where(CompliancePolicy.tenant_id == tenant_id))
    ).scalar_one_or_none()

    start_hour = policy.contact_start_hour if policy else DEFAULT_QUIET_START_HOUR
    end_hour = policy.contact_end_hour if policy else DEFAULT_QUIET_END_HOUR
    daily_cap = policy.daily_nudge_cap if policy else DEFAULT_DAILY_NUDGE_CAP

    case = (
        await db.execute(
            select(RecoveryCase).where(RecoveryCase.id == case_id, RecoveryCase.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    if not case:
        return False, "CASE_NOT_FOUND"
    if case.state in BLOCKED_CASE_STATES:
        return False, f"CASE_STATE_BLOCKED:{case.state}"

    ist_now = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    local_hour = override_local_hour if override_local_hour is not None else ist_now.hour
    if local_hour < start_hour or local_hour >= end_hour:
        return False, f"QUIET_HOURS_VIOLATION:{local_hour}:00_OUTSIDE_{start_hour:02d}_TO_{end_hour:02d}"

    consent = (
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
    if not consent or consent.status != "GRANTED":
        return False, f"BLOCKED_NO_ACTIVE_CONSENT:{channel.upper()}"

    cutoff_24h = datetime.now(timezone.utc) - timedelta(hours=24)
    sent_count = (
        await db.execute(
            select(func.count(CommunicationLog.id)).where(
                CommunicationLog.tenant_id == tenant_id,
                CommunicationLog.borrower_id == borrower_id,
                CommunicationLog.status.in_(["SENT", "DELIVERED", "QUEUED"]),
                CommunicationLog.created_at >= cutoff_24h,
            )
        )
    ).scalar() or 0
    if sent_count >= daily_cap:
        return False, f"FREQUENCY_CAP_EXCEEDED:{sent_count}_OF_{daily_cap}_IN_24H"

    return True, "ALLOWED"