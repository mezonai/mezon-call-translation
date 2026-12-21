"""Sends ERROR logs to a Mezon channel webhook.

Same env vars, cooldown rule and message format as orchestrator_service's
utils/notification_log_handler.py. The two services deploy separately and share
no package, so keep them in step.

A log call can pass extra={"alert_key": ...} to say which records count as the
same alert; without it the full message is the key.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor

import httpx

logger = logging.getLogger(__name__)

_COOLDOWN_SECONDS = 60
_DEFAULT_ENDPOINT = "https://webhook.mezon.ai/webhooks"
# Sends happen off the event loop; the interpreter waits for queued ones at exit.
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="notification")


def _mezon_length(text: str) -> int:
    """Length as Mezon counts mark offsets: UTF-16 units, so an emoji such as 🚫 counts as 2."""
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


class NotificationHandler(logging.Handler):
    def __init__(self, webhook_url: str) -> None:
        super().__init__(level=logging.ERROR)
        self._webhook_url = webhook_url
        self._last_sent: dict[str, float] = {}

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == __name__:  # never alert about failing to alert
            return
        try:
            key = getattr(record, "alert_key", None) or f"{record.name}:{record.getMessage()}"
            now = time.time()
            if now - self._last_sent.get(key, 0.0) < _COOLDOWN_SECONDS:
                return
            self._last_sent[key] = now

            logged_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
            source = record.name.rsplit(".", 1)[-1]
            title = f"🚫 {record.levelname} · record-service/{source} · {logged_at}"
            text = f"{title}\n{self.format(record)}"
            mark = {"type": "pre", "s": _mezon_length(title) + 1, "e": _mezon_length(text)}

            _executor.submit(self._send, {"type": "hook", "message": {"t": text, "mk": [mark]}})
        except Exception:  # noqa: BLE001 - logging must never break the caller
            self.handleError(record)

    def _send(self, payload: dict) -> None:
        try:
            response = httpx.post(self._webhook_url, json=payload, timeout=10, follow_redirects=True)
            if response.status_code >= 300:
                logger.warning("Webhook returned status %d: %s", response.status_code, response.text[:200])
        except Exception as exc:  # noqa: BLE001
            # Type only: httpx error messages can contain the URL, and the URL contains the token.
            logger.warning("Failed to send webhook: %s", type(exc).__name__)


def install_notification_handler(env: Mapping[str, str] = os.environ) -> NotificationHandler | None:
    """Attaches the handler to the root logger. Returns None when alerting is off."""
    if env.get("NOTIFICATION_ENABLED", "true").lower() != "true":
        logger.info("Error alerts are disabled (NOTIFICATION_ENABLED)")
        return None

    channel_id = env.get("NOTIFICATION_CHANNEL_ID", "")
    token = env.get("NOTIFICATION_WEBHOOK_TOKEN", "")
    if not channel_id or not token:
        logger.warning("Error alerts are off: NOTIFICATION_CHANNEL_ID or NOTIFICATION_WEBHOOK_TOKEN is not set")
        return None

    endpoint = env.get("NOTIFICATION_WEBHOOK_ENDPOINT") or _DEFAULT_ENDPOINT
    # httpx logs every request URL at INFO; keep the token out of the journal.
    logging.getLogger("httpx").addFilter(lambda record: token not in record.getMessage())

    handler = NotificationHandler(f"{endpoint}/{channel_id}/{token}")
    handler.setFormatter(logging.Formatter("%(message)s"))
    logging.getLogger().addHandler(handler)
    return handler
