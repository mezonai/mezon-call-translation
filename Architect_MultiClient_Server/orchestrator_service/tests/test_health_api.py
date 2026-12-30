import asyncio
import logging
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchestrator_service.api import health_api
from orchestrator_service.services.redis.connection_pool import RedisConnectionManager
from orchestrator_service.utils.logger import HealthAccessFilter


async def _hang() -> bool:
    await asyncio.sleep(30)
    return True


class HealthAPITest(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = self.enterContext(patch.object(health_api, "logger"))
        app = FastAPI()
        app.include_router(health_api.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def assert_unavailable(self, path: str) -> None:
        response = self.client.get(path)
        self.assertEqual(response.status_code, 503)
        # Nothing about the cause: the endpoint has no auth
        self.assertEqual(response.json(), {"status": "unavailable"})
        self.logger.error.assert_not_called()

    def test_alive_does_not_depend_on_redis_or_postgres(self) -> None:
        down = MagicMock(side_effect=RuntimeError("down"))
        with patch.object(health_api, "get_connection_manager", down), patch.object(health_api, "get_engine", down):
            response = self.client.get("/health")
        self.assertEqual((response.status_code, response.json()), (200, {"status": "ok"}))
        down.assert_not_called()

    def test_dependencies_ok(self) -> None:
        manager = MagicMock(health_check=AsyncMock(return_value=True))
        engine = MagicMock()
        engine.connect.return_value = AsyncMock()
        with (
            patch.object(health_api, "get_connection_manager", return_value=manager),
            patch.object(health_api, "get_engine", return_value=engine),
        ):
            for path in ("/health/redis", "/health/postgres"):
                response = self.client.get(path)
                self.assertEqual((response.status_code, response.json()), (200, {"status": "ok"}))

    def test_redis_down(self) -> None:
        manager = MagicMock(health_check=AsyncMock(return_value=False))
        with patch.object(health_api, "get_connection_manager", return_value=manager):
            self.assert_unavailable("/health/redis")

    def test_postgres_down(self) -> None:
        engine = MagicMock()
        engine.connect.side_effect = OSError("connection refused to db.internal")
        with patch.object(health_api, "get_engine", return_value=engine):
            self.assert_unavailable("/health/postgres")

    def test_slow_dependency_is_cut_off(self) -> None:
        manager = MagicMock(health_check=_hang)
        with (
            patch.object(health_api, "get_connection_manager", return_value=manager),
            patch.object(health_api, "CHECK_TIMEOUT_SECONDS", 0.05),
        ):
            self.assert_unavailable("/health/redis")


class RedisHealthCheckLogTest(unittest.IsolatedAsyncioTestCase):
    async def test_failure_is_logged_below_error(self) -> None:
        manager = RedisConnectionManager()
        client = MagicMock(ping=AsyncMock(side_effect=ConnectionError("down")))
        with (
            patch.object(manager, "_connected", True),
            patch.object(manager, "_pool", MagicMock()),
            patch.object(manager, "get_client", return_value=client),
            patch("orchestrator_service.services.redis.connection_pool.logger") as logger,
        ):
            self.assertFalse(await manager.health_check())
        logger.warning.assert_called_once()
        logger.error.assert_not_called()


class HealthAccessFilterTest(unittest.TestCase):
    def test_only_health_requests_are_dropped(self) -> None:
        for path, kept in (
            ("/health", False),
            ("/health/redis", False),
            ("/healthy-rooms", True),
            ("/api/v2/rooms?next=/health", True),
        ):
            record = logging.LogRecord(
                "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                ("127.0.0.1:1", "GET", path, "1.1", 200), None,
            )
            self.assertEqual(HealthAccessFilter().filter(record), kept, path)


if __name__ == "__main__":
    unittest.main()
