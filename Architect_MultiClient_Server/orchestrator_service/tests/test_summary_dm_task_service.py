"""Unit tests for DMSummaryTask and SummaryDMTaskService."""

import json
import unittest
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from orchestrator_service.models.dm_summary_task import DMSummaryTask
from orchestrator_service.services.summary_dm_task_service import SummaryDMTaskService


class SummaryDMTaskServiceTest(unittest.IsolatedAsyncioTestCase):
    def test_dm_summary_task_to_dict(self) -> None:
        task = DMSummaryTask(
            task_id="task_1",
            room_id="room-1",
            room_name="Daily",
            summary_json='{"room_id":"room-1"}',
            participants_json='[{"identity":"123","name":"Tina"}]',
        )
        data = task.to_dict()
        self.assertEqual(data["task_id"], "task_1")
        self.assertEqual(data["room_id"], "room-1")
        self.assertEqual(data["room_name"], "Daily")
        self.assertEqual(data["summary"], '{"room_id":"room-1"}')
        self.assertEqual(data["participants"], '[{"identity":"123","name":"Tina"}]')

    async def test_enqueue_disabled_by_default_skips_db_and_redis(self) -> None:
        pg_summary_repo = MagicMock()
        pg_summary_repo.get_summary_by_room_id = AsyncMock()

        with patch.dict("os.environ", {}, clear=False), patch(
            "orchestrator_service.services.summary_dm_task_service.create_producer_service"
        ) as create_producer:
            service = SummaryDMTaskService(pg_summary_repo=pg_summary_repo, stream_key="summary_dm:stream")
            self.assertFalse(service.enabled)
            ok = await service.enqueue_room_summary_dm(str(uuid.uuid4()))

        self.assertFalse(ok)
        pg_summary_repo.get_summary_by_room_id.assert_not_awaited()
        create_producer.assert_not_called()

    async def test_enqueue_room_summary_dm_success(self) -> None:
        room_id = uuid.uuid4()
        summary = SimpleNamespace(
            room_name="Standup",
            summary_data={"summary": "Context\nDone.", "action_items": {}, "detail": []},
        )
        room = SimpleNamespace(
            id=room_id,
            room_name="Standup",
            created_at=datetime(2026, 11, 26, 10, 0, tzinfo=UTC),
            finalized_at=datetime(2026, 11, 26, 10, 5, tzinfo=UTC),
            participants=[
                {
                    "participant_identity": "123",
                    "username": "Tina",
                    "duration": 120.5,
                    "timestamp": "2026-11-26T10:00:00+00:00",
                },
                {
                    "participant_identity": "EG_recorder",
                    "username": "Egress",
                    "duration": 300.0,
                },
            ],
        )

        pg_summary_repo = MagicMock()
        pg_summary_repo.get_summary_by_room_id = AsyncMock(return_value=(summary, room))

        producer = MagicMock()
        producer.enqueue = AsyncMock(return_value="task_abc")

        service = SummaryDMTaskService(pg_summary_repo=pg_summary_repo, stream_key="summary_dm:stream", enabled=True)
        with patch(
            "orchestrator_service.services.summary_dm_task_service.create_producer_service",
            return_value=producer,
        ) as create_producer:
            ok = await service.enqueue_room_summary_dm(str(room_id))

        self.assertTrue(ok)
        create_producer.assert_called_once_with(task_class=DMSummaryTask, stream_key="summary_dm:stream")
        producer.enqueue.assert_awaited_once()
        enqueued_task: DMSummaryTask = producer.enqueue.await_args.args[0]
        self.assertEqual(enqueued_task.room_id, str(room_id))
        self.assertEqual(enqueued_task.room_name, "Standup")

        parsed_summary = json.loads(enqueued_task.summary_json)
        self.assertEqual(parsed_summary["room_id"], str(room_id))
        self.assertEqual(parsed_summary["summary_data"]["summary"], "Context\nDone.")
        self.assertEqual(parsed_summary["speech_durations"], [{"participant_identity": "123", "duration": 120.5}])

        parsed_participants = json.loads(enqueued_task.participants_json)
        self.assertEqual(len(parsed_participants), 2)
        self.assertEqual(parsed_participants[0]["identity"], "123")
        self.assertEqual(parsed_participants[0]["name"], "Tina")

    async def test_enqueue_room_summary_dm_redis_down_returns_false(self) -> None:
        room_id = uuid.uuid4()
        summary = SimpleNamespace(room_name="Standup", summary_data={"summary": "Context\nDone."})
        room = SimpleNamespace(id=room_id, room_name="Standup", created_at=None, finalized_at=None, participants=[])

        pg_summary_repo = MagicMock()
        pg_summary_repo.get_summary_by_room_id = AsyncMock(return_value=(summary, room))

        producer = MagicMock()
        producer.enqueue = AsyncMock(side_effect=ConnectionError("Redis connection refused"))

        service = SummaryDMTaskService(pg_summary_repo=pg_summary_repo, stream_key="summary_dm:stream", enabled=True)
        with patch(
            "orchestrator_service.services.summary_dm_task_service.create_producer_service",
            return_value=producer,
        ):
            ok = await service.enqueue_room_summary_dm(str(room_id))

        self.assertFalse(ok)

    async def test_enqueue_room_summary_dm_missing_summary_returns_false(self) -> None:
        pg_summary_repo = MagicMock()
        pg_summary_repo.get_summary_by_room_id = AsyncMock(return_value=(None, None))

        service = SummaryDMTaskService(pg_summary_repo=pg_summary_repo, stream_key="summary_dm:stream", enabled=True)
        ok = await service.enqueue_room_summary_dm(str(uuid.uuid4()))
        self.assertFalse(ok)
