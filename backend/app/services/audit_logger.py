import hashlib
import json
from decimal import Decimal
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

    def serialize_value(value):
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, dict):
            return {key: serialize_value(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [serialize_value(item) for item in value]
        return value

    clean_payload = serialize_value(payload or {})
    canonical_timestamp = now.replace(tzinfo=None).isoformat()
    canonical_str = f"{prev_hash}|{tenant_id}|{actor_id}|{action}|{entity_type}|{entity_id}|{json.dumps(clean_payload, sort_keys=True)}|{canonical_timestamp}"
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