"""Unit tests for orchestrator_service."""

import os

# Importing the app loads the whole config, which requires these two values.
# Dummy values let unit tests run without a .env file. They take precedence over .env
# during tests; variables already set in the environment are kept.
os.environ.setdefault("MEZON_CLIENT_ID", "test-client-id")
os.environ.setdefault("MEZON_CLIENT_SECRET", "test-client-secret")

# Tests must never send alerts to the real Mezon channel (every ERROR log is sent to the
# webhook). Assigned, not setdefault, so values from .env or the shell are not used.
os.environ["NOTIFICATION_CHANNEL_ID"] = ""
os.environ["NOTIFICATION_WEBHOOK_TOKEN"] = ""
