"""Unit tests for orchestrator_service."""

import os

# Importing the app loads the whole config, which requires these two values.
# Dummy values let unit tests run without a .env file. They take precedence over .env
# during tests; variables already set in the environment are kept.
os.environ.setdefault("MEZON_CLIENT_ID", "test-client-id")
os.environ.setdefault("MEZON_CLIENT_SECRET", "test-client-secret")
