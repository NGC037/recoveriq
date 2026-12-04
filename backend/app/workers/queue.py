import json
import uuid
from datetime import datetime, timezone
import redis.asyncio as aioredis
from app.core.config import settings

QUEUE_KEY = "recoveriq:tasks:pending"
DLQ_KEY = "recoveriq:tasks:dead_letter"

async def enqueue_background_task(task_name: str, payload: dict) -> str:
    """Pushes a JSON job envelope onto Redis list; degrades gracefully if Redis is offline in dev."""
    job_id = str(uuid.uuid4())
    envelope = json.dumps({
        "job_id": job_id,
        "task_name": task_name,
        "payload": payload,
        "enqueued_at": datetime.now(timezone.utc).isoformat(),
        "attempts": 0,
    })
    try:
        client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
        await client.lpush(QUEUE_KEY, envelope)
        await client.aclose()
        return job_id
    except Exception:
        return f"inline_fallback_{job_id}"