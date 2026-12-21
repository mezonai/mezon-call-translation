"""PostgreSQL integration tests. Set SUMMARY_DM_TEST_DATABASE_URL to a test database."""

import asyncio
import importlib
import os
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from orchestrator_service.config.application_config import SummaryDMConfig
from orchestrator_service.services.postgresql.models import Base, Room, RoomSummary, SummaryDMDelivery
from orchestrator_service.services.postgresql.pg_summary_dm_repository import PgSummaryDMRepository
from orchestrator_service.services.postgresql.pg_transcript_repository import PgTranscriptRepository


class SummaryDMConfigTest(unittest.TestCase):
    def test_defaults_and_environment_overrides(self) -> None:
        with patch.dict(os.environ, {"SUMMARY_DM_MAX_ATTEMPTS": "5", "SUMMARY_DM_CLAIM_TIMEOUT_MINUTES": "10"}):
            self.assertEqual(SummaryDMConfig.from_env(), SummaryDMConfig())
        with patch.dict(os.environ, {"SUMMARY_DM_MAX_ATTEMPTS": "2", "SUMMARY_DM_CLAIM_TIMEOUT_MINUTES": "20"}):
            self.assertEqual(SummaryDMConfig.from_env(), SummaryDMConfig(max_attempts=2, claim_timeout_minutes=20))

    def test_invalid_limits_are_rejected(self) -> None:
        for attempts, timeout in (("0", "10"), ("5", "-1"), ("invalid", "10")):
            with self.subTest(attempts=attempts, timeout=timeout), patch.dict(os.environ, {
                "SUMMARY_DM_MAX_ATTEMPTS": attempts,
                "SUMMARY_DM_CLAIM_TIMEOUT_MINUTES": timeout,
            }), self.assertRaises(ValueError):
                SummaryDMConfig.from_env()


DATABASE_URL = os.getenv("SUMMARY_DM_TEST_DATABASE_URL")


# On CI (CI=true) a missing URL must fail the job instead of skipping silently.
@unittest.skipUnless(DATABASE_URL or os.getenv("CI"), "Requires a PostgreSQL test database")
class SummaryDMDeliveryTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        if not DATABASE_URL:
            raise RuntimeError("CI is set but SUMMARY_DM_TEST_DATABASE_URL is not; PostgreSQL tests cannot run")

    async def asyncSetUp(self) -> None:
        self.schema = "summary_dm_test_" + uuid.uuid4().hex
        self.engine = create_async_engine(
            os.environ["SUMMARY_DM_TEST_DATABASE_URL"],
            connect_args={"server_settings": {"search_path": self.schema}},
        )
        self.addAsyncCleanup(self.cleanup_database)
        async with self.engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
            tables = [table for table in Base.metadata.sorted_tables if table.name != "summary_dm_deliveries"]
            await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
            await connection.run_sync(self.apply_migration)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        for module in ("pg_summary_dm_repository", "pg_transcript_repository"):
            replacement = patch(
                f"orchestrator_service.services.postgresql.{module}.get_session_factory",
                return_value=self.sessions,
            )
            replacement.start()
            self.addCleanup(replacement.stop)
        self.repository = PgSummaryDMRepository()
        self.repository.config = SummaryDMConfig()
        self.room_id = uuid.uuid4()

    @staticmethod
    def apply_migration(connection: Connection) -> None:
        migration = importlib.import_module(
            "orchestrator_service.migrations_pg.versions.008_add_summary_dm_deliveries"
        )
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()

    async def cleanup_database(self) -> None:
        try:
            async with self.engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE'))
        finally:
            await self.engine.dispose()

    async def delivery(self, recipient: str) -> SummaryDMDelivery:
        async with self.sessions() as session:
            row = await session.get(SummaryDMDelivery, (self.room_id, recipient))
            assert row is not None
            return row

    async def test_second_claim_is_empty(self) -> None:
        self.assertEqual(await self.repository.claim(self.room_id, ["A", "B", "A"]), ["A", "B"])
        self.assertEqual(await self.repository.claim(self.room_id, ["A", "B"]), [])
        self.assertEqual((await self.delivery("A")).attempts, 1)

    async def test_concurrent_claims_have_one_winner(self) -> None:
        first, second = await asyncio.gather(
            self.repository.claim(self.room_id, ["A", "B"]),
            self.repository.claim(self.room_id, ["B", "A"]),
        )
        self.assertEqual(sorted(first + second), ["A", "B"])
        self.assertTrue(not first or not second)

    async def test_failed_delivery_can_be_claimed_again(self) -> None:
        await self.repository.claim(self.room_id, ["A"])
        self.assertTrue(await self.repository.record_result(self.room_id, "A", "failed", None, None, "send failed"))
        self.assertEqual((await self.delivery("A")).last_error, "send failed")
        self.assertEqual(await self.repository.claim(self.room_id, ["A"]), ["A"])
        row = await self.delivery("A")
        self.assertEqual((row.status, row.attempts), ("pending", 2))

    async def test_only_expired_pending_delivery_is_reclaimed(self) -> None:
        await self.repository.claim(self.room_id, ["expired", "recent"])
        async with self.sessions() as session, session.begin():
            await session.execute(
                update(SummaryDMDelivery)
                .where(SummaryDMDelivery.room_id == self.room_id, SummaryDMDelivery.recipient_id == "expired")
                .values(claimed_at=datetime.now(UTC) - timedelta(minutes=11))
            )
        self.assertEqual(await self.repository.claim(self.room_id, ["expired", "recent"]), ["expired"])
        self.assertEqual((await self.delivery("expired")).attempts, 2)
        self.assertEqual((await self.delivery("recent")).attempts, 1)

    async def test_sent_delivery_is_skipped(self) -> None:
        await self.repository.claim(self.room_id, ["A"])
        await self.repository.record_result(self.room_id, "A", "sent", "0", "456", None)
        self.assertEqual(await self.repository.claim(self.room_id, ["A"]), [])
        row = await self.delivery("A")
        self.assertEqual((row.channel_id, row.message_id), ("0", "456"))
        self.assertIsNotNone(row.sent_at)

    async def test_sent_result_cannot_be_overwritten_by_late_failed_result(self) -> None:
        await self.repository.claim(self.room_id, ["A"])
        await self.repository.record_result(self.room_id, "A", "sent", "123", "456", None)
        original = await self.delivery("A")
        recorded = await self.repository.record_result(self.room_id, "A", "failed", None, None, "late failure")
        self.assertFalse(recorded)
        row = await self.delivery("A")
        self.assertEqual((row.status, row.channel_id, row.message_id), ("sent", "123", "456"))
        self.assertEqual(row.sent_at, original.sent_at)
        self.assertIsNone(row.last_error)
        self.assertEqual(await self.repository.claim(self.room_id, ["A"]), [])

    async def test_attempt_limit_applies_to_failed_and_expired_pending(self) -> None:
        await self.repository.claim(self.room_id, ["failed", "expired"])
        async with self.sessions() as session, session.begin():
            await session.execute(
                update(SummaryDMDelivery)
                .where(SummaryDMDelivery.room_id == self.room_id)
                .values(attempts=4, claimed_at=datetime.now(UTC) - timedelta(minutes=11))
            )
        await self.repository.record_result(self.room_id, "failed", "failed", None, None, "send failed")
        self.assertEqual(await self.repository.claim(self.room_id, ["failed", "expired"]), ["expired", "failed"])
        for recipient in ("failed", "expired"):
            self.assertEqual((await self.delivery(recipient)).attempts, 5)
        # Results from the final permitted attempt can still be recorded.
        self.assertTrue(await self.repository.record_result(self.room_id, "failed", "failed", None, None, "send failed"))
        async with self.sessions() as session, session.begin():
            await session.execute(
                update(SummaryDMDelivery)
                .where(SummaryDMDelivery.room_id == self.room_id)
                .values(claimed_at=datetime.now(UTC) - timedelta(minutes=11))
            )
        self.assertEqual(await self.repository.claim(self.room_id, ["failed", "expired"]), [])
        self.assertTrue(await self.repository.record_result(self.room_id, "expired", "sent", "123", "456", None))

    async def test_claim_uses_configured_limits(self) -> None:
        self.repository.config = SummaryDMConfig(max_attempts=2, claim_timeout_minutes=20)
        await self.repository.claim(self.room_id, ["A"])
        async with self.sessions() as session, session.begin():
            await session.execute(
                update(SummaryDMDelivery)
                .where(SummaryDMDelivery.room_id == self.room_id)
                .values(claimed_at=datetime.now(UTC) - timedelta(minutes=11))
            )
        self.assertEqual(await self.repository.claim(self.room_id, ["A"]), [])
        self.repository.config.claim_timeout_minutes = 10
        self.assertEqual(await self.repository.claim(self.room_id, ["A"]), ["A"])
        await self.repository.record_result(self.room_id, "A", "failed", None, None, "send failed")
        self.assertEqual(await self.repository.claim(self.room_id, ["A"]), [])

    async def test_retry_transcription_preserves_delivery_history(self) -> None:
        async with self.sessions() as session, session.begin():
            session.add(Room(id=self.room_id))
            session.add(RoomSummary(id=self.room_id, room_id=self.room_id))
        await self.repository.claim(self.room_id, ["A"])
        await self.repository.record_result(self.room_id, "A", "sent", "123", "456", None)
        await PgTranscriptRepository().reset_room_transcription(str(self.room_id))
        async with self.sessions() as session:
            self.assertIsNone(await session.scalar(select(RoomSummary).where(RoomSummary.room_id == self.room_id)))
        self.assertEqual((await self.delivery("A")).status, "sent")
        self.assertEqual(await self.repository.claim(self.room_id, ["A"]), [])
