import datetime
import json
import logging
import uuid

import psycopg
from fastapi import APIRouter, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.db import ACTIVE_SLOT_INDEX, get_connection
from app.redis_client import redis_client
from app.routes.calls import require_caller

logger = logging.getLogger(__name__)

router = APIRouter()

SELECT_BY_KEY = "SELECT * FROM bookings WHERE idempotency_key = %s"

INSERT_BOOKING = """
    INSERT INTO bookings
        (idempotency_key, caller_id, patient_id, doctor_id, slot_id, slot_start, slot_end, status)
    VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending')
    ON CONFLICT (idempotency_key) DO NOTHING
    RETURNING *
"""


class BookingRequest(BaseModel):
    caller_id: str
    hold_token: str
    slot_id: str
    doctor_id: str
    date: datetime.date
    patient_id: str


def booking_summary(row: dict) -> dict:
    return {
        "booking_id": str(row["id"]),
        "status": row["status"],
        "slot_id": row["slot_id"],
        "start": row["slot_start"].isoformat(),
        "end": row["slot_end"].isoformat(),
    }


def replay(row: dict) -> JSONResponse:
    logger.info(
        "Booking idempotency_key=%s idempotent replay (booking %s)",
        row["idempotency_key"],
        row["id"],
    )
    return JSONResponse(status_code=200, content=booking_summary(row))


def slot_taken(slot_id: str, reason: str) -> JSONResponse:
    logger.info("Booking slot_id=%s rejected: %s", slot_id, reason)
    return JSONResponse(status_code=409, content={"detail": "slot just taken"})


@router.post("/bookings", status_code=201)
async def create_booking(body: BookingRequest):
    key = body.hold_token
    day = body.date.isoformat()
    hold_key = f"hold:{body.slot_id}"
    token_key = f"hold_token:{body.slot_id}"

    await require_caller(body.caller_id)

    async with get_connection() as conn:
        # 1. Idempotent replay: the hold token is the idempotency key.
        existing = await (await conn.execute(SELECT_BY_KEY, (key,))).fetchone()
        if existing:
            return replay(existing)
        logger.info("Booking caller_id=%s slot_id=%s: no existing booking for token", body.caller_id, body.slot_id)

        # 2. The caller must still own the hold, under this exact token.
        holder, current_token = await redis_client.mget(hold_key, token_key)
        if holder != body.caller_id or current_token != body.hold_token:
            logger.info(
                "Booking caller_id=%s slot_id=%s rejected: hold expired or not yours "
                "(holder matches=%s, token matches=%s)",
                body.caller_id,
                body.slot_id,
                holder == body.caller_id,
                current_token == body.hold_token,
            )
            return JSONResponse(
                status_code=409,
                content={"detail": "hold expired or not yours; hold the slot again"},
            )
        logger.info("Booking caller_id=%s slot_id=%s: hold and token verified", body.caller_id, body.slot_id)

        # 3. Find the slot in the cache.
        raw_slots = await redis_client.get(f"slots:{body.doctor_id}:{day}")
        slot = None
        if raw_slots is not None:
            slot = next(
                (s for s in json.loads(raw_slots) if s["slot_id"] == body.slot_id), None
            )
        if slot is None:
            logger.info(
                "Booking slot_id=%s not found in slots:%s:%s", body.slot_id, body.doctor_id, day
            )
            return JSONResponse(status_code=404, content={"detail": "slot not available"})
        logger.info("Booking slot_id=%s found (%s - %s)", body.slot_id, slot["start"], slot["end"])

        # 4. Insert the pending booking.
        try:
            inserted = await (
                await conn.execute(
                    INSERT_BOOKING,
                    (
                        key,
                        body.caller_id,
                        body.patient_id,
                        body.doctor_id,
                        body.slot_id,
                        datetime.datetime.fromisoformat(slot["start"]),
                        datetime.datetime.fromisoformat(slot["end"]),
                    ),
                )
            ).fetchone()
        except psycopg.errors.UniqueViolation as exc:
            if exc.diag.constraint_name != ACTIVE_SLOT_INDEX:
                raise
            # An identical request may have won the race; if so, replay it.
            existing = await (await conn.execute(SELECT_BY_KEY, (key,))).fetchone()
            if existing:
                return replay(existing)
            return slot_taken(body.slot_id, "active booking already exists in database")

        if inserted is None:
            # Another request with the same idempotency_key inserted first.
            existing = await (await conn.execute(SELECT_BY_KEY, (key,))).fetchone()
            return replay(existing)

    booking_id = str(inserted["id"])
    logger.info("Booking %s inserted as pending for slot %s", booking_id, body.slot_id)

    # 5. Pin the hold and its token to the booking so they never expire while pending.
    async with redis_client.pipeline(transaction=True) as pipe:
        pipe.set(hold_key, f"booking:{booking_id}")
        pipe.persist(token_key)
        pipe.delete(f"caller_hold:{body.caller_id}")
        await pipe.execute()
    logger.info("Booking %s now owns hold:%s and its token (no expiry)", booking_id, body.slot_id)

    # 6. Created.
    return {
        "booking_id": booking_id,
        "status": "pending",
        "slot_id": body.slot_id,
        "start": slot["start"],
        "end": slot["end"],
    }


@router.get("/bookings/{booking_id}")
async def get_booking(booking_id: uuid.UUID):
    async with get_connection() as conn:
        row = await (
            await conn.execute("SELECT * FROM bookings WHERE id = %s", (booking_id,))
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="booking not found")
    return jsonable_encoder(row)
