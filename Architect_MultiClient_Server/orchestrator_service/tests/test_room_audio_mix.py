"""Full-room audio mix, orchestrator side.

- playable_derivative: which file of a track is playable (new / legacy / raw PCM / no bucket).
- RoomAudioMixService.prepare_mix_input: timeline origin, offsets, completed vs partial input.
- PgTranscriptRepository.apply_room_audio_mix_event: the SQL guard (PostgreSQL integration,
  set ROOM_AUDIO_MIX_TEST_DATABASE_URL -- or SUMMARY_DM_TEST_DATABASE_URL -- to a test database).
"""

import os
import unittest
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from orchestrator_service.services.postgresql.models import Base, Room, Track
from orchestrator_service.services.postgresql.pg_transcript_repository import PgTranscriptRepository
from orchestrator_service.services.room_audio_mix_service import MixInputError, RoomAudioMixService
from orchestrator_service.utils.playable_audio import PlayableAudio, playable_derivative

ROOM = "5d307e67-c3e0-4881-9052-5be6f462b297"
T0 = 1_790_761_004_335_105_024


def new_track(track_id: str, start_ns: int | None, *, bucket: str = "call-recordings") -> Track:
    """Recorded after #316: the original capture is the playable Ogg."""
    key = f"{ROOM}/{track_id}-mic-audio-abc123.ogg"
    return Track(id=track_id, status="completed", audio_info={
        "filename": key, "location": f"s3://{bucket}/{key}",
        "started_at_ns": None if start_ns is None else str(start_ns),
    })


def legacy_track(track_id: str, start_ns: int, *, derivative_bucket: str | None = None,
                 with_derivative: bool = True) -> Track:
    """Recorded before #316: raw .pcm original, playable Ogg in derivative_object_key."""
    raw = f"{ROOM}/{track_id}-mic-audio-abc123.pcm"
    audio_info: dict[str, str] = {"filename": raw, "location": f"s3://raw-bucket/{raw}",
                                  "started_at_ns": str(start_ns)}
    if with_derivative:
        audio_info["derivative_object_key"] = raw[: -len(".pcm")] + ".ogg"
        if derivative_bucket:
            audio_info["derivative_bucket"] = derivative_bucket
    return Track(id=track_id, status="completed", audio_info=audio_info)


def failed_track(track_id: str) -> Track:
    """recording.failed: no audio_info at all."""
    return Track(id=track_id, status="failed", audio_info=None)


class PlayableDerivativeTest(unittest.TestCase):
    def test_new_track_plays_its_original_ogg(self) -> None:
        track = new_track("a", T0)
        self.assertEqual(playable_derivative(track), PlayableAudio(
            object_key=f"{ROOM}/a-mic-audio-abc123.ogg", bucket="call-recordings"))

    def test_legacy_track_plays_its_derivative(self) -> None:
        self.assertEqual(playable_derivative(legacy_track("b", T0, derivative_bucket="derivative-bucket")),
                         PlayableAudio(object_key=f"{ROOM}/b-mic-audio-abc123.ogg", bucket="derivative-bucket"))
        # Handled before derivative_bucket was stored: bucket of the raw capture's location.
        playable = playable_derivative(legacy_track("c", T0))
        assert playable is not None
        self.assertEqual(playable.bucket, "raw-bucket")

    def test_raw_pcm_is_not_playable(self) -> None:
        self.assertIsNone(playable_derivative(legacy_track("d", T0, with_derivative=False)))

    def test_without_any_audio_file(self) -> None:
        self.assertIsNone(playable_derivative(failed_track("e")))
        self.assertIsNone(playable_derivative(Track(id="f", audio_info={"started_at_ns": str(T0)})))

    def test_without_bucket_the_key_is_kept_but_bucket_is_none(self) -> None:
        track = new_track("g", T0)
        assert track.audio_info is not None
        del track.audio_info["location"]
        self.assertEqual(playable_derivative(track),
                         PlayableAudio(object_key=f"{ROOM}/g-mic-audio-abc123.ogg", bucket=None))


class PrepareMixInputTest(unittest.IsolatedAsyncioTestCase):
    def service(self, tracks: list[Track]) -> RoomAudioMixService:
        repo = MagicMock(spec=PgTranscriptRepository)
        repo.get_tracks_by_room = AsyncMock(return_value=tracks)
        return RoomAudioMixService(pg_repo=repo)

    async def test_t0_is_the_earliest_selected_start_and_offsets_are_relative_to_it(self) -> None:
        mix_input = await self.service([
            new_track("late", T0 + 3_500_000_000),
            legacy_track("legacy", T0 + 1_000_000_000, derivative_bucket="call-recordings"),
            new_track("first", T0 + 250_000_000),
        ]).prepare_mix_input(ROOM)
        assert mix_input is not None
        self.assertEqual(mix_input.start_ns, str(T0 + 250_000_000))
        self.assertEqual([(t["track_id"], t["offset_ns"]) for t in mix_input.tracks],
                         [("late", 3_250_000_000), ("legacy", 750_000_000), ("first", 0)])
        self.assertEqual(mix_input.tracks[1]["object_key"], f"{ROOM}/legacy-mic-audio-abc123.ogg")

    async def test_every_track_playable_is_completed_input(self) -> None:
        mix_input = await self.service([new_track("a", T0), new_track("b", T0 + 1)]).prepare_mix_input(ROOM)
        assert mix_input is not None
        # The worker reports "completed" exactly when len(tracks) == total_tracks.
        self.assertEqual((len(mix_input.tracks), mix_input.total_tracks), (2, 2))

    async def test_unplayable_tracks_make_partial_input_and_do_not_move_t0(self) -> None:
        mix_input = await self.service([
            failed_track("failed"),
            legacy_track("raw-only", T0, with_derivative=False),  # earlier, but not playable
            new_track("a", T0 + 2_000_000_000),
        ]).prepare_mix_input(ROOM)
        assert mix_input is not None
        self.assertEqual((len(mix_input.tracks), mix_input.total_tracks), (1, 3))  # -> "partial"
        self.assertEqual(mix_input.start_ns, str(T0 + 2_000_000_000))
        self.assertEqual(mix_input.tracks[0]["offset_ns"], 0)

    async def test_nothing_to_mix(self) -> None:
        self.assertIsNone(await self.service([]).prepare_mix_input(ROOM))
        self.assertIsNone(await self.service([failed_track("x")]).prepare_mix_input(ROOM))

    async def test_a_playable_track_is_never_dropped_silently(self) -> None:
        no_bucket = new_track("no-bucket", T0)
        assert no_bucket.audio_info is not None
        del no_bucket.audio_info["location"]
        for broken in (new_track("no-start", None), no_bucket):
            with self.subTest(track=broken.id), self.assertRaises(MixInputError):
                await self.service([new_track("a", T0), broken]).prepare_mix_input(ROOM)


TEST_DATABASE_URL = os.getenv("ROOM_AUDIO_MIX_TEST_DATABASE_URL") or os.getenv("SUMMARY_DM_TEST_DATABASE_URL")


@unittest.skipUnless(TEST_DATABASE_URL, "Requires a PostgreSQL test database")
class ApplyRoomAudioMixEventGuardTest(unittest.IsolatedAsyncioTestCase):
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
        sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        replacement = patch(
            "orchestrator_service.services.postgresql.pg_transcript_repository.get_session_factory",
            return_value=sessions,
        )
        replacement.start()
        self.addCleanup(replacement.stop)
        self.sessions = sessions
        self.repo = PgTranscriptRepository()
        self.room_id = str(uuid.uuid4())
        async with sessions() as session, session.begin():
            session.add(Room(id=uuid.UUID(self.room_id), room_name="review", status="final_room"))
        self.assertTrue(await self.repo.init_room_full_audio_info(
            self.room_id, job_id="job-1", status="pending", start_ns=str(T0)))

    async def cleanup_database(self) -> None:
        try:
            async with self.engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE'))
        finally:
            await self.engine.dispose()

    async def apply(
        self, job_id: str, status: str, *, filename: str | None = None, duration_sec: float | None = None,
    ) -> bool:
        return await self.repo.apply_room_audio_mix_event(
            self.room_id, job_id=job_id, status=status, filename=filename, start_ns=None, duration_sec=duration_sec,
        )

    async def info(self) -> dict[str, object]:
        async with self.sessions() as session:
            room = await session.get(Room, uuid.UUID(self.room_id))
            assert room is not None and room.full_audio_info is not None
            return room.full_audio_info

    async def test_event_of_an_older_job_is_ignored(self) -> None:
        self.assertFalse(await self.apply("old-job", "completed", filename="old.ogg"))
        self.assertEqual((await self.info())["status"], "pending")
        # A new job replaces the one on record: the previous job's events stop matching.
        await self.repo.init_room_full_audio_info(self.room_id, job_id="job-2", status="pending", start_ns=str(T0))
        self.assertFalse(await self.apply("job-1", "completed"))
        self.assertTrue(await self.apply("job-2", "completed", filename=f"{ROOM}/full-audio.ogg"))

    async def test_terminal_status_is_final(self) -> None:
        self.assertTrue(await self.apply("job-1", "processing"))
        self.assertTrue(await self.apply("job-1", "processing"))  # each retry re-reports it
        self.assertTrue(await self.apply("job-1", "partial", filename=f"{ROOM}/full-audio.ogg", duration_sec=7.5))
        for status in ("processing", "completed", "failed"):
            with self.subTest(status=status):
                self.assertFalse(await self.apply("job-1", status))
        info = await self.info()
        self.assertEqual((info["status"], info["filename"], info["duration_sec"]),
                         ("partial", f"{ROOM}/full-audio.ogg", 7.5))
        self.assertEqual((info["job_id"], info["start_ns"]), ("job-1", str(T0)))  # kept by the JSONB merge

    async def test_unknown_room_is_ignored(self) -> None:
        self.assertFalse(await self.repo.apply_room_audio_mix_event(
            str(uuid.uuid4()), job_id="job-1", status="completed", filename=None, start_ns=None, duration_sec=None))


if __name__ == "__main__":
    unittest.main()
