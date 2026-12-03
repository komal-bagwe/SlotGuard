import logging

from fastapi import APIRouter
from fastapi.encoders import jsonable_encoder

from app.db import get_connection

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/dlq")
async def list_dead_letters():
    async with get_connection() as conn:
        cursor = await conn.execute(
            """
            SELECT id, slot_id, patient_id, doctor_id, slot_start, attempts,
                   dlq_reason, last_error, updated_at
            FROM bookings
            WHERE status = 'dead_lettered'
            ORDER BY updated_at DESC
            """
        )
        rows = await cursor.fetchall()
    logger.info("DLQ listed %d booking(s)", len(rows))
    return jsonable_encoder(rows)
