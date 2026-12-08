import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchestrator_service.api.v2.endpoints.summary_dm_api import router
from orchestrator_service.auth.authorization import AuthContext, get_auth_context
from orchestrator_service.constants.permissions import METADATA_EVENTS_VIEW_ALL
from orchestrator_service.models.auth_models import JWTPayload
from orchestrator_service.services.postgresql.pg_summary_dm_repository import PgSummaryDMRepository


class SummaryDMAPITest(unittest.TestCase):
    def setUp(self) -> None:
        self.app = FastAPI()
        self.app.include_router(router, prefix="/api/v2")
        self.repository = AsyncMock(spec=PgSummaryDMRepository)
        self.app.dependency_overrides[PgSummaryDMRepository] = lambda: self.repository
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.room_id = uuid4()
        self.path = f"/api/v2/rooms/{self.room_id}/summary-dm"

    def authorize(self, permissions: set[str]) -> None:
        user = JWTPayload(jti="test", user_id="bot", iat=0, exp=4102444800)
        self.app.dependency_overrides[get_auth_context] = lambda: AuthContext(user, permissions)

    def test_endpoints_require_authentication(self) -> None:
        for action, body in (
            ("claim", {"recipient_ids": ["A"]}),
            ("result", {"recipient_id": "A", "status": "sent"}),
        ):
            response = self.client.post(f"{self.path}/{action}", json=body)
            self.assertEqual(response.status_code, 401)
        self.repository.claim.assert_not_awaited()
        self.repository.record_result.assert_not_awaited()

    def test_endpoints_require_metadata_permission(self) -> None:
        self.authorize(set())
        for action, body in (
            ("claim", {"recipient_ids": ["A"]}),
            ("result", {"recipient_id": "A", "status": "sent"}),
        ):
            self.assertEqual(self.client.post(f"{self.path}/{action}", json=body).status_code, 403)

    def test_claim_returns_only_repository_claims(self) -> None:
        self.authorize({METADATA_EVENTS_VIEW_ALL})
        self.repository.claim.return_value = ["B"]
        response = self.client.post(f"{self.path}/claim", json={"recipient_ids": ["A", "B"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"recipient_ids": ["B"]})
        self.repository.claim.assert_awaited_once_with(self.room_id, ["A", "B"])

    def test_result_records_sent_and_failed(self) -> None:
        self.authorize({METADATA_EVENTS_VIEW_ALL})
        self.repository.record_result.return_value = True
        for status in ("sent", "failed"):
            response = self.client.post(
                f"{self.path}/result",
                json={"recipient_id": "A", "status": status, "channel_id": "0", "message_id": "456"},
            )
            self.assertEqual(response.status_code, 200)
            self.repository.record_result.assert_awaited_with(self.room_id, "A", status, "0", "456", None)

    def test_result_rejects_pending_and_missing_claim(self) -> None:
        self.authorize({METADATA_EVENTS_VIEW_ALL})
        response = self.client.post(f"{self.path}/result", json={"recipient_id": "A", "status": "pending"})
        self.assertEqual(response.status_code, 422)
        self.repository.record_result.return_value = False
        response = self.client.post(f"{self.path}/result", json={"recipient_id": "A", "status": "sent"})
        self.assertEqual(response.status_code, 404)
