import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchestrator_service.api.v2.endpoints.summary_dm_api import router
from orchestrator_service.auth import transcript_auth
from orchestrator_service.services.postgresql.pg_summary_dm_repository import PgSummaryDMRepository


class SummaryDMAPITest(unittest.TestCase):
    def setUp(self) -> None:
        secret = "test-internal-key"
        self.enterContext(patch.object(transcript_auth, "API_SECRET", secret))
        self.headers = {"Authorization": f"Bearer {secret}"}
        self.app = FastAPI()
        self.app.include_router(router, prefix="/api/v2")
        self.repository = AsyncMock(spec=PgSummaryDMRepository)
        self.app.dependency_overrides[PgSummaryDMRepository] = lambda: self.repository
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.room_id = uuid4()
        self.path = f"/api/v2/rooms/{self.room_id}/summary-dm"

    def test_endpoints_require_authentication(self) -> None:
        for action, body in (
            ("claim", {"recipient_ids": ["A"]}),
            ("result", {"recipient_id": "A", "status": "sent"}),
        ):
            response = self.client.post(f"{self.path}/{action}", json=body)
            self.assertEqual(response.status_code, 401)
        self.repository.claim.assert_not_awaited()
        self.repository.record_result.assert_not_awaited()

    def test_endpoints_reject_an_incorrect_key(self) -> None:
        for action, body in (
            ("claim", {"recipient_ids": ["A"]}),
            ("result", {"recipient_id": "A", "status": "sent"}),
        ):
            response = self.client.post(
                f"{self.path}/{action}", json=body, headers={"Authorization": "Bearer wrong-key"}
            )
            self.assertEqual(response.status_code, 401)
        self.repository.claim.assert_not_awaited()
        self.repository.record_result.assert_not_awaited()

    def test_claim_returns_only_repository_claims(self) -> None:
        self.repository.claim.return_value = ["B"]
        response = self.client.post(f"{self.path}/claim", json={"recipient_ids": ["A", "B"]}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"recipient_ids": ["B"]})
        self.repository.claim.assert_awaited_once_with(self.room_id, ["A", "B"])

    def test_result_records_sent_and_failed(self) -> None:
        self.repository.record_result.return_value = True
        for status in ("sent", "failed"):
            response = self.client.post(
                f"{self.path}/result",
                json={"recipient_id": "A", "status": status, "channel_id": "0", "message_id": "456"},
                headers=self.headers,
            )
            self.assertEqual(response.status_code, 200)
            self.repository.record_result.assert_awaited_with(self.room_id, "A", status, "0", "456", None)

    def test_result_rejects_pending_and_missing_claim(self) -> None:
        response = self.client.post(
            f"{self.path}/result", json={"recipient_id": "A", "status": "pending"}, headers=self.headers
        )
        self.assertEqual(response.status_code, 422)
        self.repository.record_result.return_value = False
        response = self.client.post(
            f"{self.path}/result", json={"recipient_id": "A", "status": "sent"}, headers=self.headers
        )
        self.assertEqual(response.status_code, 404)
