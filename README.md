# SlotGuard

A booking layer that sits between a healthcare voice agent and the EHR, so appointments get written safely.

**Demo video:** [link](https://youtu.be/a_a6IbJrFJ8)

## The problem

Voice agents are getting good at talking to patients. The hard part is what happens after the caller says "yes, book it." The agent has to write into the clinic's EHR, and that's where things break:

- Two callers pick the same slot at the same time.
- The EHR is slow or down in the middle of a call.
- A retry creates a duplicate appointment.
- The front desk books the same slot by hand.

SlotGuard handles these so the voice agent doesn't have to.

## How it works

```mermaid
flowchart LR
    A[Voice agent<br/>Claude via MCP] --> M[MCP server<br/>stateless]
    M --> API[SlotGuard API<br/>FastAPI]
    API --> R[(Redis<br/>holds, sessions, cache)]
    API --> P[(Postgres<br/>bookings queue)]
    W[Worker] --> P
    W --> H[EHR<br/>HAPI FHIR]
    PL[Pollers] --> H
    PL --> R
```

1. **Find:** doctors and open slots are read from a Redis cache that pollers keep in sync with the EHR. The call never waits on the EHR to read.
2. **Hold:** when the caller picks a time, the slot is held for 2 minutes. Only one caller can hold a slot.
3. **Confirm:** the agent reads the time back and books only after the caller says yes.
4. **Queue:** the booking is saved in Postgres as `pending` and the caller gets an answer right away.
5. **Write:** a worker writes the appointment to the EHR in the background, marks the slot busy, and confirms the booking.

## What it handles

| Problem | How SlotGuard handles it |
|---|---|
| Two callers, one slot | Atomic Redis hold (`WATCH`/`MULTI`). One caller wins, the rest get "slot just taken". A Postgres unique index backs this up. |
| Duplicate writes on retry | Every hold gets a `hold_token` that is used as the idempotency key in Postgres and as a FHIR `identifier` with `If-None-Exist`. Retrying returns the same booking. |
| EHR slow or down | Bookings are queued in Postgres (`FOR UPDATE SKIP LOCKED`). The worker retries timeouts, 5xx and 429 with exponential backoff. |
| Bad data | 4xx errors from the EHR go straight to the dead-letter queue. No retries. |
| Front desk booked it first | The worker checks for another booked appointment on the slot. If one exists, it cancels its own write and dead-letters with `slot_conflict`. |
| Two writers updating a slot | Slot updates use `If-Match` (optimistic concurrency). |
| Something can't be fixed | The API returns `handoff_to_staff` and the agent transfers the caller instead of guessing. |
| Caller walks away | Holds, sessions and tokens expire on their own (TTLs). |

## Tested scenarios

- **Normal booking:** hold, confirm, queued, written to the EHR, slot marked busy.
- **Race:** many callers hold the same slot at once. Exactly one wins, and the EHR has exactly one appointment.
- **Change of mind:** the caller switches times. The first hold is released and the slot goes back on the list.
- **EHR down:** HAPI is paused. The caller still gets an answer, the worker retries with backoff, and the booking is dead-lettered after 5 attempts.
- **Slot conflict:** an appointment created directly in the EHR causes `slot_conflict` instead of a double booking.

## MCP tools

The MCP server is stateless. Sessions and hold tokens live in Redis, so the server can restart mid-call without losing anything.

| Tool | What it does |
|---|---|
| `start_session` | Creates a caller session id |
| `find_doctors` | Finds doctors by name or specialty |
| `list_slots` | Lists open slots for a doctor on a date |
| `hold_slot` | Holds a slot for 2 minutes and returns a `hold_token` |
| `release_hold` | Releases a hold when the caller changes their mind |
| `book_appointment` | Books using the `hold_token`. Safe to retry. |
| `booking_status` | Returns pending, confirmed or dead_lettered |
| `end_session` | Ends the session |

The `/dlq` and `/health` endpoints are not exposed to the agent.

## Run it

Requires Docker and Python 3.10+.

```bash
cp .env.example .env

# 1. Start the EHR and seed it with synthetic doctors, slots and patients
docker compose up -d hapi
pip install requests
python seed/seed.py

# 2. Start the rest
docker compose up -d
docker compose logs -f backend
```

**Race test:**

```bash
python scripts/race_test.py --doctor-id <id> --date <YYYY-MM-DD> --slot-id <id> --callers 10
```

**Connect Claude Desktop:** install `mcp_server/requirements.txt`, then add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "slotguard": {
      "command": "python",
      "args": ["/full/path/to/SlotGuard/mcp_server/server.py"]
    }
  }
}
```

Use `mcp_server/receptionist_prompt.md` as the project instructions so Claude acts as the clinic receptionist.

All data is synthetic. HAPI runs in memory, so restarting it wipes the EHR and you need to seed again.
