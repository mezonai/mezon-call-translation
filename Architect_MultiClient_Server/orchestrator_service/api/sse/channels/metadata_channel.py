"""
Metadata Channel for agent metadata events
Handles SSE connections for room lifecycle and recording events (global, not room-specific)
"""

import uuid
from datetime import datetime
from typing import cast

from fastapi.responses import StreamingResponse

from orchestrator_service.api.sse.sse_base import create_sse_response, event_generator
from orchestrator_service.api.sse.sse_manager import SSEManager, SSEMessage
from orchestrator_service.models.metadata_event_models import MetadataEventType
from orchestrator_service.services.postgresql.pg_transcript_repository import (
    PgTranscriptRepository,
)
from orchestrator_service.utils.decorator import singleton
from orchestrator_service.utils.logger import get_logger

logger = get_logger(__name__)


@singleton
class MetadataChannel:
    """
    Metadata Channel for agent metadata events.
    Context: global (all bots receive the same events)

    Use case: All bots connect and receive the same metadata events about room lifecycle
    Events: room_started, room_ended, room_record_done, room_summary_done
    """

    CHANNEL_TYPE = "metadata"
    CONTEXT_KEY = "metadata_global"  # Single global context for all bots

    def __init__(self):
        """
        Initialize metadata channel with singleton dependencies.
        """
        self.manager = SSEManager()
        self.pg_repo = PgTranscriptRepository()

    async def create_connection(self, appid: str) -> StreamingResponse:
        """
        Create SSE connection for metadata channel.

        Args:
            appid: Application ID for authentication

        Returns:
            StreamingResponse with SSE events

        Raises:
            HTTPException: If authentication fails
        """
        context_key = self.CONTEXT_KEY

        # Close existing connection from same appid
        existing_disconnected = await self.manager.disconnect_existing_appid(self.CHANNEL_TYPE, context_key, appid)
        if existing_disconnected:
            logger.info(f"[Metadata Channel] Closed existing connection for appid {appid}")

        # Register new connection
        connection_id = await self.manager.register_connection(self.CHANNEL_TYPE, context_key, appid)

        # Create dedicated queue
        connection_queue = await self.manager.create_connection_queue(self.CHANNEL_TYPE, context_key, connection_id)

        logger.info(
            f"[Metadata Channel] New connection registered: {connection_id} "
            f"(appid={appid}), "
            f"total: {await self.manager.get_connection_count(self.CHANNEL_TYPE, context_key)}"
        )

        # Create SSE response
        return create_sse_response(
            event_generator(
                self.CHANNEL_TYPE,
                context_key,
                connection_id,
                connection_queue,
                self.manager,
            )
        )

    def _create_base_event(
        self, event_type: str, room_id: str, room_name: str, metadata: dict[str, int] | dict[str, str]
    ) -> SSEMessage:
        """
        Create base event structure with unified format.

        Args:
            event_type: Type of event (room_started, room_ended, room_record_done)
            room_id: Room identifier
            room_name: Room name
            metadata: Event-specific metadata

        Returns:
            Unified event structure
        """
        return {
            "event_id": str(uuid.uuid4()),
            "event_type": event_type,
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "room": {"room_id": room_id, "room_name": room_name},
            "metadata": metadata,
        }

    async def _save_event_to_db(self, event_data: SSEMessage) -> str | None:
        """
        Save metadata event to PostgreSQL with TTL.
        Events will be automatically deleted after 3 days.

        Args:
            event_data: Event data from _create_base_event

        Returns:
            Database _id as string if successful, None if failed
        """
        try:
            room_info = cast(dict[str, str], event_data["room"])

            # Prepare document with event_id as _id and created_at for TTL
            doc = {
                "event_id": event_data["event_id"],  # Use event_id as document _id
                "event_type": event_data["event_type"],
                "room_id": room_info["room_id"],
                "room_name": room_info["room_name"],
                "metadata": event_data["metadata"],
                "created_at": datetime.utcnow(),
                "timestamp": event_data["timestamp"],
            }
            event_db_id = await self.pg_repo.save_metadata_event(doc)
            if event_db_id:
                logger.info(f"[Metadata Channel] Saved event to DB: {event_db_id}")
            return event_db_id
        except Exception as e:
            raw_room = event_data.get("room")
            room_id = raw_room.get("room_id") if isinstance(raw_room, dict) else None
            logger.error(f"[Metadata Channel] Failed to save event to DB for room {room_id}: {e}")
            return None

    async def push_room_started(self, room_id: str, room_name: str) -> SSEMessage:
        """
        Push room_started event to all connected bots.

        Args:
            room_id: Room identifier
            room_name: Room name

        Returns:
            Dictionary with push status
        """
        context_key = self.CONTEXT_KEY

        # Check if any bots are connected
        if not await self.manager.has_active_connections(self.CHANNEL_TYPE, context_key):
            logger.warning(
                f"[Metadata Channel] No active bot connections, room_started event may be lost (room_id={room_id})"
            )

        # Prepare event data
        event_data = self._create_base_event(
            event_type=MetadataEventType.ROOM_STARTED,
            room_id=room_id,
            room_name=room_name,
            metadata={},
        )

        # Broadcast event
        broadcast_count = await self.manager.broadcast_message(self.CHANNEL_TYPE, context_key, event_data)

        logger.info(
            f"[Metadata Channel] Pushed room_started event to {broadcast_count} bots "
            f"(room_id={room_id}, room_name={room_name})"
        )

        # Save event to PostgreSQL with TTL
        await self._save_event_to_db(event_data)

        return {
            "status": "ok",
            "event_type": MetadataEventType.ROOM_STARTED,
            "event_id": event_data["event_id"],
            "room_id": room_id,
            "room_name": room_name,
            "timestamp": event_data["timestamp"],
            "active_connections": await self.manager.get_connection_count(self.CHANNEL_TYPE, context_key),
            "broadcast_to": broadcast_count,
        }

    async def push_room_ended(
        self, room_id: str, room_name: str, duration_seconds: int | None = None
    ) -> dict[str, MetadataEventType | dict[str, int] | dict[str, str] | int | str | None]:
        """
        Push room_ended event to all connected bots.

        Args:
            room_id: Room identifier
            room_name: Room name
            duration_seconds: Optional duration of the room session in seconds

        Returns:
            Dictionary with push status
        """
        context_key = self.CONTEXT_KEY

        # Check if any bots are connected
        if not await self.manager.has_active_connections(self.CHANNEL_TYPE, context_key):
            logger.warning(
                f"[Metadata Channel] No active bot connections, room_ended event may be lost (room_id={room_id})"
            )

        # Prepare metadata
        metadata = {}
        if duration_seconds is not None:
            metadata["duration_seconds"] = duration_seconds

        # Prepare event data
        event_data = self._create_base_event(
            event_type=MetadataEventType.ROOM_ENDED,
            room_id=room_id,
            room_name=room_name,
            metadata=metadata,
        )

        # Broadcast event
        broadcast_count = await self.manager.broadcast_message(self.CHANNEL_TYPE, context_key, event_data)

        logger.info(
            f"[Metadata Channel] Pushed room_ended event to {broadcast_count} bots "
            f"(room_id={room_id}, room_name={room_name}, duration={duration_seconds}s)"
        )

        # Save event to PostgreSQL with TTL
        await self._save_event_to_db(event_data)

        return {
            "status": "ok",
            "event_type": MetadataEventType.ROOM_ENDED,
            "event_id": event_data["event_id"],
            "room_id": room_id,
            "room_name": room_name,
            "duration_seconds": duration_seconds,
            "timestamp": event_data["timestamp"],
            "active_connections": await self.manager.get_connection_count(self.CHANNEL_TYPE, context_key),
            "broadcast_to": broadcast_count,
        }

    async def push_room_full_audio_done(self, room_id: str, room_name: str, status: str) -> SSEMessage:
        """
        Push room_full_audio_done when a room's full-audio mix job reaches a
        terminal status (completed / partial / failed).

        Same "bare notice" rule as room_record_done (audio-ingestion PLAN.md
        D19): only the status, never the file path -- subscribers fetch
        that through the authenticated GET /rooms/full_audio_info/{room_id}.

        Fired at most once per mix job: RecordingEventService only calls this
        when PgTranscriptRepository.apply_room_audio_mix_event actually
        applied a terminal status, and that guard never applies two
        terminal statuses to the same job.
        """
        context_key = self.CONTEXT_KEY

        if not await self.manager.has_active_connections(self.CHANNEL_TYPE, context_key):
            logger.warning(
                f"[Metadata Channel] No active bot connections, room_full_audio_done event may be lost (room_id={room_id})"
            )

        event_data = self._create_base_event(
            event_type=MetadataEventType.ROOM_FULL_AUDIO_DONE,
            room_id=room_id,
            room_name=room_name,
            metadata={"status": status},
        )

        broadcast_count = await self.manager.broadcast_message(self.CHANNEL_TYPE, context_key, event_data)

        logger.info(
            f"[Metadata Channel] Pushed room_full_audio_done event to {broadcast_count} bots "
            f"(room_id={room_id}, room_name={room_name}, status={status})"
        )

        await self._save_event_to_db(event_data)

        return {
            "status": "ok",
            "event_type": MetadataEventType.ROOM_FULL_AUDIO_DONE,
            "event_id": event_data["event_id"],
            "room_id": room_id,
            "room_name": room_name,
            "timestamp": event_data["timestamp"],
            "active_connections": await self.manager.get_connection_count(self.CHANNEL_TYPE, context_key),
            "broadcast_to": broadcast_count,
        }

    async def push_room_record_done(self, room_id: str, room_name: str) -> SSEMessage:
        """
        Push room_record_done event to all connected bots -- a bare notice,
        no file details (audio-ingestion PLAN.md D19: for security reasons,
        subscribers call a separate authenticated API to fetch the actual
        path; that API and its access control are out of scope here).

        Fired exactly once per room, gated by
        PgTranscriptRepository.check_and_notify_room_recordings_ready()
        (room finalized AND every track has original Ogg metadata or failed) --
        callers must go through that check, this method does not re-check
        anything, it only broadcasts.
        """
        context_key = self.CONTEXT_KEY

        # Check if any bots are connected
        if not await self.manager.has_active_connections(self.CHANNEL_TYPE, context_key):
            logger.warning(
                f"[Metadata Channel] No active bot connections, room_record_done event may be lost (room_id={room_id})"
            )

        # Prepare event data
        event_data = self._create_base_event(
            event_type=MetadataEventType.ROOM_RECORD_DONE,
            room_id=room_id,
            room_name=room_name,
            metadata={},
        )

        # Broadcast event
        broadcast_count = await self.manager.broadcast_message(self.CHANNEL_TYPE, context_key, event_data)

        logger.info(
            f"[Metadata Channel] Pushed room_record_done event to {broadcast_count} bots "
            f"(room_id={room_id}, room_name={room_name})"
        )

        # Save event to PostgreSQL with TTL
        await self._save_event_to_db(event_data)

        return {
            "status": "ok",
            "event_type": MetadataEventType.ROOM_RECORD_DONE,
            "event_id": event_data["event_id"],
            "room_id": room_id,
            "room_name": room_name,
            "timestamp": event_data["timestamp"],
            "active_connections": await self.manager.get_connection_count(self.CHANNEL_TYPE, context_key),
            "broadcast_to": broadcast_count,
        }

    async def push_room_summary_done(
        self,
        room_id: str,
        room_name: str,
    ) -> SSEMessage:
        """
        Push room_summary_done event to all connected bots.
        Notifies that room summary/analysis has been completed.

        Args:
            room_id: Room identifier
            room_name: Room name
            status: Summary generation status (success/failure)
            summary_id: Optional identifier for the generated summary
        Returns:
            Dictionary with push status
        """
        context_key = self.CONTEXT_KEY

        # Check if any bots are connected
        if not await self.manager.has_active_connections(self.CHANNEL_TYPE, context_key):
            logger.warning(
                f"[Metadata Channel] No active bot connections, room_summary_done event may be lost (room_id={room_id})"
            )

        # Prepare event data
        event_data = self._create_base_event(
            event_type=MetadataEventType.ROOM_SUMMARY_DONE,
            room_id=room_id,
            room_name=room_name,
            metadata={},
        )

        # Broadcast event
        broadcast_count = await self.manager.broadcast_message(self.CHANNEL_TYPE, context_key, event_data)

        logger.info(
            f"[Metadata Channel] Pushed room_summary_done event to {broadcast_count} bots "
            f"(room_id={room_id}, room_name={room_name})"
        )

        # Save event to PostgreSQL with TTL
        await self._save_event_to_db(event_data)

        return {
            "status": "ok",
            "event_type": MetadataEventType.ROOM_SUMMARY_DONE,
            "event_id": event_data["event_id"],
            "room_id": room_id,
            "room_name": room_name,
            "timestamp": event_data["timestamp"],
            "active_connections": await self.manager.get_connection_count(self.CHANNEL_TYPE, context_key),
            "broadcast_to": broadcast_count,
        }
