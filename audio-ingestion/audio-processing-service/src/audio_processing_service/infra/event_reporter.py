"""EventReporter: plain HTTP POST to orchestrator, same endpoint/contract
record-service uses (audio-ingestion PLAN.md D8/D21).

Reports track derivatives and room audio mix status. HTTP failures propagate
to the caller; retry decisions belong to the queue.
"""

from __future__ import annotations

from typing import Literal

import httpx

from audio_processing_service.config import OrchestratorConfig


class EventReporter:
    def __init__(self, config: OrchestratorConfig) -> None:
        self._config = config
        # Eager, not lazy -- same reasoning as record-service's
        # HttpEventReporter (every call uses this client, construction does
        # no I/O, avoids a check-then-create race across concurrently
        # finalizing tasks).
        self._client = httpx.AsyncClient(
            base_url=self._config.base_url, timeout=self._config.request_timeout_seconds
        )

    async def report_completed(self, *, recording_id: str, bucket: str, object_key: str) -> None:
        await self._post({
            "event": "derivative.completed",
            "recording_id": recording_id,
            "bucket": bucket,
            "object_key": object_key,
        })

    async def report_failed(self, *, recording_id: str, error: str) -> None:
        await self._post({
            "event": "derivative.failed",
            "recording_id": recording_id,
            "error": error[:500],
        })

    async def report_room_audio_mix_updated(
        self,
        *,
        room_id: str,
        job_id: str,
        status: Literal["processing", "completed", "partial", "failed"],
        filename: str | None = None,
        start_ns: str | None = None,
        duration_sec: float | None = None,
        unreadable_tracks: list[str] | None = None,
        skipped_tracks: list[str] | None = None,
    ) -> None:
        """Report room audio mix status for one job (job_id = the task's id).

        Orchestrator ignores events whose job_id isn't the room's current job,
        and anything that would move a finished job backwards.

        unreadable_tracks: with "failed", the tracks that could not be
        downloaded/read. skipped_tracks: with "partial" after a manual retry
        with skip_unreadable, the tracks left out of the mix.
        """
        await self._post({
            "event": "room_audio_mix.updated",
            "room_id": room_id,
            "job_id": job_id,
            "status": status,
            "filename": filename,
            "start_ns": start_ns,
            "duration_sec": duration_sec,
            "unreadable_tracks": unreadable_tracks,
            "skipped_tracks": skipped_tracks,
        })

    async def _post(self, payload: dict) -> None:
        headers = {"Authorization": f"Bearer {self._config.api_key}"} if self._config.api_key else {}
        response = await self._client.post(
            self._config.events_path, json=payload, headers=headers
        )
        response.raise_for_status()

    async def close(self) -> None:
        await self._client.aclose()
