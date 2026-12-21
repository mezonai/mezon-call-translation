"""retry_room_transcription: which audio object stt_service is asked to read.

Unit tests: the repository and the Redis producer are mocked.
"""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from orchestrator_service.services.transcription_service import TranscriptionService

SERVICE_MODULE = "orchestrator_service.services.transcription_service"


async def enqueued_task(audio_info: dict):
    """The task retry_room_transcription sends for a room with one track."""
    with patch(f"{SERVICE_MODULE}.get_config"), patch(f"{SERVICE_MODULE}.PgTranscriptRepository"), \
            patch(f"{SERVICE_MODULE}.PgTrackRepository"):
        service = TranscriptionService()
    service.pg_repo.reset_room_transcription = AsyncMock(return_value={
        "room_id": "room",
        "room_name": "name",
        "tracks": [{"id": "t1", "audio_info": audio_info, "filename": audio_info["filename"]}],
    })
    producer = MagicMock()
    producer.enqueue = AsyncMock(return_value="task")
    service._get_producer = AsyncMock(return_value=producer)
    await service.retry_room_transcription("room")
    return producer.enqueue.await_args.args[0]


class RetranscribeAudioTest(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_pcm_is_read_from_its_ogg_derivative(self) -> None:
        task = await enqueued_task({
            "filename": "room/a.pcm",
            "location": "s3://recordings/room/a.pcm",
            "derivative_object_key": "room/a.ogg",
        })

        self.assertEqual(task.filename, "room/a.ogg")
        self.assertEqual(task.location, "s3://recordings/room/a.ogg")

    async def test_ogg_capture_is_unchanged(self) -> None:
        task = await enqueued_task({"filename": "room/a.ogg", "location": "s3://recordings/room/a.ogg"})

        self.assertEqual(task.filename, "room/a.ogg")
        self.assertEqual(task.location, "s3://recordings/room/a.ogg")

    async def test_pcm_without_derivative_is_still_sent(self) -> None:
        task = await enqueued_task({"filename": "room/a.pcm", "location": "s3://recordings/room/a.pcm"})

        self.assertEqual(task.filename, "room/a.pcm")
        self.assertEqual(task.location, "s3://recordings/room/a.pcm")


if __name__ == "__main__":
    unittest.main()
