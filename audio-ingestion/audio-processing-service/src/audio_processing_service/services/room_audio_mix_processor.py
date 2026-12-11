"""Mix one room's tracks into a single file, upload it, report the result.

The track list is decided by orchestrator, not here: it is exactly the set of
tracks that have a playable Ogg file -- the same set clients see as
single-participant audio (orchestrator's utils/playable_audio). For a new
track that is the agent's original Ogg/Opus recording as record-service
stored it; for a track recorded before that change, its old derivative.

This worker never drops a track on its own. Each track it is given was
reported by record-service as recording.completed (or, for an old track,
confirmed via derivative.completed), so failing to download or read one is
an anomaly, not "missing data": the whole job fails and is retried, and only
the final attempt reports "failed". Otherwise the mixed file could silently
lack a track the client can still see on its own. Every track is tried before
failing, and the final "failed" names all of them (unreadable_tracks), so
orchestrator can raise an alert saying which tracks to look at.

The only way a track is left out here is a manual retry (orchestrator's
retry API) with skip_unreadable: then, on the last attempt only -- earlier
attempts still fail and retry, so a short storage outage can't drop a track
-- the readable tracks are mixed and the others reported as skipped_tracks.
If no track is readable it still fails.

"completed" vs "partial": completed when every track of the room is in the
mix, partial otherwise -- orchestrator selected fewer tracks than the room
has (some track has no playable audio), or tracks were skipped as above.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from audio_processing_service.config import Config
from audio_processing_service.infra.naming import build_room_mix_key
from audio_processing_service.infra.transcoder import MixTrack, mix_ogg_tracks, probe_ogg_duration
from audio_processing_service.models.room_audio_mix_task import RoomAudioMixStreamTask

if TYPE_CHECKING:
    from audio_processing_service.infra.event_reporter import EventReporter
    from audio_processing_service.infra.storage import S3Storage

logger = logging.getLogger(__name__)


class NonRetriableMixError(Exception):
    """The task itself is malformed -- retrying the same payload can never succeed.

    The queue rejects it without retry (straight to the dead-letter stream);
    the processor has already reported "failed" for it.
    """


class UnreadableTracksError(RuntimeError):
    """Some tracks could not be downloaded or read. Retried like any other failure."""

    def __init__(self, track_ids: list[str], details: list[str]) -> None:
        super().__init__("; ".join(details))
        self.track_ids = track_ids


class RoomAudioMixProcessor:
    def __init__(self, config: Config, storage: S3Storage, event_reporter: EventReporter) -> None:
        self._config = config
        self._storage = storage
        self._event_reporter = event_reporter

    async def process(self, task: RoomAudioMixStreamTask) -> None:
        """Return only after the upload and the final status report succeeded.

        Raises NonRetriableMixError for a malformed task, any other exception
        for a failure worth retrying (the queue decides; "failed" is reported
        here only on the last attempt).
        """
        try:
            self._validate_task(task)
        except (TypeError, ValueError) as exc:
            logger.error("Invalid room audio mix task: task_id=%s room_id=%r: %s", task.task_id, task.room_id, exc)
            await self._report_failed(task)
            raise NonRetriableMixError(str(exc)) from exc

        is_last_attempt = task.retry_count >= self._config.redis.max_retries
        try:
            await self._report(task, "processing")
            with tempfile.TemporaryDirectory(prefix="room-audio-mix-") as tmp:
                tmp_dir = Path(tmp)
                inputs, skipped = await self._download_tracks(
                    task, tmp_dir, allow_skip=task.skip_unreadable and is_last_attempt,
                )

                output_path = tmp_dir / "full-audio.ogg"
                await mix_ogg_tracks(
                    inputs, output_path, self._config.transcode,
                    timeout_seconds=self._config.room_mix.ffmpeg_timeout_seconds,
                    sample_rate=self._config.room_mix.sample_rate,
                )
                duration_sec = await probe_ogg_duration(
                    output_path, ffprobe_path=self._config.transcode.ffprobe_path,
                    timeout_seconds=self._config.transcode.ffmpeg_timeout_seconds,
                )
                bucket = self._output_bucket(task)
                filename = build_room_mix_key(task.room_id)
                await self._upload(bucket, filename, output_path, task)
        except Exception as exc:
            logger.exception(
                "Room audio mix failed: room_id=%s task_id=%s attempt=%s",
                task.room_id, task.task_id, task.retry_count + 1,
            )
            if is_last_attempt:
                await self._report_failed(
                    task, unreadable_tracks=exc.track_ids if isinstance(exc, UnreadableTracksError) else None,
                )
            raise

        status: Literal["completed", "partial"] = (
            "completed" if len(inputs) == task.total_tracks else "partial"
        )
        logger.info(
            "Room audio uploaded: room_id=%s status=%s mixed=%s/%s skipped=%s duration_sec=%.3f key=%s/%s",
            task.room_id, status, len(inputs), task.total_tracks, skipped, duration_sec, bucket, filename,
        )
        # Outside the try above on purpose: if only this report is lost, the
        # retry redoes the mix and reports again -- it must not report
        # "failed" for a job whose file was uploaded fine.
        await self._report(
            task, status, filename=filename, duration_sec=duration_sec, skipped_tracks=skipped or None,
        )

    async def _download_tracks(
        self, task: RoomAudioMixStreamTask, tmp_dir: Path, *, allow_skip: bool,
    ) -> tuple[list[MixTrack], list[str]]:
        """Download every track and check it is a readable OGG/Opus file.

        Returns (readable inputs, skipped track ids). Every track is tried, so
        a failure names all unreadable tracks at once (missing object, network,
        bad file, ffprobe unavailable). Any unreadable track raises
        UnreadableTracksError -- see the module doc -- unless allow_skip is
        set and at least one track is readable; then the unreadable ones are
        returned as skipped.
        """
        inputs: list[MixTrack] = []
        unreadable: list[str] = []
        details: list[str] = []
        for index, track in enumerate(task.tracks):
            local_path = tmp_dir / f"{index}.ogg"
            location = f"s3://{track['bucket']}/{track['object_key']}"
            try:
                await self._storage.download_to_file(track["bucket"], track["object_key"], local_path)
                await probe_ogg_duration(
                    local_path, ffprobe_path=self._config.transcode.ffprobe_path,
                    timeout_seconds=self._config.transcode.ffmpeg_timeout_seconds,
                )
            except Exception as exc:
                logger.warning(
                    "Room %s: track %s (%s) could not be downloaded/read: %s",
                    task.room_id, track["track_id"], location, exc,
                )
                unreadable.append(track["track_id"])
                details.append(f"track {track['track_id']} ({location}) could not be downloaded/read: {exc}")
                continue
            inputs.append(MixTrack(path=local_path, offset_ns=track["offset_ns"]))

        if unreadable and not (allow_skip and inputs):
            raise UnreadableTracksError(unreadable, details)
        return inputs, unreadable

    def _output_bucket(self, task: RoomAudioMixStreamTask) -> str:
        """Write the mix next to the single tracks it was made from.

        All tracks of a room normally live in one bucket (record-service's;
        old derivatives were also written back into it); fall back to this
        service's own bucket only if they somehow don't.
        """
        buckets = {track["bucket"] for track in task.tracks}
        if len(buckets) == 1:
            return buckets.pop()
        logger.warning(
            "Room %s tracks span several buckets %s, writing the mix to %s",
            task.room_id, sorted(buckets), self._config.minio.bucket,
        )
        return self._config.minio.bucket

    async def _upload(self, bucket: str, key: str, path: Path, task: RoomAudioMixStreamTask) -> None:
        upload = asyncio.create_task(self._storage.upload_file(bucket, key, path))
        try:
            await asyncio.shield(upload)
        except asyncio.CancelledError:
            # boto3 runs in a worker thread that still reads the temporary
            # file -- let it finish before the temp directory is removed.
            try:
                await upload
            except Exception:
                logger.exception("Upload failed during room mix shutdown: room_id=%s", task.room_id)
            raise

    async def _report(
        self,
        task: RoomAudioMixStreamTask,
        status: Literal["processing", "completed", "partial", "failed"],
        *,
        filename: str | None = None,
        duration_sec: float | None = None,
        unreadable_tracks: list[str] | None = None,
        skipped_tracks: list[str] | None = None,
    ) -> None:
        await self._event_reporter.report_room_audio_mix_updated(
            room_id=task.room_id,
            job_id=task.task_id,
            status=status,
            filename=filename,
            start_ns=task.start_ns or None,
            duration_sec=duration_sec,
            unreadable_tracks=unreadable_tracks,
            skipped_tracks=skipped_tracks,
        )

    async def _report_failed(
        self, task: RoomAudioMixStreamTask, *, unreadable_tracks: list[str] | None = None,
    ) -> None:
        """Best effort: never let a failed report mask the original error."""
        try:
            await self._report(task, "failed", unreadable_tracks=unreadable_tracks)
        except Exception:
            logger.exception(
                "Could not report failed room audio mix: room_id=%r task_id=%s", task.room_id, task.task_id,
            )

    @staticmethod
    def _validate_task(task: RoomAudioMixStreamTask) -> None:
        try:
            uuid.UUID(task.room_id)
        except (TypeError, ValueError, AttributeError) as exc:
            # A UUID can't contain "/", "\\" or "..", so this also keeps the
            # output key confined to the room's own prefix.
            raise ValueError(f"room_id must be a UUID, got {task.room_id!r}") from exc
        if not task.start_ns.isdecimal() or int(task.start_ns) <= 0:
            raise ValueError(f"start_ns must be a positive integer string, got {task.start_ns!r}")
        if not task.tracks:
            raise ValueError("tracks must not be empty")
        if task.total_tracks < len(task.tracks):
            raise ValueError(f"total_tracks={task.total_tracks} is smaller than len(tracks)={len(task.tracks)}")

        seen: set[str] = set()
        for index, track in enumerate(task.tracks):
            _validate_track(index, track, seen)


def _validate_track(index: int, track: Any, seen: set[str]) -> None:
    if not isinstance(track, dict):
        raise TypeError(f"track #{index} is not an object")
    track_id = track.get("track_id")
    if not isinstance(track_id, str) or not track_id or track_id in seen:
        raise ValueError(f"track #{index}: track_id must be a unique non-empty string, got {track_id!r}")
    seen.add(track_id)
    bucket = track.get("bucket")
    if not isinstance(bucket, str) or not bucket:
        raise ValueError(f"track {track_id}: bucket must be a non-empty string")
    object_key = track.get("object_key")
    if (
        not isinstance(object_key, str)
        or not object_key
        or object_key.startswith("/")
        or ".." in object_key.split("/")
    ):
        raise ValueError(f"track {track_id}: invalid object_key {object_key!r}")
    offset_ns = track.get("offset_ns")
    # bool is an int subclass -- reject it explicitly.
    if not isinstance(offset_ns, int) or isinstance(offset_ns, bool) or offset_ns < 0:
        raise ValueError(f"track {track_id}: offset_ns must be a non-negative integer, got {offset_ns!r}")
