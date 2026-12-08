"""Text of the ERROR notification sent to the Mezon webhook.

Records are handed straight to the notification handler that get_logger()
configures, and the thread pool is mocked, so nothing is written or sent.
"""

import logging
import sys
import unittest
from unittest.mock import patch

from orchestrator_service.utils.logger import get_logger
from orchestrator_service.utils.notification_log_handler import NotificationHandler

HANDLER_MODULE = "orchestrator_service.utils.notification_log_handler"
SOURCE = "orchestrator_service.services.summary_service"


def sent_message(text: str, exc_info: object = None) -> dict:  # type: ignore[type-arg]
    handler = next(h for h in get_logger(SOURCE).handlers if isinstance(h, NotificationHandler))
    handler._last_sent.clear()  # the anti-spam cooldown would swallow a repeated text
    record = logging.LogRecord(SOURCE, logging.ERROR, __file__, 1, text, None, exc_info)
    with patch(f"{HANDLER_MODULE}._executor") as executor:
        handler.handle(record)
    executor.submit.assert_called_once()
    return executor.submit.call_args.args[2]


class NotificationMessageTest(unittest.TestCase):
    def test_header_line_then_the_message(self) -> None:
        header, body = sent_message("Summary failed for room r1")["t"].split("\n", 1)

        self.assertRegex(header, r"^🚫 ERROR · summary_service · \d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertEqual(body, "Summary failed for room r1")

    def test_code_block_covers_everything_after_the_header(self) -> None:
        # Mezon counts offsets in UTF-16 units; emojis take two, in the header and in the body.
        for body in ("Test alert for room r1", "🔄 retry failed for room r1"):
            message = sent_message(body)
            mark = message["mk"][0]
            utf16 = message["t"].encode("utf-16-le")

            self.assertEqual(utf16[mark["s"] * 2 : mark["e"] * 2].decode("utf-16-le"), body)
            self.assertEqual(mark["e"] * 2, len(utf16))

    def test_traceback_is_included_once(self) -> None:
        try:
            raise KeyError("missing")
        except KeyError:
            text = sent_message("boom", exc_info=sys.exc_info())["t"]

        self.assertEqual(text.count("Traceback (most recent call last)"), 1)
        self.assertIn("KeyError: 'missing'", text)


class AlertKeyTest(unittest.TestCase):
    def test_records_sharing_an_alert_key_are_sent_once(self) -> None:
        handler = NotificationHandler()
        with patch(f"{HANDLER_MODULE}._executor") as executor:
            for track in ("a", "b", "c"):
                record = logging.LogRecord(SOURCE, logging.ERROR, __file__, 1, f"failed {track}", None, None)
                record.alert_key = "recording_failed:room-1"
                handler.handle(record)

        executor.submit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
