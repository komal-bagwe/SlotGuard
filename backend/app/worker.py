import asyncio
import logging
import random
import time

import httpx

from app.config import HAPI_BASE_URL, MAX_ATTEMPTS
from app.db import get_connection
from app.redis_client import redis_client

logger = logging.getLogger(__name__)

WORKER_INTERVAL = 2
BATCH_SIZE = 5
HAPI_TIMEOUT = 10
MAX_BACKOFF_SECONDS = 60
CONFIRMED_HOLD_SECONDS = 300
IDENTIFIER_SYSTEM = "http://slotguard.dev/booking"
FHIR_JSON = "application/fhir+json"

CLAIM_DUE_BOOKINGS = """
    SELECT * FROM bookings
    WHERE status = 'pending' AND next_attempt_at <= now()
    ORDER BY created_at
    LIMIT %s
    FOR UPDATE SKIP LOCKED
"""

MARK_CONFIRMED = """
    UPDATE bookings
    SET status = 'confirmed', fhir_appointment_id = %s, updated_at = now()
    WHERE id = %s
"""

SCHEDULE_RETRY = """
    UPDATE bookings
    SET attempts = %s,
        last_error = %s,
        next_attempt_at = now() + make_interval(secs => %s),
        updated_at = now()
    WHERE id = %s
"""

MARK_DEAD_LETTERED = """
    UPDATE bookings
    SET status = 'dead_lettered',
        attempts = %s,
        dlq_reason = %s,
        last_error = %s,
        fhir_appointment_id = COALESCE(%s, fhir_appointment_id),
        updated_at = now()
    WHERE id = %s
"""


class HapiHTTPError(Exception):
    def __init__(self, action: str, response: httpx.Response):
        self.status_code = response.status_code
        super().__init__(f"{action} returned {response.status_code}: {response.text[:300]}")


class SlotConflict(Exception):
    pass


class SlotContention(Exception):
    """Slot changed under us twice in a row; worth retrying later."""


def describe_error(exc: Exception) -> str:
    return str(exc) or type(exc).__name__


def check_status(response: httpx.Response, action: str) -> None:
    if response.status_code not in (200, 201):
        raise HapiHTTPError(action, response)


def is_retryable(exc: Exception) -> bool:
    if isinstance(exc, HapiHTTPError):
        return exc.status_code >= 500 or exc.status_code == 429
    # Timeouts, connection errors, contention and anything unexpected.
    return True


def backoff_seconds(attempts: int) -> float:
    return min(2 * 2**attempts, MAX_BACKOFF_SECONDS) + random.uniform(0, 1)


async def create_appointment(client: httpx.AsyncClient, booking: dict) -> str:
    key = booking["idempotency_key"]
    body = {
        "resourceType": "Appointment",
        "identifier": [{"system": IDENTIFIER_SYSTEM, "value": key}],
        "status": "booked",
        "slot": [{"reference": f"Slot/{booking['slot_id']}"}],
        "start": booking["slot_start"].isoformat(),
        "end": booking["slot_end"].isoformat(),
        "participant": [
            {
                "actor": {"reference": f"Patient/{booking['patient_id']}"},
                "status": "accepted",
            },
            {
                "actor": {"reference": f"Practitioner/{booking['doctor_id']}"},
                "status": "accepted",
            },
        ],
    }
    response = await client.post(
        f"{HAPI_BASE_URL}/Appointment",
        json=body,
        headers={
            "Content-Type": FHIR_JSON,
            "If-None-Exist": f"identifier={IDENTIFIER_SYSTEM}|{key}",
        },
    )
    check_status(response, "POST Appointment")

    appointment_id = None
    try:
        appointment_id = response.json().get("id")
    except ValueError:
        pass
    if not appointment_id:
        # Fall back to Location: .../Appointment/{id}/_history/{version}
        location = response.headers.get("Location") or response.headers.get("Content-Location") or ""
        parts = location.split("/")
        if "Appointment" in parts and parts.index("Appointment") + 1 < len(parts):
            appointment_id = parts[parts.index("Appointment") + 1]
    if not appointment_id:
        raise RuntimeError("POST Appointment succeeded but returned no appointment id")
    return appointment_id


def is_ours(appointment: dict, idempotency_key: str) -> bool:
    return any(
        ident.get("system") == IDENTIFIER_SYSTEM and ident.get("value") == idempotency_key
        for ident in appointment.get("identifier") or []
    )


async def find_conflicting_appointment(
    client: httpx.AsyncClient, slot_id: str, idempotency_key: str
) -> str | None:
    response = await client.get(
        f"{HAPI_BASE_URL}/Appointment",
        params={"slot": f"Slot/{slot_id}", "status": "booked", "_count": 50},
    )
    check_status(response, "GET Appointment by slot")
    for entry in response.json().get("entry") or []:
        appointment = entry.get("resource") or {}
        if not is_ours(appointment, idempotency_key):
            return appointment.get("id") or "unknown"
    return None


async def read_slot(client: httpx.AsyncClient, slot_id: str) -> tuple[dict, str]:
    response = await client.get(f"{HAPI_BASE_URL}/Slot/{slot_id}")
    check_status(response, "GET Slot")
    etag = response.headers.get("ETag")
    if not etag:
        raise RuntimeError("GET Slot returned no ETag")
    return response.json(), etag


async def put_slot_busy(client: httpx.AsyncClient, slot: dict, etag: str) -> httpx.Response:
    slot = {**slot, "status": "busy"}
    return await client.put(
        f"{HAPI_BASE_URL}/Slot/{slot['id']}",
        json=slot,
        headers={"Content-Type": FHIR_JSON, "If-Match": etag},
    )


async def mark_slot_busy(client: httpx.AsyncClient, booking: dict) -> str:
    slot_id = booking["slot_id"]
    key = booking["idempotency_key"]

    conflict = await find_conflicting_appointment(client, slot_id, key)
    if conflict:
        raise SlotConflict(f"Slot {slot_id} already booked by Appointment/{conflict}")

    slot, etag = await read_slot(client, slot_id)
    if slot.get("status") == "busy":
        return "already busy (ours)"

    response = await put_slot_busy(client, slot, etag)
    if response.status_code != 412:
        check_status(response, "PUT Slot")
        return "marked busy"

    # 412: the Slot changed since we read it. Re-read once.
    logger.info("PUT Slot %s got 412; re-reading", slot_id)
    slot, etag = await read_slot(client, slot_id)
    if slot.get("status") == "busy":
        conflict = await find_conflicting_appointment(client, slot_id, key)
        if conflict:
            raise SlotConflict(f"Slot {slot_id} booked by Appointment/{conflict} during update")
        return "already busy (ours)"

    response = await put_slot_busy(client, slot, etag)
    if response.status_code == 412:
        raise SlotContention(f"PUT Slot {slot_id} got 412 twice")
    check_status(response, "PUT Slot (retry)")
    return "marked busy after 412"


async def cancel_appointment(client: httpx.AsyncClient, appointment_id: str) -> None:
    response = await client.get(f"{HAPI_BASE_URL}/Appointment/{appointment_id}")
    check_status(response, "GET Appointment")
    etag = response.headers.get("ETag")
    appointment = response.json()
    if appointment.get("status") == "cancelled":
        return
    appointment["status"] = "cancelled"
    headers = {"Content-Type": FHIR_JSON}
    if etag:
        headers["If-Match"] = etag
    response = await client.put(
        f"{HAPI_BASE_URL}/Appointment/{appointment_id}",
        json=appointment,
        headers=headers,
    )
    check_status(response, "PUT Appointment (cancel)")


async def dead_letter(
    conn,
    booking: dict,
    reason: str,
    error: str,
    appointment_id: str | None = None,
) -> None:
    await conn.execute(
        MARK_DEAD_LETTERED,
        (booking["attempts"] + 1, reason, error, appointment_id, booking["id"]),
    )
    await redis_client.delete(f"hold:{booking['slot_id']}", f"hold_token:{booking['slot_id']}")
    logger.warning(
        "Booking %s dead-lettered: slot %s, reason %s (%s)",
        booking["id"],
        booking["slot_id"],
        reason,
        error,
    )
    logger.info(
        "NOTIFY reschedule message or front desk callback would be triggered for booking %s",
        booking["id"],
    )


async def handle_failure(conn, booking: dict, exc: Exception) -> None:
    error = describe_error(exc)
    attempts = booking["attempts"] + 1

    if not is_retryable(exc):
        await dead_letter(conn, booking, f"rejected_by_ehr: HTTP {exc.status_code}", error)
        return

    if attempts >= MAX_ATTEMPTS:
        await dead_letter(conn, booking, "max_retries", error)
        return

    delay = backoff_seconds(attempts)
    await conn.execute(SCHEDULE_RETRY, (attempts, error, delay, booking["id"]))
    logger.error(
        "Booking %s failed (slot %s, attempt %d/%d): %s; retry in %.1fs",
        booking["id"],
        booking["slot_id"],
        attempts,
        MAX_ATTEMPTS,
        error,
        delay,
    )


async def process_booking(conn, client: httpx.AsyncClient, booking: dict) -> None:
    started = time.perf_counter()
    booking_id = booking["id"]
    slot_id = booking["slot_id"]
    try:
        appointment_id = await create_appointment(client, booking)
        try:
            slot_result = await mark_slot_busy(client, booking)
        except SlotConflict as conflict:
            await cancel_appointment(client, appointment_id)
            logger.info("Booking %s: cancelled our Appointment/%s", booking_id, appointment_id)
            await dead_letter(conn, booking, "slot_conflict", str(conflict), appointment_id)
            return

        await conn.execute(MARK_CONFIRMED, (appointment_id, booking_id))
        await redis_client.expire(f"hold:{slot_id}", CONFIRMED_HOLD_SECONDS)
        await redis_client.delete(f"hold_token:{slot_id}")
        logger.info(
            "Booking %s confirmed: slot %s %s, appointment %s, took %.2fs",
            booking_id,
            slot_id,
            slot_result,
            appointment_id,
            time.perf_counter() - started,
        )
        logger.info("NOTIFY confirmation message would be sent for booking %s", booking_id)
    except Exception as exc:
        await handle_failure(conn, booking, exc)


async def process_due_bookings(client: httpx.AsyncClient) -> int:
    async with get_connection() as conn:
        async with conn.transaction():
            cursor = await conn.execute(CLAIM_DUE_BOOKINGS, (BATCH_SIZE,))
            bookings = await cursor.fetchall()
            for booking in bookings:
                await process_booking(conn, client, booking)
    return len(bookings)


async def worker_loop() -> None:
    logger.info("worker started")
    try:
        async with httpx.AsyncClient(timeout=HAPI_TIMEOUT) as client:
            while True:
                try:
                    await process_due_bookings(client)
                except Exception:
                    logger.exception("Worker iteration failed")
                await asyncio.sleep(WORKER_INTERVAL)
    except asyncio.CancelledError:
        logger.info("worker stopped")
        raise
