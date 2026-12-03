import json
import logging
from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from app.config import SLOT_HORIZON_DAYS
from app.poller import LOCAL_TZ
from app.redis_client import redis_client

logger = logging.getLogger(__name__)

router = APIRouter()


def handoff(reason: str) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"action": "handoff_to_staff", "reason": reason},
    )


@router.get("/slots")
async def list_slots(doctor_id: str, date: str):
    try:
        requested = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid date format, expected YYYY-MM-DD")

    today = datetime.now(LOCAL_TZ).date()
    if requested < today or requested >= today + timedelta(days=SLOT_HORIZON_DAYS):
        raise HTTPException(status_code=400, detail="date outside booking window")

    day = requested.isoformat()

    raw_doctor = await redis_client.get(f"doctor:{doctor_id}")
    if raw_doctor is None:
        logger.warning("doctor:%s missing from Redis", doctor_id)
        return handoff("doctor_directory_unavailable")
    doctor = json.loads(raw_doctor)
    if doctor.get("schedule_id") is None:
        raise HTTPException(status_code=404, detail="doctor has no schedule")

    raw_slots = await redis_client.get(f"slots:{doctor_id}:{day}")
    if raw_slots is None:
        logger.warning("slots:%s:%s missing from Redis", doctor_id, day)
        return handoff("schedule_unavailable")
    slots = json.loads(raw_slots)

    if slots:
        async with redis_client.pipeline(transaction=False) as pipe:
            for slot in slots:
                pipe.exists(f"hold:{slot['slot_id']}")
            held = await pipe.execute()
        slots = [slot for slot, is_held in zip(slots, held) if not is_held]

    logger.info("Slots doctor_id=%s date=%s returned %d slot(s)", doctor_id, day, len(slots))
    return {"doctor_id": doctor_id, "date": day, "slots": slots}
