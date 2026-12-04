import hashlib
import json
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from app.models.audit import AuditEvent

GENESIS_HASH = "0" * 64

async def log_audit_event(
    db: AsyncSession,
    tenant_id: str,
    actor_id: str,
    action: str,
    entity_type: str,
    entity_id: str,
    payload: dict | None = None
) -> AuditEvent:
    # Fetch the latest audit event hash for this tenant to build the cryptographic chain
    stmt = (
        select(AuditEvent.curr_hash)
        .where(AuditEvent.tenant_id == tenant_id)
        .order_by(desc(AuditEvent.created_at))
        .limit(1)
    )
    result = await db.execute(stmt)
    prev_hash = result.scalar_one_or_none() or GENESIS_HASH

    now = datetime.now(timezone.utc)
    clean_payload = payload or {}
    canonical_str = f"{prev_hash}|{tenant_id}|{actor_id}|{action}|{entity_type}|{entity_id}|{json.dumps(clean_payload, sort_keys=True)}|{now.isoformat()}"
    curr_hash = hashlib.sha256(canonical_str.encode("utf-8")).hexdigest()

    event = AuditEvent(
        tenant_id=tenant_id,
        actor_id=actor_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        payload=clean_payload,
        prev_hash=prev_hash,
        curr_hash=curr_hash,
        created_at=now
    )
    db.add(event)
    await db.flush()
    return event