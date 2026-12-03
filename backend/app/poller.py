import asyncio
import json
import logging
import time
from datetime import date, datetime, time as dt_time, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from app.config import (
    DOCTOR_POLL_SECONDS,
    HAPI_BASE_URL,
    SLOT_HORIZON_DAYS,
    SLOT_POLL_SECONDS,
)
from app.redis_client import redis_client

logger = logging.getLogger(__name__)

POLL_TIMEOUT = 10
CACHE_TTL = 900
SLOT_CACHE_TTL = 180
LOCAL_TZ = ZoneInfo("America/New_York")


def format_name(practitioner: dict) -> str:
    names = practitioner.get("name") or []
    if not names:
        return ""
    name = names[0]
    parts = [
        " ".join(name.get("prefix") or []),
        " ".join(name.get("given") or []),
        name.get("family") or "",
    ]
    return " ".join(part for part in parts if part)


def practitioner_id_from_schedule(schedule: dict) -> str | None:
    actors = schedule.get("actor") or []
    if not actors:
        return None
    reference = actors[0].get("reference") or ""
    if not reference.startswith("Practitioner/"):
        return None
    return reference.rsplit("/", 1)[-1]


def schedule_specialty(schedule: dict) -> str | None:
    specialties = schedule.get("specialty") or []
    if not specialties:
        return None
    return specialties[0].get("text")


async def poll_doctors() -> bool:
    url = f"{HAPI_BASE_URL}/Practitioner"
    params = {"_revinclude": "Schedule:actor", "_count": 100}
    started = time.perf_counter()

    try:
        async with httpx.AsyncClient(timeout=POLL_TIMEOUT) as client:
            response = await client.get(url, params=params)
        if response.status_code != 200:
            raise ValueError(f"HAPI returned status {response.status_code}")

        bundle = response.json()
        if not isinstance(bundle, dict) or bundle.get("resourceType") != "Bundle":
            raise ValueError("response is not a FHIR Bundle")
        entries = bundle.get("entry") or []
        if not isinstance(entries, list):
            raise ValueError("Bundle.entry is not a list")

        practitioners = []
        schedules_by_practitioner = {}
        for entry in entries:
            resource = entry["resource"]
            resource_type = resource["resourceType"]
            if resource_type == "Practitioner":
                practitioners.append(resource)
            elif resource_type == "Schedule":
                practitioner_id = practitioner_id_from_schedule(resource)
                if practitioner_id:
                    schedules_by_practitioner.setdefault(practitioner_id, resource)

        doctors = []
        for practitioner in practitioners:
            doctor_id = practitioner["id"]
            schedule = schedules_by_practitioner.get(doctor_id)
            doctors.append(
                {
                    "doctor_id": doctor_id,
                    "name": format_name(practitioner),
                    "specialty": schedule_specialty(schedule) if schedule else None,
                    "schedule_id": schedule["id"] if schedule else None,
                }
            )

        async with redis_client.pipeline(transaction=True) as pipe:
            pipe.set("doctors:all", json.dumps(doctors), ex=CACHE_TTL)
            for doctor in doctors:
                pipe.set(f"doctor:{doctor['doctor_id']}", json.dumps(doctor), ex=CACHE_TTL)
            pipe.set("doctors:last_poll_ok", datetime.now(timezone.utc).isoformat())
            await pipe.execute()

    except Exception as exc:
        logger.error("Doctor poll failed: %s", str(exc) or type(exc).__name__)
        return False

    with_schedule = sum(1 for d in doctors if d["schedule_id"] is not None)
    elapsed = time.perf_counter() - started
    logger.info(
        "Doctor poll ok: %d doctors, %d with schedules, took %.2fs",
        len(doctors),
        with_schedule,
        elapsed,
    )
    return True


async def poller_loop() -> None:
    try:
        while True:
            await asyncio.sleep(DOCTOR_POLL_SECONDS)
            logger.info("Doctor poll cycle starting")
            try:
                await poll_doctors()
            except Exception:
                logger.exception("Doctor poll cycle failed")
    except asyncio.CancelledError:
        logger.info("poller stopped")
        raise


def local_midnight(day: date) -> str:
    return datetime.combine(day, dt_time.min, tzinfo=LOCAL_TZ).isoformat()


def format_display(start: datetime) -> str:
    return start.astimezone(LOCAL_TZ).strftime("%I:%M %p").lstrip("0")


async def fetch_slots(
    client: httpx.AsyncClient, schedule_id: str, horizon: list[date]
) -> dict[str, list[dict]]:
    end_day = horizon[-1] + timedelta(days=1)
    params = [
        ("schedule", f"Schedule/{schedule_id}"),
        ("status", "free"),
        ("start", f"ge{local_midnight(horizon[0])}"),
        ("start", f"lt{local_midnight(end_day)}"),
        ("_count", "500"),
    ]
    response = await client.get(f"{HAPI_BASE_URL}/Slot", params=params)
    if response.status_code != 200:
        raise ValueError(f"HAPI returned status {response.status_code}")

    bundle = response.json()
    if not isinstance(bundle, dict) or bundle.get("resourceType") != "Bundle":
        raise ValueError("response is not a FHIR Bundle")
    entries = bundle.get("entry") or []
    if not isinstance(entries, list):
        raise ValueError("Bundle.entry is not a list")

    by_date: dict[str, list[tuple[datetime, dict]]] = {
        day.isoformat(): [] for day in horizon
    }
    for entry in entries:
        resource = entry["resource"]
        if resource["resourceType"] != "Slot":
            continue
        start = datetime.fromisoformat(resource["start"])
        local_date = start.astimezone(LOCAL_TZ).date().isoformat()
        if local_date not in by_date:
            continue
        by_date[local_date].append(
            (
                start,
                {
                    "slot_id": resource["id"],
                    "start": resource["start"],
                    "end": resource["end"],
                    "display": format_display(start),
                },
            )
        )

    return {
        day: [slot for _, slot in sorted(items, key=lambda item: item[0])]
        for day, items in by_date.items()
    }


async def poll_slots() -> bool:
    started = time.perf_counter()

    try:
        raw = await redis_client.get("doctors:all")
    except Exception as exc:
        logger.error("Slot poll failed reading doctors: %s", str(exc) or type(exc).__name__)
        return False
    if raw is None:
        logger.warning("doctors:all missing from Redis; skipping slot poll")
        return False

    try:
        doctors = json.loads(raw)
    except Exception as exc:
        logger.error("Slot poll failed parsing doctors: %s", str(exc) or type(exc).__name__)
        return False

    today = datetime.now(LOCAL_TZ).date()
    horizon = [today + timedelta(days=i) for i in range(SLOT_HORIZON_DAYS)]

    results: dict[str, dict[str, list[dict]]] = {}
    all_ok = True
    async with httpx.AsyncClient(timeout=POLL_TIMEOUT) as client:
        for doctor in doctors:
            schedule_id = doctor.get("schedule_id")
            if not schedule_id:
                continue
            doctor_id = doctor["doctor_id"]
            try:
                results[doctor_id] = await fetch_slots(client, schedule_id, horizon)
            except Exception as exc:
                all_ok = False
                logger.error(
                    "Slot poll failed for doctor %s (schedule %s): %s",
                    doctor_id,
                    schedule_id,
                    str(exc) or type(exc).__name__,
                )

    try:
        async with redis_client.pipeline(transaction=True) as pipe:
            for doctor_id, days in results.items():
                for day, slots in days.items():
                    pipe.set(f"slots:{doctor_id}:{day}", json.dumps(slots), ex=SLOT_CACHE_TTL)
            if all_ok:
                pipe.set("slots:last_poll_ok", datetime.now(timezone.utc).isoformat())
            await pipe.execute()
    except Exception as exc:
        logger.error("Slot poll failed writing to Redis: %s", str(exc) or type(exc).__name__)
        return False

    total_slots = sum(len(slots) for days in results.values() for slots in days.values())
    logger.info(
        "Slot poll %s: %d doctors processed, %d slots, took %.2fs",
        "ok" if all_ok else "partial",
        len(results),
        total_slots,
        time.perf_counter() - started,
    )
    return all_ok


async def slot_poller_loop() -> None:
    try:
        while True:
            await asyncio.sleep(SLOT_POLL_SECONDS)
            logger.info("Slot poll cycle starting")
            try:
                await poll_slots()
            except Exception:
                logger.exception("Slot poll cycle failed")
    except asyncio.CancelledError:
        logger.info("slot poller stopped")
        raise
