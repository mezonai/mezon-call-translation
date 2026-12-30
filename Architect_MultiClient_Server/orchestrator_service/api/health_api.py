"""
Health endpoints polled by monitoring (see monitoring/ at the repo root).

No auth, so responses never say why a check failed; the reason goes to the log.
"""

import asyncio
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Response, status
from sqlalchemy import text

from orchestrator_service.services.postgresql.database import get_engine
from orchestrator_service.services.redis.connection_pool import get_connection_manager
from orchestrator_service.utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/health", tags=["health"])

# Shorter than the 5s monitoring gives each request, so a slow dependency is reported as such
CHECK_TIMEOUT_SECONDS = 3.0


async def _redis_ok() -> bool:
    return await get_connection_manager().health_check()


async def _postgres_ok() -> bool:
    async with get_engine().connect() as connection:
        await connection.execute(text("SELECT 1"))
    return True


async def _run_check(name: str, check: Callable[[], Awaitable[bool]], response: Response) -> dict[str, str]:
    try:
        healthy = await asyncio.wait_for(check(), CHECK_TIMEOUT_SECONDS)
    except Exception as e:
        # WARNING, not ERROR: monitoring raises the alert, an ERROR here would add one per poll
        logger.warning(f"Health check failed for {name}: {type(e).__name__}: {e}")
        healthy = False

    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": "ok" if healthy else "unavailable"}


@router.get("")
async def health() -> dict[str, str]:
    """The process is up. Must stay async and touch nothing: a blocked event loop then shows as a timeout."""
    return {"status": "ok"}


@router.get("/redis")
async def health_redis(response: Response) -> dict[str, str]:
    return await _run_check("redis", _redis_ok, response)


@router.get("/postgres")
async def health_postgres(response: Response) -> dict[str, str]:
    return await _run_check("postgres", _postgres_ok, response)
