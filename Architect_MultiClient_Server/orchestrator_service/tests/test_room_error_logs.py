"""Log levels along a room's lifecycle.

Every ERROR log sends an alert, so it must mean "this room is
broken". Anything that will still be retried is a WARNING.

Unit tests: repositories, Redis and the LLM are mocked. The module loggers are
mocked too, so nothing is written or sent.
"""

import logging
import re
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from orchestrator_service.services.recording_event_service import RecordingEventService
from orchestrator_service.services.redis.redis_save_transcription_service import (
    RedisSaveTranscriptionService,
)
from orchestrator_service.services.summary_service import SummaryService
from orchestrator_service.services.transcript_correction_service import TranscriptCorrectionService
from orchestrator_service.utils.llm_utils import extract_json_from_llm
from orchestrator_service.utils.logger import _shared_file_handler

RECORDING_MODULE = "orchestrator_service.services.recording_event_service"
SAVE_MODULE = "orchestrator_service.services.redis.redis_save_transcription_service"
SUMMARY_MODULE = "orchestrator_service.services.summary_service"
CORRECTION_MODULE = "orchestrator_service.services.transcript_correction_service"
LLM_UTILS_MODULE = "orchestrator_service.utils.llm_utils"

ROOM_ID = str(uuid.uuid4())
TRACK_ID = "track-1"

# Same text as in monitoring/grafana/provisioning/alerting/rules.yaml: the alert finds these
# log lines by their wording and stops working, without any error, when it changes.
RECORDING_ALERT = r"(Recording failed|Recording truncated|Room audio mix failed)[^:]*: room_id=([\w-]+)"
ERROR_ALERT_MODULE = r"^\S+ \S+ \| \w+ \| (?:orchestrator_service\.(?:\w+\.)*)?(?P<module>[\w.]+)(?::(?P<line>\d+))? \|"
ERROR_ALERT_ROOM = r"^[^\n]*?room[^\n]*?(?P<room_id>[0-9a-f]{8}-[0-9a-f-]{27})"


def only_message(log_method: MagicMock) -> str:
    log_method.assert_called_once()
    return log_method.call_args.args[0]


def recording_service() -> RecordingEventService:
    service = object.__new__(RecordingEventService)
    service.pg_repo = AsyncMock()
    service.pg_repo.check_and_notify_room_recordings_ready.return_value = False
    service.pg_repo.get_track_by_id.return_value = SimpleNamespace(room_ref_id=ROOM_ID)
    service.track_repo = AsyncMock()
    service._resolve_room_ref_id = AsyncMock(return_value=ROOM_ID)
    return service


def recording_event(event: str, raw_bytes: int = 0, annotations: tuple[str, ...] = ()) -> MagicMock:
    return MagicMock(
        event=event,
        recording_id=TRACK_ID,
        participant_identity="user-1",
        raw_bytes_received=raw_bytes,
        quality_annotations=[SimpleNamespace(reason=reason) for reason in annotations],
        started_at=1.0,
        ended_at=2.0,
    )


class RecordingEventLogTest(unittest.IsolatedAsyncioTestCase):
    async def handle(self, payload: MagicMock) -> MagicMock:
        service = recording_service()
        service.transcription_service = AsyncMock()
        with patch(f"{RECORDING_MODULE}.logger") as logger:
            await service.handle_recording_event(payload)
        return logger

    async def test_recording_failed_with_lost_audio_is_an_error(self) -> None:
        logger = await self.handle(recording_event("recording.failed", raw_bytes=3200))

        message = only_message(logger.error)
        for part in (ROOM_ID, TRACK_ID, "user-1", "raw_bytes_received=3200"):
            self.assertIn(part, message)
        self.assertEqual(re.findall(RECORDING_ALERT, message), [("Recording failed", ROOM_ID)])

    async def test_recording_failed_without_any_audio_is_a_warning(self) -> None:
        logger = await self.handle(recording_event("recording.failed", raw_bytes=0))

        logger.error.assert_not_called()
        self.assertIn(ROOM_ID, only_message(logger.warning))

    async def test_completed_recording_that_lost_audio_is_an_error(self) -> None:
        logger = await self.handle(recording_event("recording.completed", 3200, ("upload_failed",)))

        message = only_message(logger.error)
        self.assertEqual(re.findall(RECORDING_ALERT, message), [("Recording truncated", ROOM_ID)])

    async def test_completed_recording_with_other_annotations_is_not_an_error(self) -> None:
        logger = await self.handle(recording_event("recording.completed", 3200, ("high_drop_rate",)))

        logger.error.assert_not_called()


def save_service():  # type: ignore[no-untyped-def]
    # @singleton turns the name into a factory function; @wraps keeps the class here.
    service = object.__new__(RedisSaveTranscriptionService.__wrapped__)
    service._redis_service = AsyncMock()
    service._pg_repo = AsyncMock()
    service._pg_track_repo = AsyncMock()
    service._local_stats = {"batches_failed": 0, "batches_processed": 0}
    return service


def save_task(status: str) -> MagicMock:
    return MagicMock(status=status, is_final=True, track_ref_id=TRACK_ID, task_id="task-1")


class SaveTranscriptionLogTest(unittest.IsolatedAsyncioTestCase):
    async def test_stt_failed_marker_is_an_error_with_the_room(self) -> None:
        service = save_service()
        service._pg_repo.update_track_status.return_value = {
            "success": True,
            "track": SimpleNamespace(room_ref_id=ROOM_ID),
        }

        with patch(f"{SAVE_MODULE}.logger") as logger:
            await service._process_save_task(save_task("failed"))

        self.assertIn(ROOM_ID, only_message(logger.error))

    async def test_save_failure_that_will_be_retried_is_a_warning(self) -> None:
        service = save_service()
        service._pg_track_repo.complete_track_with_vad_duration.return_value = None
        service._redis_service.reject.return_value = True

        with patch(f"{SAVE_MODULE}.logger") as logger:
            await service._process_save_task(save_task("completed"))

        logger.error.assert_not_called()

    async def test_save_failure_after_the_last_retry_is_an_error(self) -> None:
        service = save_service()
        service._pg_track_repo.complete_track_with_vad_duration.return_value = None
        service._redis_service.reject.return_value = False
        service._pg_repo.get_track_by_id.return_value = SimpleNamespace(room_ref_id=ROOM_ID)

        with patch(f"{SAVE_MODULE}.logger") as logger:
            await service._process_save_task(save_task("completed"))

        message = only_message(logger.error)
        self.assertIn(ROOM_ID, message)
        self.assertIn(TRACK_ID, message)


class SummaryLogTest(unittest.IsolatedAsyncioTestCase):
    async def test_summary_failing_every_llm_attempt_is_an_error(self) -> None:
        service = object.__new__(SummaryService)
        service.config = SimpleNamespace(language="Vietnamese")
        service.outbox_repo = AsyncMock()
        service.outbox_repo.add_retry_summarization_task_to_outbox.return_value = True
        service._call_llm_with_fallback = AsyncMock(side_effect=TimeoutError("llm down"))

        with patch(f"{SUMMARY_MODULE}.logger") as logger:
            await service._execute_normal_summary_flow(
                room_id=ROOM_ID,
                room_doc=MagicMock(),
                full_text="hello",
                id_to_username={},
                username_to_id={},
                draft_summary={},
                saved_id="summary-1",
            )

        message = only_message(logger.error)
        self.assertIn(ROOM_ID, message)
        self.assertIn("llm down", message)


class TranscriptCorrectionLogTest(unittest.IsolatedAsyncioTestCase):
    async def test_failing_to_save_progress_is_not_an_error(self) -> None:
        # The summary carries on with the uncorrected transcript.
        cls = getattr(TranscriptCorrectionService, "__wrapped__", TranscriptCorrectionService)
        service = object.__new__(cls)
        service.config = SimpleNamespace(chunk_duration_min=10)
        service._call_llm_with_fallback = AsyncMock(return_value=SimpleNamespace(entries=[]))
        summary = SimpleNamespace(messages=[{"timestamp": "00:00:01", "content": "a"}], correction_progress=None)
        service.pg_summary_repo = AsyncMock()
        service.pg_summary_repo.get_summary_by_room_id.return_value = (summary, None)
        service.pg_summary_repo.flush_correction_progress.return_value = False

        with patch(f"{CORRECTION_MODULE}.logger") as logger, self.assertRaises(RuntimeError):
            await service.correct_transcript_for_room(ROOM_ID)

        logger.error.assert_not_called()


class LogFormatTest(unittest.TestCase):
    def test_error_alert_finds_module_line_and_room(self) -> None:
        message = f"Failed to save room summary for room {ROOM_ID}: timeout"
        record = logging.LogRecord(SUMMARY_MODULE, logging.ERROR, "summary_service.py", 227, message, None, None)

        line = _shared_file_handler.format(record)

        module = re.match(ERROR_ALERT_MODULE, line)
        room = re.match(ERROR_ALERT_ROOM, line)
        assert module and room
        self.assertEqual(module.groupdict(), {"module": "summary_service", "line": "227"})
        self.assertEqual(room["room_id"], ROOM_ID)


class LlmUtilsLogTest(unittest.TestCase):
    def test_extract_json_failure_logs_warning_with_room_id(self) -> None:
        with patch(f"{LLM_UTILS_MODULE}.logger") as logger, self.assertRaises(ValueError):
            extract_json_from_llm("not valid json at all", room_id=ROOM_ID)

        logger.error.assert_not_called()
        warning_messages = [call.args[0] for call in logger.warning.call_args_list]
        self.assertTrue(
            any(ROOM_ID in msg and "Cannot extract JSON from LLM output" in msg for msg in warning_messages),
            f"Expected warning containing room_id={ROOM_ID}, got: {warning_messages}",
        )


if __name__ == "__main__":
    unittest.main()
