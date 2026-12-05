"""Notify connected browsers after inventory data changes."""

import asyncio
import logging

from redis.asyncio import Redis

from src.db.diagnostics import failure_details
from src.settings import get_task_settings

logger = logging.getLogger(__name__)
CHANNEL = "stellar:inventory:changed"


async def notify_inventory() -> None:
    try:
        async with asyncio.timeout(2):
            async with Redis.from_url(get_task_settings().redis_url.get_secret_value()) as client:
                await client.publish(CHANNEL, "changed")
    except Exception as exc:
        logger.warning("Inventory notification failed: %s", failure_details(exc))
