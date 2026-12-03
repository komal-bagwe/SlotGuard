import logging
import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.config import CALL_TTL_SECONDS
from app.redis_client import redis_client

logger = logging.getLogger(__name__)

router = APIRouter()


class HandoffError(Exception):
    """Raised to end a request with a 503 handoff_to_staff response."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


async def handoff_error_handler(request: Request, exc: HandoffError) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"action": "handoff_to_staff", "reason": exc.reason},
    )


async def require_caller(caller_id: str) -> None:
    # EXPIRE refreshes the TTL and returns False if the key does not exist.
    try:
        exists = await redis_client.expire(f"call:{caller_id}", CALL_TTL_SECONDS)
    except (RedisConnectionError, RedisTimeoutError) as exc:
        logger.error("Session store unavailable checking caller_id=%s: %s", caller_id, exc)
        raise HandoffError("session_store_unavailable")
    if not exists:
        logger.warning("Unknown caller_id=%s rejected", caller_id)
        raise HTTPException(status_code=401, detail="unknown caller; call start_call first")
    logger.info("Caller caller_id=%s verified, TTL refreshed", caller_id)


@router.post("/calls")
async def start_call():
    caller_id = "call-" + uuid.uuid4().hex[:8]
    await redis_client.set(f"call:{caller_id}", "1", ex=CALL_TTL_SECONDS)
    logger.info("Call started caller_id=%s (ttl %ds)", caller_id, CALL_TTL_SECONDS)
    return {"caller_id": caller_id}
