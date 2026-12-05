import json
import uuid
from datetime import datetime, timezone
from fastapi import HTTPException
import redis.asyncio as aioredis
from app.core.config import settings

QUEUE_KEY = "recoveriq:tasks:pending"
DELAYED_KEY = "recoveriq:tasks:delayed"
DLQ_KEY = "recoveriq:tasks:dead_letter"
COMPLETED_SET = "recoveriq:tasks:completed"
STATUS_HASH = "recoveriq:tasks:status"

async def get_redis_client():
    return aioredis.from_url(settings.REDIS_URL, decode_responses=True)

async def enqueue_background_task(
    task_name: str,
    payload: dict,
    max_retries: int = 3,
    idempotency_key: str | None = None,
) -> str:
    job_id = idempotency_key or str(uuid.uuid4())
    envelope = json.dumps({
        "job_id": job_id,
        "task_name": task_name,
        "payload": payload,
        "enqueued_at": datetime.now(timezone.utc).isoformat(),
        "attempts": 0,
        "max_retries": max_retries,
    })
    try:
        client = await get_redis_client()
        await client.hset(STATUS_HASH, job_id, "QUEUED")
        await client.lpush(QUEUE_KEY, envelope)
        await client.aclose()
        return job_id
    except Exception as exc:
        if settings.APP_ENV == "production":
            raise HTTPException(
                status_code=503,
                detail=f"Background task queue unavailable in production: {exc}",
            )
        return f"dev_unqueued_{job_id}"