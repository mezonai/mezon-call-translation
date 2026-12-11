"""Room audio mix worker: unreadable tracks, the skip_unreadable manual retry, and the
mix timeline when a track has a hole in the middle.

Stdlib only; the timeline test also needs ffmpeg/ffprobe on PATH (skipped otherwise):
    cd audio-ingestion/audio-processing-service
    python -m unittest discover -s tests -p "test_room_audio_mix_*.py"
"""

import array
import asyncio
import math
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from audio_processing_service.config import Config, TranscodeConfig  # noqa: E402
from audio_processing_service.infra.transcoder import MixTrack, mix_ogg_tracks  # noqa: E402
from audio_processing_service.models.room_audio_mix_task import RoomAudioMixStreamTask  # noqa: E402
from audio_processing_service.services import room_audio_mix_processor as module  # noqa: E402
from audio_processing_service.services.room_audio_mix_processor import (  # noqa: E402
    RoomAudioMixProcessor,
    UnreadableTracksError,
)

ROOM_ID = "6f1c2b9a-3d4e-4f5a-8b6c-7d8e9f0a1b2c"
TRACKS = ("a", "b", "c")


def make_task(*, retry_count=0, skip_unreadable=False, total_tracks=3):
    tracks = [{"track_id": t, "bucket": "call-recordings", "object_key": f"{ROOM_ID}/{t}.ogg",
               "offset_ns": i * 1_000_000_000} for i, t in enumerate(TRACKS)]
    return RoomAudioMixStreamTask(task_id="mix-1", message_id="1-0", room_id=ROOM_ID,
                                  start_ns="1790761004335105024", tracks=tracks, total_tracks=total_tracks,
                                  retry_count=retry_count, skip_unreadable=skip_unreadable)


class TaskMessageTest(unittest.TestCase):
    def test_skip_unreadable_round_trips_and_defaults_to_false(self):
        for flag in (False, True):
            data = {k.encode(): str(v).encode() for k, v in make_task(skip_unreadable=flag).to_dict().items()}
            data[b"created_at"] = b"0"
            self.assertIs(RoomAudioMixStreamTask.from_stream_message("1-0", data).skip_unreadable, flag)
        del data[b"skip_unreadable"]  # message queued by an orchestrator without the flag
        self.assertFalse(RoomAudioMixStreamTask.from_stream_message("1-0", data).skip_unreadable)


class UnreadableTracksTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = Config()
        self.config.redis.max_retries = 3
        self.unreadable = {"b", "c"}
        self.storage = AsyncMock()
        self.reporter = AsyncMock()

        async def download(bucket, key, path):
            if Path(key).stem in self.unreadable:
                raise FileNotFoundError(f"NoSuchKey: {key}")
            path.write_bytes(b"ogg")

        async def mix(tracks, output_path, config, **kwargs):
            output_path.write_bytes(b"mixed")

        self.storage.download_to_file.side_effect = download
        self.mix = AsyncMock(side_effect=mix)
        for name, fake in (("mix_ogg_tracks", self.mix), ("probe_ogg_duration", AsyncMock(return_value=5.0))):
            patcher = patch.object(module, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def reports(self):
        return [c.kwargs for c in self.reporter.report_room_audio_mix_updated.call_args_list]

    async def process(self, task):
        await RoomAudioMixProcessor(self.config, self.storage, self.reporter).process(task)

    async def test_every_track_is_tried_and_all_unreadable_ones_are_named(self):
        with self.assertLogs(module.logger, level="ERROR"), self.assertRaises(UnreadableTracksError) as raised:
            await self.process(make_task(retry_count=0))
        self.assertEqual(raised.exception.track_ids, ["b", "c"])
        self.assertEqual(self.storage.download_to_file.await_count, 3)
        self.assertEqual([r["status"] for r in self.reports()], ["processing"])  # not the last attempt
        self.mix.assert_not_called()

    async def test_last_attempt_reports_failed_with_the_unreadable_tracks(self):
        with self.assertLogs(module.logger, level="ERROR"), self.assertRaises(UnreadableTracksError):
            await self.process(make_task(retry_count=3))
        final = self.reports()[-1]
        self.assertEqual((final["status"], final["unreadable_tracks"]), ("failed", ["b", "c"]))

    async def test_skip_unreadable_only_skips_on_the_last_attempt(self):
        with self.assertLogs(module.logger, level="ERROR"), self.assertRaises(UnreadableTracksError):
            await self.process(make_task(retry_count=0, skip_unreadable=True))
        self.mix.assert_not_called()

    async def test_skip_unreadable_mixes_the_rest_and_reports_partial(self):
        await self.process(make_task(retry_count=3, skip_unreadable=True))
        mixed = self.mix.call_args.args[0]
        self.assertEqual([t.offset_ns for t in mixed], [0])  # only "a"
        final = self.reports()[-1]
        self.assertEqual((final["status"], final["skipped_tracks"]), ("partial", ["b", "c"]))

    async def test_skip_unreadable_with_nothing_readable_still_fails(self):
        self.unreadable = set(TRACKS)
        with self.assertLogs(module.logger, level="ERROR"), self.assertRaises(UnreadableTracksError):
            await self.process(make_task(retry_count=3, skip_unreadable=True))
        final = self.reports()[-1]
        self.assertEqual((final["status"], final["unreadable_tracks"]), ("failed", ["a", "b", "c"]))

    async def test_nothing_unreadable_is_completed_without_skipped_tracks(self):
        self.unreadable = set()
        await self.process(make_task(retry_count=3, skip_unreadable=True))
        final = self.reports()[-1]
        self.assertEqual((final["status"], final["skipped_tracks"]), ("completed", None))


def _rms_per_second(path: Path, rate: int = 16000) -> list[float]:
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le", "-ac", "1", "-ar", str(rate), "-"],
                         check=True, capture_output=True).stdout
    samples = array.array("h", pcm)
    return [math.sqrt(sum(s * s for s in samples[i:i + rate]) / rate) for i in range(0, len(samples) - rate + 1, rate)]


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
class MixTimelineTest(unittest.TestCase):
    def test_a_hole_in_a_track_stays_silent_instead_of_pulling_the_rest_earlier(self):
        """Like a multipart upload that lost a middle part while MinIO was full."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            whole = root / "whole.ogg"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=21",
                            "-c:a", "libopus", "-b:a", "24k", str(whole)], check=True)
            data = whole.read_bytes()
            third = len(data) // 3
            holed = root / "holed.ogg"  # roughly 7s..14s lost
            holed.write_bytes(data[:third] + data[2 * third:])

            out = root / "mix.ogg"
            asyncio.run(mix_ogg_tracks([MixTrack(holed, 0)], out, TranscodeConfig(), timeout_seconds=60))
            rms = _rms_per_second(out)

        self.assertGreaterEqual(len(rms), 20)  # the old renumbering produced ~14s
        self.assertGreater(rms[3], 1000)       # before the hole: tone
        self.assertLess(rms[10], 50)           # inside the hole: silence
        self.assertGreater(rms[18], 1000)      # after the hole: tone, at its real time


if __name__ == "__main__":
    unittest.main()
