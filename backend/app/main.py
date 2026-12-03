import asyncio
import logging
import time
from contextlib import asynccontextmanager

import httpx
import psycopg
import redis.asyncio as redis
from fastapi import FastAPI

from app.config import DATABASE_URL, HAPI_BASE_URL, REDIS_URL, log_config
from app.db import init_db
from app.poller import poll_doctors, poll_slots, poller_loop, slot_poller_loop
from app.routes.bookings import router as bookings_router
from app.routes.doctors import router as doctors_router
from app.routes.slots import router as slots_router
from app.routes.holds import router as holds_router
from app.routes.dlq import router as dlq_router
from app.routes.calls import HandoffError, handoff_error_handler
from app.routes.calls import router as calls_router
from app.worker import worker_loop

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("slotguard")

HAPI_WAIT_INTERVAL = 3
HAPI_WAIT_TIMEOUT = 120
CHECK_TIMEOUT = 5


def describe_error(exc: Exception) -> str:
    return f"error: {str(exc) or type(exc).__name__}"


async def wait_for_hapi() -> None:
    url = f"{HAPI_BASE_URL}/metadata"
    deadline = time.monotonic() + HAPI_WAIT_TIMEOUT
    attempt = 0
    async with httpx.AsyncClient(timeout=CHECK_TIMEOUT) as client:
        while True:
            attempt += 1
            try:
                response = await client.get(url)
                response.raise_for_status()
                logger.info("HAPI attempt %d: ready (%s)", attempt, response.status_code)
                logger.info("HAPI is up after %d attempt(s)", attempt)
                return
            except Exception as exc:
                logger.info("HAPI attempt %d: not ready (%s)", attempt, describe_error(exc))
            if time.monotonic() + HAPI_WAIT_INTERVAL > deadline:
                logger.error(
                    "HAPI did not respond within %d seconds; continuing without it",
                    HAPI_WAIT_TIMEOUT,
                )
                return
            await asyncio.sleep(HAPI_WAIT_INTERVAL)


@asynccontextmanager
async def lifespan(app: FastAPI):
    log_config()
    await init_db()
    await wait_for_hapi()

    if await poll_doctors():
        logger.info("Initial doctor load succeeded")
    else:
        logger.error("Initial doctor load failed; continuing startup")

    if await poll_slots():
        logger.info("Initial slot load succeeded")
    else:
        logger.error("Initial slot load failed; continuing startup")

    poller_task = asyncio.create_task(poller_loop())
    slot_poller_task = asyncio.create_task(slot_poller_loop())
    worker_task = asyncio.create_task(worker_loop())
    yield

    for task in (poller_task, slot_poller_task, worker_task):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="SlotGuard", lifespan=lifespan)
app.include_router(doctors_router)
app.include_router(slots_router)
app.include_router(holds_router)
app.include_router(bookings_router)
app.include_router(dlq_router)
app.include_router(calls_router)
app.add_exception_handler(HandoffError, handoff_error_handler)


async def check_hapi() -> str:
    try:
        async with httpx.AsyncClient(timeout=CHECK_TIMEOUT) as client:
            response = await client.get(f"{HAPI_BASE_URL}/metadata")
            response.raise_for_status()
        return "ok"
    except Exception as exc:
        return describe_error(exc)


async def check_postgres() -> str:
    try:
        async with await psycopg.AsyncConnection.connect(
            DATABASE_URL, connect_timeout=CHECK_TIMEOUT
        ) as conn:
            await conn.execute("SELECT 1")
        return "ok"
    except Exception as exc:
        return describe_error(exc)


async def check_redis() -> str:
    client = redis.from_url(
        REDIS_URL, socket_connect_timeout=CHECK_TIMEOUT, socket_timeout=CHECK_TIMEOUT
    )
    try:
        await client.ping()
        return "ok"
    except Exception as exc:
        return describe_error(exc)
    finally:
        await client.aclose()


@app.get("/health")
async def health() -> dict:
    hapi, postgres, redis_status = await asyncio.gather(
        check_hapi(), check_postgres(), check_redis()
    )
    result = {"hapi": hapi, "postgres": postgres, "redis": redis_status}
    result["status"] = "ok" if all(v == "ok" for v in result.values()) else "error"
    logger.info("Health check: %s", result)
    return result
