import hashlib
import json
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from app.models.audit import AuditEvent
from app.models.tenant import Tenant

GENESIS_HASH = "0" * 64

async def log_audit_event(
    db: AsyncSession,
    tenant_id: str,
    actor_id: str,
    action: str,
    entity_type: str,
    entity_id: str,
    payload: dict
) -> AuditEvent:
    # Serialize audit writes per tenant via row lock on Tenant (enforced in PostgreSQL)
    await db.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())

    stmt = (
        select(AuditEvent)
        .where(AuditEvent.tenant_id == tenant_id)
        .order_by(desc(AuditEvent.sequence_num))
        .limit(1)
    )
    last_event = (await db.execute(stmt)).scalar_one_or_none()
    prev_hash = last_event.curr_hash if last_event else GENESIS_HASH
    next_seq = (last_event.sequence_num + 1) if last_event else 1

    canonical = json.dumps(
        {
            "sequence_num": next_seq,
            "prev_hash": prev_hash,
            "tenant_id": tenant_id,
            "actor_id": actor_id,
            "action": action,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "payload": payload,
        },
        sort_keys=True,
        default=str,
    )
    curr_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    event = AuditEvent(
        tenant_id=tenant_id,
        sequence_num=next_seq,
        actor_id=actor_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        payload=payload,
        prev_hash=prev_hash,
        curr_hash=curr_hash,
    )
    db.add(event)
    await db.flush()
    return event