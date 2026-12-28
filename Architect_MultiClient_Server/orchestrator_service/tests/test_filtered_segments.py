"""Segments left out of the transcript are stored on the side, never in the transcript.

The PostgreSQL tests need SUMMARY_DM_TEST_DATABASE_URL to point to a test database.
"""

import importlib
import os
import unittest
import uuid
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from orchestrator_service.models.save_transcription_task import SaveTranscriptionTask
from orchestrator_service.services.postgresql.models import Base, FilteredSegment, Room, Track, TranscriptChunk
from orchestrator_service.services.postgresql.pg_transcript_repository import PgTranscriptRepository
from orchestrator_service.services.redis.redis_save_transcription_service import RedisSaveTranscriptionService

REPOSITORY_MODULE = "orchestrator_service.services.postgresql.pg_transcript_repository"
TRACK_ID = "track-1"
METADATA = {"avg_logprob": -0.4, "rerun": True, "words": [{"word": "xin", "probability": 0.31}]}


def segment(start: float, content: str, **extra: str | float) -> dict[str, Any]:  # type: ignore[explicit-any]
    return {"start": start, "end": start + 1.0, "text": content, "metadata": METADATA, **extra}


CLEAN = segment(0.0, "ok em làm xong rồi")
SPAM = segment(5.0, "hãy đăng ký kênh", filter_reason="fuzzy", filter_score=1.0)
LOOP = segment(9.0, "vâng vâng vâng", filter_reason="loop")


def save_task(  # type: ignore[explicit-any]
    segments: list[dict[str, Any]], dropped: list[dict[str, Any]] | None = None
) -> SaveTranscriptionTask:
    return SaveTranscriptionTask(
        track_ref_id=TRACK_ID,
        segments=segments,
        chunk_index=0,
        start_time=0.0,
        end_time=10.0,
        item_count=len(segments),
        is_final=False,
        dropped_segments=dropped or [],
    )


def as_stream_message(task: SaveTranscriptionTask) -> dict[bytes, bytes]:
    return {key.encode(): value.encode() for key, value in task.to_dict().items()}


class SaveTaskMessageTest(unittest.TestCase):
    def test_dropped_segments_survive_being_queued_again(self) -> None:
        first = SaveTranscriptionTask.from_stream_message("1-0", as_stream_message(save_task([CLEAN], [LOOP])))
        second = SaveTranscriptionTask.from_stream_message("2-0", as_stream_message(first))

        self.assertEqual(second.dropped_segments, [LOOP])
        self.assertEqual(second.segments, [CLEAN])

    def test_message_from_an_older_stt_version(self) -> None:
        message = as_stream_message(save_task([CLEAN]))

        self.assertNotIn(b"dropped_segments", message)
        self.assertEqual(SaveTranscriptionTask.from_stream_message("1-0", message).dropped_segments, [])


class SaveFilteredSegmentsStepTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.service = object.__new__(RedisSaveTranscriptionService.__wrapped__)
        self.service._redis_service = AsyncMock()
        self.service._pg_repo = AsyncMock()
        self.service._hallucination_filter = AsyncMock()
        self.service._local_stats = {"batches_failed": 0, "batches_processed": 0, "total_segments_saved": 0}

    async def test_filtered_segment_is_stored_apart_from_the_transcript(self) -> None:
        self.service._hallucination_filter.filter_segments_async.return_value = ([CLEAN], [SPAM])
        task = save_task([CLEAN, SPAM])

        self.assertTrue(await self.service._process_save_task(task))

        self.service._pg_repo.save_filtered_segments.assert_awaited_once_with(TRACK_ID, "orchestrator", [SPAM])
        self.service._pg_repo.append_transcript_chunk.assert_awaited_once_with(
            track_ref_id=TRACK_ID, new_segments=[CLEAN]
        )
        self.service._redis_service.acknowledge.assert_awaited_once_with(task)

    async def test_transcript_is_saved_when_storing_filtered_segments_fails(self) -> None:
        self.service._hallucination_filter.filter_segments_async.return_value = ([CLEAN], [SPAM])
        self.service._pg_repo.save_filtered_segments.return_value = False
        task = save_task([CLEAN, SPAM], [LOOP])

        self.assertTrue(await self.service._process_save_task(task))

        self.service._pg_repo.append_transcript_chunk.assert_awaited_once()
        self.service._redis_service.acknowledge.assert_awaited_once_with(task)
        self.service._redis_service.reject.assert_not_awaited()

    async def test_batch_with_only_dropped_segments(self) -> None:
        task = save_task([], [LOOP])

        self.assertTrue(await self.service._process_save_task(task))

        self.service._pg_repo.save_filtered_segments.assert_awaited_once_with(TRACK_ID, "stt", [LOOP])
        self.service._pg_repo.append_transcript_chunk.assert_not_awaited()
        self.service._redis_service.acknowledge.assert_awaited_once_with(task)


class SaveFilteredSegmentsFailureTest(unittest.IsolatedAsyncioTestCase):
    async def test_failure_is_a_warning_without_the_text(self) -> None:
        broken = MagicMock(side_effect=RuntimeError(f"row: {SPAM['text']}"))
        with (
            patch(f"{REPOSITORY_MODULE}.get_session_factory", return_value=broken),
            patch(f"{REPOSITORY_MODULE}.logger") as logger,
        ):
            self.assertFalse(await PgTranscriptRepository().save_filtered_segments(TRACK_ID, "stt", [SPAM]))

        logger.error.assert_not_called()  # ERROR is sent to the notification webhook
        self.assertNotIn(SPAM["text"], logger.warning.call_args.args[0])


DATABASE_URL = os.getenv("SUMMARY_DM_TEST_DATABASE_URL")


# On CI (CI=true) a missing URL must fail the job instead of skipping silently.
@unittest.skipUnless(DATABASE_URL or os.getenv("CI"), "Requires a PostgreSQL test database")
class FilteredSegmentsDatabaseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.schema = "filtered_segments_test_" + uuid.uuid4().hex
        self.engine = create_async_engine(
            os.environ["SUMMARY_DM_TEST_DATABASE_URL"],
            connect_args={"server_settings": {"search_path": self.schema}},
        )
        self.addAsyncCleanup(self.cleanup_database)
        async with self.engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
            tables = [table for table in Base.metadata.sorted_tables if table.name != "filtered_segments"]
            await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
            await connection.run_sync(self.migrate, "upgrade")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        replacement = patch(f"{REPOSITORY_MODULE}.get_session_factory", return_value=self.sessions)
        replacement.start()
        self.addCleanup(replacement.stop)
        self.repository = PgTranscriptRepository()

    @staticmethod
    def migrate(connection: Connection, direction: str) -> None:
        migration: ModuleType = importlib.import_module(
            "orchestrator_service.migrations_pg.versions.011_add_filtered_segments"
        )
        with Operations.context(MigrationContext.configure(connection)):
            getattr(migration, direction)()

    async def cleanup_database(self) -> None:
        try:
            async with self.engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE'))
        finally:
            await self.engine.dispose()

    async def stored(self) -> list[FilteredSegment]:
        async with self.sessions() as session:
            return list((await session.scalars(select(FilteredSegment).order_by(FilteredSegment.start_time))).all())

    async def test_row_holds_the_reason_and_the_word_probabilities(self) -> None:
        self.assertTrue(await self.repository.save_filtered_segments(TRACK_ID, "orchestrator", [SPAM]))

        (row,) = await self.stored()
        self.assertEqual(
            (row.track_ref_id, row.source, row.filter_reason, row.filter_score, row.start_time, row.end_time, row.text),
            (TRACK_ID, "orchestrator", "fuzzy", 1.0, 5.0, 6.0, SPAM["text"]),
        )
        self.assertEqual(row.segment_metadata, METADATA)
        self.assertIsNotNone(row.created_at)

    async def test_saving_a_batch_twice_updates_the_rows(self) -> None:
        await self.repository.save_filtered_segments(TRACK_ID, "orchestrator", [SPAM])
        again = {**SPAM, "text": "đăng ký kênh nhé"}
        await self.repository.save_filtered_segments(TRACK_ID, "orchestrator", [again])

        self.assertEqual([row.text for row in await self.stored()], ["đăng ký kênh nhé"])

    async def test_same_span_twice_in_one_batch(self) -> None:
        again = {**LOOP, "text": "dạ dạ dạ"}
        self.assertTrue(await self.repository.save_filtered_segments(TRACK_ID, "stt", [LOOP, again]))

        self.assertEqual([row.text for row in await self.stored()], ["dạ dạ dạ"])

    async def test_same_span_from_both_services_is_two_rows(self) -> None:
        await self.repository.save_filtered_segments(TRACK_ID, "stt", [SPAM])
        await self.repository.save_filtered_segments(TRACK_ID, "orchestrator", [SPAM])

        self.assertEqual(sorted(row.source for row in await self.stored()), ["orchestrator", "stt"])

    async def test_reset_deletes_only_the_rows_of_that_room(self) -> None:
        room, other_room = uuid.uuid4(), uuid.uuid4()
        async with self.sessions() as session, session.begin():
            session.add_all([Room(id=room), Room(id=other_room)])
            session.add_all([Track(id=TRACK_ID, room_ref_id=room), Track(id="track-2", room_ref_id=other_room)])
        for track in (TRACK_ID, "track-2"):
            await self.repository.save_filtered_segments(track, "stt", [LOOP])
            await self.repository.append_transcript_chunk(track, [CLEAN])

        await self.repository.reset_room_transcription(str(room))

        self.assertEqual([row.track_ref_id for row in await self.stored()], ["track-2"])
        async with self.sessions() as session:
            self.assertEqual(list(await session.scalars(select(TranscriptChunk.track_ref_id))), ["track-2"])

    async def test_model_matches_the_migration_and_downgrade_removes_the_table(self) -> None:
        def columns(connection: Connection) -> dict[str, bool]:
            return {c["name"]: c["nullable"] for c in inspect(connection).get_columns("filtered_segments")}

        async with self.engine.begin() as connection:
            table = FilteredSegment.__table__
            self.assertEqual(
                await connection.run_sync(columns), {column.name: column.nullable for column in table.columns}
            )
            await connection.run_sync(self.migrate, "downgrade")
            self.assertFalse(await connection.run_sync(lambda sync: inspect(sync).has_table("filtered_segments")))


if __name__ == "__main__":
    unittest.main()
