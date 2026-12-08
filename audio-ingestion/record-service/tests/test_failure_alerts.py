"""Lost audio must be logged as ERROR and marked on the session.

Fake storage that fills up, like MinIO returning XMinioStorageFull; no MinIO,
orchestrator or webhook is needed.
"""

import logging
import unittest
from unittest.mock import AsyncMock, patch

from record_service.application.append_audio import AppendAudio
from record_service.application.report_event import ReportEvent
from record_service.application.session_registry import ActiveSession, SessionRegistry
from record_service.application.stop_recording import StopRecording
from record_service.domain.errors import PartUploadError, error_code
from record_service.domain.models import RecordingSession
from record_service.domain.policies import RecordingPolicy, RetryPolicy
from record_service.infra.notification import log_handler

PART = 1000
POLICY = RecordingPolicy(part_size_bytes=PART, upload_retry=RetryPolicy(3, 0))
KEY = {"alert_key": "upload_failed:XMinioStorageFull"}


class StorageFull(Exception):
    """Shaped like botocore's ClientError."""

    response = {"Error": {"Code": "XMinioStorageFull"}}


class FakeStorage:
    def __init__(self, parts_that_fit: int) -> None:
        self.parts_left = parts_that_fit

    async def upload_part(self, *args) -> str:
        if self.parts_left <= 0:
            raise StorageFull
        self.parts_left -= 1
        return "etag"

    async def complete_multipart_upload(self, *args) -> None:
        pass

    async def abort_multipart_upload(self, *args) -> None:
        pass


def recording(parts_that_fit: int):
    registry, storage = SessionRegistry(), FakeStorage(parts_that_fit)
    session = RecordingSession("room-1", "track-1", "user-1", "mic", 16000, 1, "bucket", "key")
    registry.put(ActiveSession(session))
    report = AsyncMock()
    append = AppendAudio(registry, storage, AsyncMock(), POLICY)
    stop = StopRecording(registry, storage, AsyncMock(), report, POLICY)
    return session, append, stop, report


def reasons(session: RecordingSession) -> list[str]:
    return [annotation.reason for annotation in session.quality_annotations]


class LostAudioTest(unittest.IsolatedAsyncioTestCase):
    async def test_part_that_fails_every_retry(self) -> None:
        session, append, _, _ = recording(parts_that_fit=0)

        with patch("record_service.application.append_audio.logger") as logger:
            with self.assertRaises(PartUploadError):
                await append.execute(session.session_id, b"x" * PART)

        logger.error.assert_called_once()
        self.assertEqual(logger.error.call_args.kwargs["extra"], KEY)
        self.assertEqual(reasons(session), ["upload_failed"])

    async def test_final_flush_failure_marks_a_truncated_recording(self) -> None:
        session, append, stop, report = recording(parts_that_fit=1)
        await append.execute(session.session_id, b"x" * (PART + 10))

        with patch("record_service.application.stop_recording.logger") as logger:
            await stop.execute(session.session_id, graceful=True)

        self.assertIn("recording is truncated", logger.error.call_args.args)
        self.assertEqual(reasons(session), ["upload_failed"])
        report.execute.assert_awaited_once_with(session, "recording.completed")

    async def test_final_flush_failure_with_nothing_stored_loses_the_track(self) -> None:
        session, append, stop, report = recording(parts_that_fit=0)
        await append.execute(session.session_id, b"x" * 10)

        with patch("record_service.application.stop_recording.logger") as logger:
            await stop.execute(session.session_id, graceful=True)

        self.assertIn("track is lost, nothing was uploaded", logger.error.call_args.args)
        report.execute.assert_awaited_once_with(session, "recording.failed")

    def test_error_code_falls_back_to_the_exception_type(self) -> None:
        self.assertEqual(error_code(StorageFull()), "XMinioStorageFull")
        self.assertEqual(error_code(TimeoutError()), "TimeoutError")


class UnreachableOrchestratorTest(unittest.IsolatedAsyncioTestCase):
    async def test_warning_until_the_reconciler_has_failed_too(self) -> None:
        reporter = AsyncMock()
        reporter.report.side_effect = ConnectionError("refused")
        report = ReportEvent(reporter, AsyncMock(), RetryPolicy(3, 0))
        session = RecordingSession("room-1", "track-1", "user-1", "mic", 16000, 1, "bucket", "key")

        levels = []
        with patch("record_service.application.report_event.logger") as logger:
            for _ in range(3):  # first delivery, then two reconciler passes
                await report.execute(session, "recording.failed")
                levels.append(logger.log.call_args.args[0])

        self.assertEqual(levels, [logging.WARNING, logging.WARNING, logging.ERROR])


class NotificationTest(unittest.TestCase):
    ENV = {"NOTIFICATION_CHANNEL_ID": "1", "NOTIFICATION_WEBHOOK_TOKEN": "secret-token"}

    def setUp(self) -> None:
        self.root_handlers = list(logging.getLogger().handlers)
        self.httpx_filters = list(logging.getLogger("httpx").filters)

    def tearDown(self) -> None:
        logging.getLogger().handlers[:] = self.root_handlers
        logging.getLogger("httpx").filters[:] = self.httpx_filters

    def test_off_without_a_token_or_when_disabled(self) -> None:
        self.assertIsNone(log_handler.install_notification_handler({}))
        self.assertIsNone(log_handler.install_notification_handler({**self.ENV, "NOTIFICATION_ENABLED": "false"}))

    def test_errors_sharing_an_alert_key_are_sent_once(self) -> None:
        log_handler.install_notification_handler(self.ENV)

        with patch.object(log_handler, "_executor") as executor:
            for track in range(5):
                logging.getLogger("record_service.test").error("lost %s", track, extra=KEY)

        executor.submit.assert_called_once()
        message = executor.submit.call_args.args[1]["message"]
        mark = message["mk"][0]
        utf16 = message["t"].encode("utf-16-le")
        self.assertEqual(utf16[mark["s"] * 2 : mark["e"] * 2].decode("utf-16-le"), "lost 0")

    def test_the_webhook_url_is_kept_out_of_httpx_logs(self) -> None:
        log_handler.install_notification_handler(self.ENV)
        httpx_logger = logging.getLogger("httpx")

        def passes(url: str) -> bool:
            record = logging.LogRecord("httpx", logging.INFO, __file__, 1, "HTTP Request: POST %s", (url,), None)
            return bool(httpx_logger.filter(record))

        self.assertFalse(passes("https://webhook.mezon.ai/webhooks/1/secret-token"))
        self.assertTrue(passes("http://orchestrator/api/v2/recordings/events"))


if __name__ == "__main__":
    unittest.main()
