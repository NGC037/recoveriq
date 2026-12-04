import hashlib
import json
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, asc
from app.models.audit import AuditEvent

GENESIS_HASH = "0" * 64

async def verify_tenant_audit_chain(db: AsyncSession, tenant_id: str) -> dict:
    """
    Independently walks the tenant's audit ledger from genesis to latest event,
    recomputing every SHA-256 link to detect tampering, deletion, or out-of-order modification.
    """
    rows = (
        await db.execute(
            select(AuditEvent)
            .where(AuditEvent.tenant_id == tenant_id)
            .order_by(asc(AuditEvent.created_at), asc(AuditEvent.id))
        )
    ).scalars().all()

    expected_prev = GENESIS_HASH
    for idx, ev in enumerate(rows):
        if ev.prev_hash != expected_prev:
            return {
                "valid": False,
                "checked_events": idx + 1,
                "broken_event_id": ev.id,
                "reason": "PREV_HASH_LINK_MISMATCH",
            }

        created_at = ev.created_at
        if created_at.tzinfo is not None:
            created_at = created_at.replace(tzinfo=None)
        canonical_str = (
            f"{ev.prev_hash}|{ev.tenant_id}|{ev.actor_id}|{ev.action}|"
            f"{ev.entity_type}|{ev.entity_id}|"
            f"{json.dumps(ev.payload or {}, sort_keys=True, default=str)}|"
            f"{created_at.isoformat()}"
        )
        recomputed = hashlib.sha256(canonical_str.encode("utf-8")).hexdigest()
        if ev.curr_hash != recomputed:
            return {
                "valid": False,
                "checked_events": idx + 1,
                "broken_event_id": ev.id,
                "reason": "PAYLOAD_OR_CURR_HASH_TAMPERED",
            }

        expected_prev = ev.curr_hash

    return {
        "valid": True,
        "checked_events": len(rows),
        "head_hash": expected_prev,
    }