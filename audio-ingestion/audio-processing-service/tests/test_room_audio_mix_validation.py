"""Room audio mix worker: task validation (_validate_task) and the final status it reports.

Stdlib only (ffmpeg/ffprobe, MinIO and the orchestrator are faked):
    cd audio-ingestion/audio-processing-service
    python -m unittest discover -s tests -p "test_room_audio_mix_validation.py"
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from audio_processing_service.config import Config  # noqa: E402
from audio_processing_service.models.room_audio_mix_task import RoomAudioMixStreamTask  # noqa: E402
from audio_processing_service.services import room_audio_mix_processor as module  # noqa: E402
from audio_processing_service.services.room_audio_mix_processor import (  # noqa: E402
    NonRetriableMixError,
    RoomAudioMixProcessor,
)

ROOM_ID = "6f1c2b9a-3d4e-4f5a-8b6c-7d8e9f0a1b2c"


def make_track(track_id="a", **overrides):
    track = {"track_id": track_id, "bucket": "call-recordings",
             "object_key": f"{ROOM_ID}/{track_id}.ogg", "offset_ns": 0}
    track.update(overrides)
    return track


def make_task(*, tracks=None, total_tracks=None, **overrides):
    tracks = [make_track("a"), make_track("b", offset_ns=3_000_000_000)] if tracks is None else tracks
    fields = dict(task_id="mix-1", message_id="1-0", room_id=ROOM_ID, start_ns="1790761004335105024",
                  tracks=tracks, total_tracks=len(tracks) if total_tracks is None else total_tracks)
    fields.update(overrides)
    return RoomAudioMixStreamTask(**fields)


class ValidateTaskTest(unittest.TestCase):
    validate = staticmethod(RoomAudioMixProcessor._validate_task)

    def test_valid_task_passes(self):
        self.validate(make_task())
        self.validate(make_task(total_tracks=5))  # fewer selected than the room has: "partial", still valid

    def test_malformed_task_is_rejected(self):
        cases = {
            "room_id not a UUID": make_task(room_id="room-1"),
            "room_id path traversal": make_task(room_id="../other-room"),
            "start_ns empty": make_task(start_ns=""),
            "start_ns not decimal": make_task(start_ns="-5"),
            "start_ns zero": make_task(start_ns="0"),
            "no tracks": make_task(tracks=[]),
            "total_tracks < tracks": make_task(total_tracks=1),
            "track not an object": make_task(tracks=["a.ogg"]),
            "track_id missing": make_task(tracks=[make_track(track_id="")]),
            "track_id duplicated": make_task(tracks=[make_track("a"), make_track("a")]),
            "bucket empty": make_task(tracks=[make_track(bucket="")]),
            "object_key absolute": make_task(tracks=[make_track(object_key=f"/{ROOM_ID}/a.ogg")]),
            "object_key with ..": make_task(tracks=[make_track(object_key=f"{ROOM_ID}/../x/a.ogg")]),
            "object_key empty": make_task(tracks=[make_track(object_key="")]),
            "offset_ns negative": make_task(tracks=[make_track(offset_ns=-1)]),
            "offset_ns bool": make_task(tracks=[make_track(offset_ns=True)]),
            "offset_ns float": make_task(tracks=[make_track(offset_ns=1.5)]),
            "offset_ns missing": make_task(tracks=[{k: v for k, v in make_track().items() if k != "offset_ns"}]),
        }
        for name, task in cases.items():
            with self.subTest(name), self.assertRaises((TypeError, ValueError)):
                self.validate(task)


class ProcessTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = Config()
        self.storage = AsyncMock()
        self.reporter = AsyncMock()

        async def download(bucket, key, path):
            path.write_bytes(b"ogg")

        async def mix(tracks, output_path, config, **kwargs):
            output_path.write_bytes(b"mixed")

        self.storage.download_to_file.side_effect = download
        self.mix = AsyncMock(side_effect=mix)
        for name, fake in (("mix_ogg_tracks", self.mix), ("probe_ogg_duration", AsyncMock(return_value=6.0))):
            patcher = patch.object(module, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def statuses(self):
        return [c.kwargs["status"] for c in self.reporter.report_room_audio_mix_updated.call_args_list]

    async def process(self, task):
        await RoomAudioMixProcessor(self.config, self.storage, self.reporter).process(task)

    async def test_malformed_task_fails_at_once_without_touching_storage(self):
        with self.assertLogs(module.logger, level="ERROR"), self.assertRaises(NonRetriableMixError):
            await self.process(make_task(room_id="not-a-uuid"))  # first attempt, retry_count=0
        self.assertEqual(self.statuses(), ["failed"])
        self.storage.download_to_file.assert_not_called()
        self.mix.assert_not_called()

    async def test_reports_completed_when_every_track_of_the_room_is_mixed(self):
        await self.process(make_task())
        self.assertEqual(self.statuses(), ["processing", "completed"])
        final = self.reporter.report_room_audio_mix_updated.call_args.kwargs
        self.assertEqual((final["filename"], final["duration_sec"]), (f"{ROOM_ID}/full-audio.ogg", 6.0))

    async def test_reports_partial_when_the_room_has_tracks_that_were_not_selected(self):
        await self.process(make_task(total_tracks=3))
        self.assertEqual(self.statuses(), ["processing", "partial"])


if __name__ == "__main__":
    unittest.main()
