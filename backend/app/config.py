import logging
import os
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)

HAPI_BASE_URL = os.getenv("HAPI_BASE_URL", "http://localhost:8080/fhir")
DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/slotguard"
)
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
DOCTOR_POLL_SECONDS = int(os.getenv("DOCTOR_POLL_SECONDS", "300"))
SLOT_POLL_SECONDS = int(os.getenv("SLOT_POLL_SECONDS", "60"))
SLOT_HORIZON_DAYS = int(os.getenv("SLOT_HORIZON_DAYS", "7"))
HOLD_SECONDS = int(os.getenv("HOLD_SECONDS", "120"))
MAX_ATTEMPTS = int(os.getenv("MAX_ATTEMPTS", "5"))
CALL_TTL_SECONDS = 3600


def mask_password(url: str) -> str:
    parts = urlsplit(url)
    if parts.password is None:
        return url
    netloc = f"{parts.username}:****@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit(parts._replace(netloc=netloc))


def log_config() -> None:
    logger.info("HAPI_BASE_URL=%s", HAPI_BASE_URL)
    logger.info("DATABASE_URL=%s", mask_password(DATABASE_URL))
    logger.info("REDIS_URL=%s", REDIS_URL)
