import asyncio
import json
import logging
import signal
import time
from app.core.database import AsyncSessionLocal
from app.workers.queue import (
    QUEUE_KEY,
    DELAYED_KEY,
    DLQ_KEY,
    COMPLETED_SET,
    STATUS_HASH,
    get_redis_client,
)
from app.workers.tasks import (
    process_expired_ptps,
    process_expired_settlements,
    reconcile_delivery_receipt,
    process_voice_note_transcription,
)

logger = logging.getLogger("recoveriq.worker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

_STOP_EVENT = asyncio.Event()


async def _sweep_expired_ptps(db, payload: dict) -> dict:
    count = await process_expired_ptps(db, payload.get("tenant_id"))
    return {"expired_ptps": count}


async def _sweep_expired_settlements(db, payload: dict) -> dict:
    count = await process_expired_settlements(db, payload.get("tenant_id"))
    return {"expired_settlements": count}


async def _reconcile_delivery_receipt(db, payload: dict) -> dict:
    return await reconcile_delivery_receipt(db, payload)


TASK_HANDLERS = {
    "SWEEP_EXPIRED_PTPS": _sweep_expired_ptps,
    "SWEEP_EXPIRED_SETTLEMENTS": _sweep_expired_settlements,
    "RECONCILE_DELIVERY_RECEIPT": _reconcile_delivery_receipt,
    "TRANSCRIBE_VOICE_NOTE": process_voice_note_transcription,
}


async def execute_job_envelope(envelope: dict) -> dict:
    task_name = envelope["task_name"]
    payload = envelope.get("payload", {})
    handler = TASK_HANDLERS.get(task_name)
    if not handler:
        raise ValueError(f"Unknown background task: {task_name}")
    async with AsyncSessionLocal() as db:
        return await handler(db, payload)

async def process_one_job(redis_client, raw_job: str) -> str:
    envelope = json.loads(raw_job)
    job_id = envelope["job_id"]

    # Idempotency guard: skip already completed jobs
    if await redis_client.sismember(COMPLETED_SET, job_id):
        await redis_client.hset(STATUS_HASH, job_id, "DEDUPLICATED")
        return "DEDUPLICATED"

    try:
        await redis_client.hset(STATUS_HASH, job_id, "RUNNING")
        await execute_job_envelope(envelope)
        await redis_client.sadd(COMPLETED_SET, job_id)
        await redis_client.hset(STATUS_HASH, job_id, "COMPLETED")
        return "COMPLETED"
    except Exception as exc:
        attempts = int(envelope.get("attempts", 0)) + 1
        max_retries = int(envelope.get("max_retries", 3))
        envelope["attempts"] = attempts
        envelope["last_error"] = str(exc)

        if attempts >= max_retries:
            await redis_client.lpush(DLQ_KEY, json.dumps(envelope))
            await redis_client.hset(STATUS_HASH, job_id, "DEAD_LETTER")
            logger.error("Job %s moved to DLQ after %d attempts: %s", job_id, attempts, exc)
            return "DEAD_LETTER"

        backoff_seconds = 2 ** attempts
        run_at = time.time() + backoff_seconds
        await redis_client.zadd(DELAYED_KEY, {json.dumps(envelope): run_at})
        await redis_client.hset(STATUS_HASH, job_id, f"RETRY_SCHEDULED_IN_{backoff_seconds}S")
        logger.warning("Job %s failed (attempt %d/%d); retrying in %ds", job_id, attempts, max_retries, backoff_seconds)
        return "RETRY_SCHEDULED"

async def promote_due_delayed_jobs(redis_client) -> int:
    now = time.time()
    due_items = await redis_client.zrangebyscore(DELAYED_KEY, 0, now)
    for item in due_items:
        removed = await redis_client.zrem(DELAYED_KEY, item)
        if removed:
            await redis_client.lpush(QUEUE_KEY, item)
    return len(due_items)

async def run_worker_loop():
    redis_client = await get_redis_client()
    logger.info("RecoverIQ Redis worker consumer started.")
    last_sweep = 0.0

    try:
        while not _STOP_EVENT.is_set():
            await promote_due_delayed_jobs(redis_client)

            # Periodic 60-second sweep for expired PTPs & settlement offers
            if time.time() - last_sweep >= 60.0:
                async with AsyncSessionLocal() as db:
                    await process_expired_ptps(db)
                    await process_expired_settlements(db)
                last_sweep = time.time()

            item = await redis_client.brpop(QUEUE_KEY, timeout=2)
            if item:
                _, raw_job = item
                await process_one_job(redis_client, raw_job)
    finally:
        await redis_client.aclose()
        logger.info("RecoverIQ Redis worker consumer shut down cleanly.")

if __name__ == "__main__":
    loop = asyncio.new_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _STOP_EVENT.set)
        except NotImplementedError:
            pass
    loop.run_until_complete(run_worker_loop())