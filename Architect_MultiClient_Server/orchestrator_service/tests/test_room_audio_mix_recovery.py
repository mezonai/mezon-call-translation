"""Full-room audio mix recovery, orchestrator side.

- RoomAudioMixService.retry and POST /rooms/id/{room_id}/retry-full-audio: manual re-run.
- RecordingEventService.handle_room_audio_mix_event: alert on "failed", unreadable/skipped tracks.
- PgTranscriptRepository.apply_room_audio_mix_event stores unreadable/skipped tracks (PostgreSQL
  integration, set ROOM_AUDIO_MIX_TEST_DATABASE_URL -- or SUMMARY_DM_TEST_DATABASE_URL).
"""

import os
import re
import unittest
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from orchestrator_service.api.v2.endpoints import room_api
from orchestrator_service.models.recording_event_models import RoomAudioMixEventRequest
from orchestrator_service.services import recording_event_service
from orchestrator_service.services.postgresql.models import Base, Room, Track
from orchestrator_service.services.postgresql.pg_transcript_repository import PgTranscriptRepository
from orchestrator_service.services.room_audio_mix_service import MixRetryConflictError, RoomAudioMixService
from orchestrator_service.tests.test_room_audio_mix import ROOM, T0, failed_track, new_track
from orchestrator_service.tests.test_room_error_logs import RECORDING_ALERT


def room(full_audio_status: str | None, *, recordings_done: bool = True) -> Room:
    return Room(
        id=uuid.UUID(ROOM), room_name="review", status="final_room",
        record_notified_at=datetime.now(UTC) if recordings_done else None,
        full_audio_info=None if full_audio_status is None else {"job_id": "old-job", "status": full_audio_status},
    )


class RetryTest(unittest.IsolatedAsyncioTestCase):
    def service(self, room_row: Room | None, tracks: list[Track]) -> RoomAudioMixService:
        self.repo = MagicMock(spec=PgTranscriptRepository)
        self.repo.get_room_by_id = AsyncMock(return_value=room_row)
        self.repo.get_tracks_by_room = AsyncMock(return_value=tracks)
        self.repo.init_room_full_audio_info = AsyncMock(return_value=True)
        self.producer = MagicMock()
        self.producer.enqueue = AsyncMock()
        service = RoomAudioMixService(pg_repo=self.repo)
        service._get_producer = AsyncMock(return_value=self.producer)  # type: ignore[method-assign]
        return service

    async def test_failed_room_gets_a_new_job_carrying_skip_unreadable(self) -> None:
        service = self.service(room("failed"), [new_track("a", T0), new_track("b", T0 + 1)])
        job_id = await service.retry(ROOM, skip_unreadable=True)
        task = self.producer.enqueue.call_args.args[0]
        self.assertEqual(job_id, task.task_id)
        self.assertTrue(task.skip_unreadable)
        self.assertEqual(task.to_dict()["skip_unreadable"], "1")
        # The new job_id replaces "old-job", so the old job's late events stop matching.
        kwargs = self.repo.init_room_full_audio_info.call_args.kwargs
        self.assertEqual((kwargs["job_id"], kwargs["status"]), (job_id, "pending"))

    async def test_rooms_without_any_mix_yet_and_finished_rooms_can_be_rerun(self) -> None:
        for status in (None, "completed", "partial"):
            with self.subTest(status=status):
                service = self.service(room(status), [new_track("a", T0)])
                self.assertIsNotNone(await service.retry(ROOM))
                self.assertFalse(self.producer.enqueue.call_args.args[0].skip_unreadable)

    async def test_refused_while_a_job_is_queued_or_running_or_recordings_not_done(self) -> None:
        for room_row in (room("pending"), room("processing"), room(None, recordings_done=False)):
            with self.subTest(status=(room_row.full_audio_info or {}).get("status")), \
                    self.assertRaises(MixRetryConflictError):
                await self.service(room_row, [new_track("a", T0)]).retry(ROOM)
            self.producer.enqueue.assert_not_called()

    async def test_unknown_room(self) -> None:
        with self.assertRaises(LookupError):
            await self.service(None, []).retry(ROOM)

    async def test_nothing_to_mix_returns_none_and_marks_failed(self) -> None:
        service = self.service(room("failed"), [failed_track("x")])
        self.assertIsNone(await service.retry(ROOM))
        self.assertEqual(self.repo.init_room_full_audio_info.call_args.kwargs["status"], "failed")


class RetryApiTest(unittest.TestCase):
    def setUp(self) -> None:
        app = FastAPI()
        app.include_router(room_api.router)
        self.client = TestClient(app)
        self.retry = AsyncMock(return_value="job-2")
        for patcher in (
            patch.object(room_api, "get_room_audio_mix_service", return_value=MagicMock(retry=self.retry)),
            patch("orchestrator_service.auth.transcript_auth.API_SECRET", "internal-secret"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.url = f"/rooms/id/{ROOM}/retry-full-audio"
        self.auth = {"Authorization": "Bearer internal-secret"}

    def test_requires_the_internal_key(self) -> None:
        self.assertEqual(self.client.post(self.url).status_code, 401)
        self.assertEqual(self.client.post(self.url, headers={"Authorization": "Bearer wrong"}).status_code, 401)
        self.retry.assert_not_called()

    def test_returns_the_new_job_id(self) -> None:
        response = self.client.post(self.url + "?skip_unreadable=true", headers=self.auth)
        self.assertEqual((response.status_code, response.json()), (200, {"status": "ok", "job_id": "job-2"}))
        self.assertEqual(self.retry.call_args.args, (ROOM,))
        self.assertTrue(self.retry.call_args.kwargs["skip_unreadable"])

    def test_error_mapping(self) -> None:
        for side_effect, status in ((LookupError("no room"), 404), (MixRetryConflictError("busy"), 409), (None, 422)):
            with self.subTest(status=status):
                self.retry.side_effect = side_effect
                self.retry.return_value = None
                self.assertEqual(self.client.post(self.url, headers=self.auth).status_code, status)


class MixEventTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        with patch.object(recording_event_service, "PgTranscriptRepository"), \
                patch.object(recording_event_service, "PgTrackRepository"), \
                patch.object(recording_event_service, "TranscriptionService"):
            self.service = recording_event_service.RecordingEventService()
        self.repo = MagicMock()
        self.repo.apply_room_audio_mix_event = AsyncMock(return_value=True)
        self.repo.get_room_by_id = AsyncMock(return_value=room("failed"))
        self.service.pg_repo = self.repo
        push = patch.object(recording_event_service.metadata_channel, "push_room_full_audio_done", AsyncMock())
        push.start()
        self.addCleanup(push.stop)

    def event(self, status: str, **fields: list[str]) -> RoomAudioMixEventRequest:
        return RoomAudioMixEventRequest(event="room_audio_mix.updated", room_id=ROOM, job_id="job-1",
                                        status=status, **fields)  # type: ignore[arg-type]

    async def test_failed_raises_an_alert_naming_the_unreadable_tracks(self) -> None:
        with self.assertLogs(recording_event_service.logger, level="ERROR") as logs:
            await self.service.handle_room_audio_mix_event(self.event("failed", unreadable_tracks=["b", "c"]))
        record = logs.records[-1]
        self.assertIn("unreadable_tracks=b, c", record.getMessage())
        self.assertIn(f"/rooms/id/{ROOM}/retry-full-audio", record.getMessage())
        self.assertEqual(re.findall(RECORDING_ALERT, record.getMessage()), [("Room audio mix failed", ROOM)])
        self.assertEqual(self.repo.apply_room_audio_mix_event.call_args.kwargs["unreadable_tracks"], ["b", "c"])

    async def test_partial_with_skipped_tracks_is_stored_and_logged_without_alert(self) -> None:
        with self.assertLogs(recording_event_service.logger, level="WARNING") as logs:
            await self.service.handle_room_audio_mix_event(self.event("partial", skipped_tracks=["b"]))
        self.assertTrue(all(r.levelname == "WARNING" for r in logs.records))
        self.assertEqual(self.repo.apply_room_audio_mix_event.call_args.kwargs["skipped_tracks"], ["b"])

    async def test_stale_failed_event_raises_no_alert(self) -> None:
        self.repo.apply_room_audio_mix_event = AsyncMock(return_value=False)
        with self.assertNoLogs(recording_event_service.logger, level="ERROR"):
            await self.service.handle_room_audio_mix_event(self.event("failed", unreadable_tracks=["b"]))


TEST_DATABASE_URL = os.getenv("ROOM_AUDIO_MIX_TEST_DATABASE_URL") or os.getenv("SUMMARY_DM_TEST_DATABASE_URL")


@unittest.skipUnless(TEST_DATABASE_URL, "Requires a PostgreSQL test database")
class StoredTrackListsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        assert TEST_DATABASE_URL is not None
        self.schema = "room_audio_mix_test_" + uuid.uuid4().hex
        self.engine = create_async_engine(
            TEST_DATABASE_URL, connect_args={"server_settings": {"search_path": self.schema}},
        )
        self.addAsyncCleanup(self.cleanup_database)
        async with self.engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
            rooms = Base.metadata.tables["rooms"]
            await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[rooms]))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        replacement = patch(
            "orchestrator_service.services.postgresql.pg_transcript_repository.get_session_factory",
            return_value=self.sessions,
        )
        replacement.start()
        self.addCleanup(replacement.stop)
        self.repo = PgTranscriptRepository()
        self.room_id = str(uuid.uuid4())
        async with self.sessions() as session, session.begin():
            session.add(Room(id=uuid.UUID(self.room_id), room_name="review", status="final_room"))
        await self.repo.init_room_full_audio_info(self.room_id, job_id="job-1", status="pending", start_ns=str(T0))

    async def cleanup_database(self) -> None:
        try:
            async with self.engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE'))
        finally:
            await self.engine.dispose()

    async def info(self) -> dict[str, object]:
        async with self.sessions() as session:
            room_row = await session.get(Room, uuid.UUID(self.room_id))
            assert room_row is not None and room_row.full_audio_info is not None
            return room_row.full_audio_info

    async def test_unreadable_and_skipped_tracks_are_stored(self) -> None:
        self.assertTrue(await self.repo.apply_room_audio_mix_event(
            self.room_id, job_id="job-1", status="failed", filename=None, start_ns=None, duration_sec=None,
            unreadable_tracks=["b", "c"]))
        info = await self.info()
        self.assertEqual((info["status"], info["unreadable_tracks"], info["skipped_tracks"]), ("failed", ["b", "c"], None))
        await self.repo.init_room_full_audio_info(self.room_id, job_id="job-2", status="pending", start_ns=str(T0))
        self.assertTrue(await self.repo.apply_room_audio_mix_event(
            self.room_id, job_id="job-2", status="partial", filename=f"{ROOM}/full-audio.ogg", start_ns=None,
            duration_sec=3.0, skipped_tracks=["b"]))
        info = await self.info()
        self.assertEqual((info["status"], info["skipped_tracks"]), ("partial", ["b"]))


if __name__ == "__main__":
    unittest.main()
