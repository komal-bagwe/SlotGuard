import json
import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.redis_client import redis_client

logger = logging.getLogger(__name__)

router = APIRouter()

NAME_PREFIXES = {"dr", "dr."}


def name_matches(doctor_name: str, query: str) -> bool:
    query = query.lower()
    words = [w.lower() for w in doctor_name.split() if w.lower() not in NAME_PREFIXES]
    return any(word.startswith(query) for word in words)


def specialty_matches(specialty: str | None, query: str) -> bool:
    if specialty is None:
        return False
    return query.lower() in specialty.lower()


@router.get("/doctors")
async def list_doctors(name: str | None = None, specialty: str | None = None):
    raw = await redis_client.get("doctors:all")
    if raw is None:
        logger.warning("doctors:all missing from Redis; directory unavailable")
        return JSONResponse(
            status_code=503,
            content={
                "action": "handoff_to_staff",
                "reason": "doctor_directory_unavailable",
            },
        )

    doctors = json.loads(raw)

    if name:
        doctors = [d for d in doctors if name_matches(d["name"], name)]
    if specialty:
        doctors = [d for d in doctors if specialty_matches(d["specialty"], specialty)]

    logger.info(
        "Doctor search name=%s specialty=%s returned %d doctor(s)",
        name or "all",
        specialty or "all",
        len(doctors),
    )
    return doctors
