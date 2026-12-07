from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException

from orchestrator_service.auth.authorization import AuthContext
from orchestrator_service.models.room_models import AudioTrackInfo, FullAudioInfo, ParticipantModel
from orchestrator_service.services.postgresql.models import Room
from orchestrator_service.services.postgresql.pg_summary_repository import (
    PgSummaryRepository,
    get_pg_summary_repository,
)
from orchestrator_service.services.postgresql.pg_transcript_repository import (
    PgTranscriptRepository,
    get_pg_transcript_repository,
)
from orchestrator_service.utils.logger import get_logger
from orchestrator_service.utils.playable_audio import playable_derivative
from orchestrator_service.utils.participant_identity import count_participants
from orchestrator_service.utils.time_convert import convert_to_iso_8601

logger = get_logger(__name__)


class RoomService:
    def __init__(self, pg_transcript_repo: PgTranscriptRepository, pg_summary_repo: PgSummaryRepository):
        self.pg_transcript_repo = pg_transcript_repo
        self.pg_summary_repo = pg_summary_repo

    # TODO: Use `Any` type because `serialized_room` is defined by complex types
    def _serialize_room(self, room: Room) -> dict[str, Any]:  # type: ignore[explicit-any]
        serialized_room = {
            "id": room.id,
            "room_name": room.room_name,
            "status": room.status,
            "participants": room.participants,
            "created_at": room.created_at,
            "finalized_at": room.finalized_at,
            "completed_at": room.completed_at,
        }
        return serialized_room

    # TODO: Use `Any` type because the return value has a tuple of complex types (call _serialize_room())
    async def list_rooms(  # type: ignore[explicit-any]
        self,
        auth: AuthContext,
        status: str | None,
        search: str | None,
        from_utc: datetime | None,
        to_utc: datetime | None,
        limit: int,
        skip: int,
    ) -> tuple[list[dict[str, Any]], int]:
        if auth.can_view_all_rooms:
            rooms = await self.pg_transcript_repo.list_rooms(status, search, from_utc, to_utc, limit, skip)
            total = await self.pg_transcript_repo.count_rooms(status, search, from_utc, to_utc)
        else:
            rooms = await self.pg_transcript_repo.list_rooms_by_user(
                auth.user_id, status, search, from_utc, to_utc, limit, skip
            )
            total = await self.pg_transcript_repo.count_rooms_by_user(auth.user_id, status, search, from_utc, to_utc)

        room_ids = [room.id for room in rooms]
        summary_by_room = await self.pg_summary_repo.get_summary_status_and_title_by_room_ids(room_ids)
        track_counts = await self.pg_transcript_repo.get_track_counts_by_room_ids(room_ids)

        items = []
        for room in rooms:
            summary_done, title = summary_by_room.get(room.id, (False, None))
            items.append(
                {
                    **self._serialize_room(room),
                    "summary_done": summary_done,
                    "title": title,
                    # Counted from the participants already loaded with the room: no extra query.
                    "participant_count": count_participants(room.participants),
                    # None = count unavailable (query failed), not "no tracks"
                    "track_count": None if track_counts is None else track_counts.get(room.id, 0),
                }
            )
        return items, total

    # TODO: Use `Any` type because the return value has a tuple of complex types (call _serialize_room())
    async def get_room_by_id(self, room_id: str, auth: AuthContext) -> dict[str, Any]:  # type: ignore[explicit-any]
        if not auth.can_view_all_rooms:
            has_access = await self.pg_transcript_repo.user_has_room_access(room_id, auth.user_id)
            if not has_access:
                logger.warning(f"User {auth.user_id} denied access to room {room_id}")
                raise HTTPException(status_code=403, detail="You don't have access to this room")

        room = await self.pg_transcript_repo.get_room_by_id(room_id)
        if not room:
            raise HTTPException(status_code=404, detail=f"Room with ID '{room_id}' not found")

        return self._serialize_room(room)

    # TODO: Use `Any` type because the return dictionary is defined by complex types
    async def get_room_statistics(self, room_id: str, auth: AuthContext) -> dict[str, Any]:  # type: ignore[explicit-any]
        if not auth.can_view_all_rooms:
            has_access = await self.pg_transcript_repo.user_has_room_access(room_id, auth.user_id)
            if not has_access:
                logger.warning(f"User {auth.user_id} denied access to room statistics for {room_id}")
                raise HTTPException(status_code=403, detail="You don't have access to this room")

        summary, room = await self.pg_summary_repo.get_summary_by_room_id(room_id)
        tracks = await self.pg_transcript_repo.get_tracks_by_room(room_id)
        if not room:
            raise HTTPException(status_code=404, detail=f"Room with ID '{room_id}' not found")

        total_segments = summary.total_segments if summary else 0
        total_tracks = len(tracks)
        completed_tracks = sum(1 for t in tracks if t.status == "completed")

        total_duration_sec: float = 0.0
        if room.finalized_at and room.created_at:
            total_duration_sec = (room.finalized_at - room.created_at).total_seconds()

        return {
            "room_id": room.id,
            "room_name": room.room_name,
            "status": room.status,
            "participant_count": count_participants(room.participants),
            "total_tracks": total_tracks,
            "completed_tracks": completed_tracks,
            "remaining_tracks": total_tracks - completed_tracks,
            "total_segments": total_segments,
            "created_at": convert_to_iso_8601(room.created_at) if room.created_at else None,
            "finalized_at": convert_to_iso_8601(room.finalized_at) if room.finalized_at else None,
            "total_duration_sec": total_duration_sec,
        }

    async def get_audio_info(self, room_id: str, auth: AuthContext) -> list[AudioTrackInfo]:
        if not auth.can_view_all_rooms:
            has_access = await self.pg_transcript_repo.user_has_room_access(room_id, auth.user_id)
            if not has_access:
                logger.warning(f"User {auth.user_id} denied access to room statistics for {room_id}")
                raise HTTPException(status_code=403, detail="You don't have access to this room")

        tracks = await self.pg_transcript_repo.get_tracks_by_room(room_id)
        if not tracks:
            raise HTTPException(
                status_code=404,
                detail=f"No tracks found for room with ID '{room_id}'",
            )

        file_results: list[AudioTrackInfo] = []
        for track in tracks:
            # "filename" here is the client-playable derivative (OGG/Opus),
            # not the raw PCM capture (audio-ingestion PLAN.md D28) -- same
            # field name/shape as before on purpose, so nothing downstream
            # needs to change, it just now points at something the client
            # can actually play instead of headerless raw PCM (D6). Skip the
            # track entirely (rather than fall back to the raw filename) if
            # the derivative isn't ready yet -- a raw PCM path isn't
            # something the client can use either way, so there is nothing
            # correct to show until it exists (D19: client polls this API
            # again after room_record_done fires).
            #
            # Which tracks count as playable is decided by
            # playable_derivative, shared with the full-room audio mix
            # (RoomAudioMixService) -- keep it that way, so the mixed file
            # always contains exactly the tracks listed here.
            playable = playable_derivative(track)
            if playable is None:
                continue
            audio_info = track.audio_info or {}
            file_results.append(
                AudioTrackInfo(
                    participant_identity=str(track.participant_identity),
                    filename=playable.object_key,
                    started_at_ns=audio_info.get("started_at_ns"),
                    ended_at_ns=audio_info.get("ended_at_ns"),
                )
            )

        return file_results

    async def list_participants(self, room_id: str) -> list[ParticipantModel]:
        room = await self.pg_transcript_repo.get_room_by_id(room_id)
        if not room:
            raise HTTPException(
                status_code=404,
                detail=f"Room with ID '{room_id}' not found",
            )

        participants_data = (
            room.participants
            if isinstance(room.participants, list)
            else []
        )

        result: list[ParticipantModel] = []

        for participant in participants_data:
            identity = participant.get("participant_identity")
            if not identity:
                continue

            joined_at = 0
            raw_timestamp = participant.get("timestamp")

            if raw_timestamp:
                try:
                    joined_datetime = datetime.fromisoformat(str(raw_timestamp))
                    if joined_datetime.tzinfo is None:
                        joined_datetime = joined_datetime.replace(tzinfo=UTC)

                    joined_at = int(joined_datetime.timestamp())
                except (ValueError, OverflowError, OSError):
                    joined_at = 0

            result.append(
                ParticipantModel(
                    identity=identity,
                    name=participant.get("username") or identity,
                    state="ACTIVE",
                    joined_at=joined_at,
                    metadata={},
                )
            )

        return result


    async def get_full_audio_info(
        self,
        room_id: str,
        auth: AuthContext,
    ) -> FullAudioInfo | None:
        if not auth.can_view_all_rooms:
            has_access = await self.pg_transcript_repo.user_has_room_access(
                room_id, auth.user_id
            )
            if not has_access:
                raise HTTPException(
                    status_code=403,
                    detail="You don't have access to this room"
                )

        room = await self.pg_transcript_repo.get_room_by_id(room_id)
        if room is None:
            raise HTTPException(
                status_code=404,
                detail="Room not found"
            )
        if room.full_audio_info is None:
            return None
        return FullAudioInfo.model_validate(room.full_audio_info)

# Get singleton instance
_room_service: RoomService | None = None


def get_room_service() -> RoomService:
    global _room_service
    if _room_service is None:
        _room_service = RoomService(
            pg_transcript_repo=get_pg_transcript_repository(), pg_summary_repo=get_pg_summary_repository()
        )
    return _room_service
