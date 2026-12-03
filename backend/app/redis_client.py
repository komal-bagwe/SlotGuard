import logging

import redis.asyncio as redis

from app.config import REDIS_URL

logger = logging.getLogger(__name__)

redis_client = redis.from_url(REDIS_URL, decode_responses=True)

logger.info("Redis client created for %s", REDIS_URL)
