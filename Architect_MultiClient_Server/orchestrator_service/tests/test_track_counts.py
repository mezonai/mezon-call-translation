"""get_track_counts_by_room_ids: track_count in the room list API.

Unit tests: the database session is mocked, so no PostgreSQL is needed.
Each test checks the SQL the repository sends and how it maps the returned rows.
"""

import unittest
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.sql import Select

from orchestrator_service.services.postgresql.pg_transcript_repository import PgTranscriptRepository

REPO_MODULE = "orchestrator_service.services.postgresql.pg_transcript_repository"


@contextmanager
def mock_db(rows: list[tuple[uuid.UUID, int]]) -> Iterator[AsyncMock]:
    """Patches the session factory; the yielded `execute` mock returns `rows`."""
    result = MagicMock()
    result.all.return_value = rows
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    with patch(f"{REPO_MODULE}.get_session_factory", return_value=factory):
        yield session.execute


def sent_statement(execute: AsyncMock) -> Select:
    execute.assert_awaited_once()
    return execute.call_args.args[0]


def where_sql(execute: AsyncMock) -> str:
    return str(sent_statement(execute).whereclause).lower()


class GetTrackCountsByRoomIdsTest(unittest.IsolatedAsyncioTestCase):
    async def test_egress_tracks_are_still_counted(self) -> None:
        # EG_ is only excluded from participant counts; these tracks are real recordings.
        room = uuid.uuid4()
        with mock_db([(room, 3)]) as execute:
            result = await PgTranscriptRepository().get_track_counts_by_room_ids([room])

        where = where_sql(execute)
        self.assertNotIn("eg_", where)
        self.assertNotIn("like", where)
        self.assertNotIn("participant_identity", where)
        self.assertEqual(result, {room: 3})

    async def test_counts_are_kept_per_room(self) -> None:
        room_a, room_b, room_c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        # The database returns no row for a room without tracks (room_b).
        with mock_db([(room_a, 2), (room_c, 3)]) as execute:
            result = await PgTranscriptRepository().get_track_counts_by_room_ids([room_a, room_b, room_c])

        stmt = sent_statement(execute)
        self.assertEqual(list(stmt.compile().params.values()), [[room_a, room_b, room_c]])
        self.assertIn("group by tracks.room_ref_id", str(stmt).lower())
        # A room without tracks is absent from the result; RoomService turns that into 0.
        self.assertEqual(result, {room_a: 2, room_c: 3})

    async def test_tracks_in_every_status_are_counted(self) -> None:
        room = uuid.uuid4()
        with mock_db([(room, 4)]) as execute:
            result = await PgTranscriptRepository().get_track_counts_by_room_ids([room])

        # The only filter is the room id: no status (pending, failed, ...) is excluded.
        self.assertEqual(where_sql(execute), "tracks.room_ref_id in (__[postcompile_room_ref_id_1])")
        self.assertEqual(result, {room: 4})

    async def test_query_failure_returns_none_not_empty(self) -> None:
        with patch(f"{REPO_MODULE}.get_session_factory", side_effect=ConnectionError("db down")):
            result = await PgTranscriptRepository().get_track_counts_by_room_ids([uuid.uuid4()])

        # None (count unknown) must not be confused with {} (no tracks), which the UI would show as 0.
        self.assertIsNone(result)
