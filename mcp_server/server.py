import logging
import os
import sys

import httpx
from mcp.server.fastmcp import FastMCP

# stdout is the MCP protocol channel: log to stderr only, never print.
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("slotguard-mcp")

SLOTGUARD_URL = os.getenv("SLOTGUARD_URL", "http://localhost:8000")
HTTP_TIMEOUT = 10

mcp = FastMCP("slotguard")


def response_body(response: httpx.Response):
    try:
        return response.json()
    except ValueError:
        return response.text


def call_api(
    method: str,
    path: str,
    params: dict | None = None,
    json_body: dict | None = None,
) -> dict | list:
    params = {k: v for k, v in (params or {}).items() if v is not None}

    try:
        response = httpx.request(
            method,
            f"{SLOTGUARD_URL}{path}",
            params=params,
            json=json_body,
            timeout=HTTP_TIMEOUT,
        )
    except httpx.TransportError as e:
        logger.error("%s %s params=%s failed: %s", method, path, params, e)
        return {"error": "slotguard_unreachable", "detail": str(e)}

    logger.info("%s %s params=%s status=%d", method, path, params, response.status_code)

    if response.is_success:
        return response.json()

    body = response_body(response)
    if isinstance(body, dict) and "action" in body:
        return body
    return {"error": response.status_code, "body": body}


def outcome(result: dict | list) -> str:
    """Short status for logs: the error code, the handoff action, or "ok"."""
    if isinstance(result, dict):
        if "error" in result:
            return f"error {result['error']}"
        if "action" in result:
            return f"action {result['action']}"
    return "ok"


@mcp.tool()
def start_session() -> dict | list:
    """Creates a booking session id in SlotGuard. This does not place a phone call or contact anyone. Call it once at the start of every conversation, keep the returned caller_id, and pass it to every tool that asks for it. If any tool returns 401 unknown caller, call start_session again."""
    result = call_api("POST", "/calls")
    caller_id = result.get("caller_id") if isinstance(result, dict) else None
    logger.info("tool start_session caller_id=%s status=%s", caller_id, outcome(result))
    return result


@mcp.tool()
def end_session(caller_id: str) -> dict:
    """Call when the conversation ends."""
    logger.info("tool end_session caller_id=%s status=ok", caller_id)
    return {"ended": True}


@mcp.tool()
def find_doctors(name: str | None = None, specialty: str | None = None) -> dict | list:
    """Find doctors by name and/or specialty. Call this first whenever the caller mentions a doctor or a type of doctor, to get the doctor_id needed by list_slots. Results are in "doctors", with the number of matches in "count"; there may be several matches. Matching is case-insensitive and works on partial names ("pat" finds Patel). If several doctors match, ask the caller to choose using the details returned (full name, specialty). If they still can't be told apart, offer available times for each and let the caller choose, or hand off to staff. Never guess. If "doctors" is empty (count 0), ask the caller to repeat or spell the name. If the response contains "action": "handoff_to_staff", tell the caller you're transferring them to the front desk, and stop."""
    logger.info("tool find_doctors name=%r specialty=%r", name, specialty)
    result = call_api("GET", "/doctors", params={"name": name, "specialty": specialty})
    if not isinstance(result, list):
        # Error or handoff response: pass through unchanged.
        return result
    logger.info("tool find_doctors returned %d doctor(s)", len(result))
    return {"doctors": result, "count": len(result)}


@mcp.tool()
def list_slots(doctor_id: str, date: str) -> dict | list:
    """List a doctor's free appointment times for one date (YYYY-MM-DD, clinic time). Call this after find_doctors gives you a doctor_id. Read times to the caller using each slot's "display" field, and keep the slot_id for hold_slot. An empty list means the doctor is fully booked that day: offer to check another date. A 400 means the date is outside the booking window: ask for a date within the next week. If the response contains "action": "handoff_to_staff", tell the caller you're transferring them to the front desk, and stop."""
    result = call_api("GET", "/slots", params={"doctor_id": doctor_id, "date": date})
    logger.info(
        "tool list_slots doctor_id=%r date=%r status=%s", doctor_id, date, outcome(result)
    )
    return result


@mcp.tool()
def hold_slot(caller_id: str, slot_id: str, doctor_id: str, date: str) -> dict | list:
    """NEVER call book_appointment in the same turn as hold_slot. After holding, stop, read back the doctor and time, and ask: 'Shall I confirm?' Wait for the caller's reply. Reserve a slot for about 2 minutes while the caller decides. Keep the returned hold_token, book_appointment needs it. If 409, the slot was just taken: offer other times. After holding, read back the doctor and time and ask the caller to confirm. Only call book_appointment after they say yes. If they want a different time, call release_hold on this slot, then hold the new one."""
    result = call_api(
        "POST",
        "/holds",
        json_body={
            "caller_id": caller_id,
            "slot_id": slot_id,
            "doctor_id": doctor_id,
            "date": date,
        },
    )
    logger.info(
        "tool hold_slot caller_id=%s slot_id=%s status=%s", caller_id, slot_id, outcome(result)
    )
    return result


@mcp.tool()
def release_hold(caller_id: str, slot_id: str) -> dict | list:
    """Release a slot this caller is holding, so other callers can book it. Call this when the caller changes their mind or picks a different time. Only releases holds owned by this caller."""
    result = call_api("DELETE", f"/holds/{slot_id}", params={"caller_id": caller_id})
    logger.info(
        "tool release_hold caller_id=%s slot_id=%s status=%s", caller_id, slot_id, outcome(result)
    )
    return result


@mcp.tool()
def book_appointment(
    caller_id: str,
    hold_token: str,
    slot_id: str,
    doctor_id: str,
    date: str,
    patient_id: str,
) -> dict | list:
    """Only call this after the caller explicitly said yes to the read-back from hold_slot, in a separate message. Choosing a time is not a yes. Book only after the caller confirms the time. Use the hold_token from hold_slot. Safe to retry with the same hold_token, it will not double book. If 409 hold expired, call hold_slot again and use the new token. Returns booking_id with status pending. After booking, tell the caller: 'You're all set for [time] with [doctor]. You'll get a confirmation message within 5 minutes. If there's any issue, you'll get a message to reschedule.' Never mention the EHR, booking ids, or internal systems."""
    result = call_api(
        "POST",
        "/bookings",
        json_body={
            "caller_id": caller_id,
            "hold_token": hold_token,
            "slot_id": slot_id,
            "doctor_id": doctor_id,
            "date": date,
            "patient_id": patient_id,
        },
    )
    logger.info(
        "tool book_appointment caller_id=%s slot_id=%s status=%s",
        caller_id,
        slot_id,
        outcome(result),
    )
    return result


@mcp.tool()
def booking_status(booking_id: str) -> dict | list:
    """Check whether a booking is pending, confirmed, or dead_lettered. Use only to answer the caller if they ask. Never read ids or internal fields to the caller."""
    result = call_api("GET", f"/bookings/{booking_id}")
    logger.info("tool booking_status booking_id=%s status=%s", booking_id, outcome(result))
    if outcome(result) != "ok":
        return result
    summary = {
        "booking_id": result.get("id"),
        "status": result.get("status"),
        "doctor_id": result.get("doctor_id"),
        "slot_start": result.get("slot_start"),
        "slot_end": result.get("slot_end"),
    }
    logger.info(
        "tool booking_status booking_id=%s returning summary (booking status=%s)",
        booking_id,
        summary["status"],
    )
    return summary


if __name__ == "__main__":
    mcp.run()
