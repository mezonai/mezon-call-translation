"""
DM Summary Task Model for Producer.

Task model for enqueueing post-meeting summary DM jobs to Redis Stream.
"""

from dataclasses import dataclass

from orchestrator_service.models.stream_base import BaseProducerTask


@dataclass
class DMSummaryTask(BaseProducerTask):
    """
    Task for sending post-meeting summary DMs via Redis Stream.

    Inherits from BaseProducerTask (has priority, retry_count, task_id, created_at).
    Implements ProducerTaskProtocol for use with RedisProducerService.
    """

    room_id: str = ""
    room_name: str = ""
    summary_json: str = "{}"
    participants_json: str = "[]"

    def to_dict(self) -> dict[str, str]:
        """Convert to flat string dict for Redis XADD."""
        data = super().to_dict()
        data.update(
            {
                "room_id": self.room_id,
                "room_name": self.room_name,
                "summary": self.summary_json,
                "participants": self.participants_json,
            }
        )
        return data
