import hashlib
import json
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, asc
from app.models.audit import AuditEvent

GENESIS_HASH = "0" * 64

async def verify_tenant_audit_chain(db: AsyncSession, tenant_id: str) -> dict:
    rows = (
        await db.execute(
            select(AuditEvent)
            .where(AuditEvent.tenant_id == tenant_id)
            .order_by(asc(AuditEvent.sequence_num), asc(AuditEvent.id))
        )
    ).scalars().all()

    expected_prev = GENESIS_HASH
    expected_seq = 1
    for idx, ev in enumerate(rows):
        if ev.sequence_num != expected_seq:
            return {
                "valid": False,
                "checked_events": idx + 1,
                "broken_event_id": ev.id,
                "reason": f"SEQUENCE_GAP_OR_DELETION:expected_{expected_seq}_got_{ev.sequence_num}",
            }

        if ev.prev_hash != expected_prev:
            return {
                "valid": False,
                "checked_events": idx + 1,
                "broken_event_id": ev.id,
                "reason": "PREV_HASH_LINK_MISMATCH",
            }

        canonical = json.dumps(
            {
                "sequence_num": ev.sequence_num,
                "prev_hash": ev.prev_hash,
                "tenant_id": ev.tenant_id,
                "actor_id": ev.actor_id,
                "action": ev.action,
                "entity_type": ev.entity_type,
                "entity_id": ev.entity_id,
                "payload": ev.payload or {},
            },
            sort_keys=True,
            default=str,
        )
        recomputed = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        if ev.curr_hash != recomputed:
            return {
                "valid": False,
                "checked_events": idx + 1,
                "broken_event_id": ev.id,
                "reason": "PAYLOAD_OR_CURR_HASH_TAMPERED",
            }

        expected_prev = ev.curr_hash
        expected_seq += 1

    return {
        "valid": True,
        "checked_events": len(rows),
        "head_sequence": expected_seq - 1,
        "head_hash": expected_prev,
    }