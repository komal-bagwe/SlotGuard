import datetime
import json
import logging
import uuid

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from redis.exceptions import WatchError

from app.config import HOLD_SECONDS
from app.redis_client import redis_client
from app.routes.calls import require_caller

logger = logging.getLogger(__name__)

router = APIRouter()

# KEYS[1] = hold:{slot_id}, KEYS[2] = hold_token:{slot_id}, KEYS[3] = caller_hold:{caller_id}
# ARGV[1] = caller_id, ARGV[2] = slot_id
# Deletes the hold and its token only if this caller owns the hold; clears the
# caller's pointer if it points at this slot. Returns 1 if the hold was released.
RELEASE_SCRIPT = redis_client.register_script(
    """
    local released = 0
    if redis.call('GET', KEYS[1]) == ARGV[1] then
        redis.call('DEL', KEYS[1], KEYS[2])
        released = 1
    end
    if redis.call('GET', KEYS[3]) == ARGV[2] then
        redis.call('DEL', KEYS[3])
    end
    return released
    """
)


class HoldRequest(BaseModel):
    slot_id: str
    doctor_id: str
    date: datetime.date
    caller_id: str


async def release_hold(slot_id: str, caller_id: str) -> bool:
    result = await RELEASE_SCRIPT(
        keys=[f"hold:{slot_id}", f"hold_token:{slot_id}", f"caller_hold:{caller_id}"],
        args=[caller_id, slot_id],
    )
    return result == 1


async def claim_hold(slot_id: str, caller_id: str) -> tuple[str, str | None]:
    """Atomically claim or refresh the hold and its token.

    Returns (outcome, token): outcome is "held", "refreshed" or "conflict".
    """
    hold_key = f"hold:{slot_id}"
    token_key = f"hold_token:{slot_id}"
    async with redis_client.pipeline(transaction=True) as pipe:
        while True:
            try:
                # WATCH makes EXEC fail if another caller touches these keys first.
                await pipe.watch(hold_key, token_key)
                holder = await pipe.get(hold_key)
                existing_token = await pipe.get(token_key)

                if holder is None:
                    outcome = "held"
                    token = f"{caller_id}-{slot_id}-{uuid.uuid4().hex[:8]}"
                elif holder == caller_id:
                    outcome = "refreshed"
                    token = existing_token or f"{caller_id}-{slot_id}-{uuid.uuid4().hex[:8]}"
                else:
                    await pipe.reset()
                    return "conflict", None

                pipe.multi()
                pipe.set(hold_key, caller_id, ex=HOLD_SECONDS)
                pipe.set(token_key, token, ex=HOLD_SECONDS)
                pipe.set(f"caller_hold:{caller_id}", slot_id, ex=HOLD_SECONDS)
                await pipe.execute()
                return outcome, token
            except WatchError:
                logger.info("Hold slot_id=%s changed during claim; re-checking", slot_id)
                continue


@router.post("/holds")
async def create_hold(body: HoldRequest):
    slot_id = body.slot_id
    caller_id = body.caller_id
    day = body.date.isoformat()

    await require_caller(caller_id)

    raw_slots = await redis_client.get(f"slots:{body.doctor_id}:{day}")
    if raw_slots is None:
        logger.warning("slots:%s:%s missing from Redis", body.doctor_id, day)
        return JSONResponse(
            status_code=503,
            content={"action": "handoff_to_staff", "reason": "schedule_unavailable"},
        )
    if not any(slot["slot_id"] == slot_id for slot in json.loads(raw_slots)):
        logger.info("Hold caller_id=%s slot_id=%s not in available slots", caller_id, slot_id)
        return JSONResponse(status_code=404, content={"detail": "slot not available"})

    previous_slot = await redis_client.get(f"caller_hold:{caller_id}")
    if previous_slot and previous_slot != slot_id:
        released = await release_hold(previous_slot, caller_id)
        logger.info(
            "Hold caller_id=%s slot_id=%s released previous (released=%s)",
            caller_id,
            previous_slot,
            released,
        )

    outcome, token = await claim_hold(slot_id, caller_id)
    logger.info("Hold caller_id=%s slot_id=%s %s", caller_id, slot_id, outcome)

    if outcome == "conflict":
        return JSONResponse(
            status_code=409,
            content={"detail": "slot just taken", "slot_id": slot_id},
        )
    return {"slot_id": slot_id, "hold_token": token, "expires_in": HOLD_SECONDS}


@router.delete("/holds/{slot_id}")
async def delete_hold(slot_id: str, caller_id: str):
    await require_caller(caller_id)
    released = await release_hold(slot_id, caller_id)
    logger.info("Release caller_id=%s slot_id=%s released=%s", caller_id, slot_id, released)
    return {"released": released}
