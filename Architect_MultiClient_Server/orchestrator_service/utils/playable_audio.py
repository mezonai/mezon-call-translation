"""
Single source of truth for "does this track have a playable single-participant
audio file, and where is it".

Used by both:
  - RoomService.get_audio_info -- the per-participant audio list clients see;
  - RoomAudioMixService.prepare_mix_input -- the input of the full-room mix.

Keeping both on this one function is what guarantees the full-room file is
always exactly the sum of the single files a client can list: a track is in
the mix if and only if it is in get_audio_info.

A track is playable once audio-processing-service has uploaded its derivative
(OGG/Opus) and reported derivative.completed -- that is the only event that
writes `derivative_object_key` into tracks.audio_info
(pg_track_repository.update_track_derivative). audio-processing-service only
reports it after the ffmpeg output was checked to exist and be non-empty and
was uploaded, so the object at bucket/key is known-good at that point.
"""

from dataclasses import dataclass

from orchestrator_service.services.postgresql.models import Track
from orchestrator_service.utils.logger import get_logger

logger = get_logger(__name__)

_S3_SCHEME = "s3://"


@dataclass(frozen=True)
class PlayableAudio:
    bucket: str
    object_key: str


def _bucket_from_location(location: object) -> str | None:
    """Bucket part of `s3://{bucket}/{key}` (tracks.audio_info["location"]).

    Fallback only, for tracks whose derivative.completed was handled before
    derivative_bucket was stored: `location` is the *raw capture's* location,
    which matches the derivative's bucket only because audio-processing-service
    writes the derivative back into the bucket it read the raw file from.
    """
    if not isinstance(location, str) or not location.startswith(_S3_SCHEME):
        return None
    bucket = location[len(_S3_SCHEME):].split("/", 1)[0]
    return bucket or None


def playable_derivative(track: Track) -> PlayableAudio | None:
    """Return where the track's playable derivative lives, or None if it has none.

    Deliberately keyed on `derivative_object_key` alone (not on
    derivative_status), exactly like get_audio_info always was: the key is
    only ever written by derivative.completed and never cleared, so its
    presence means a playable file was produced and uploaded.

    Never falls back to orchestrator's own MINIO_BUCKET: that setting is a
    LiveKit-era value that differs from the bucket record-service and
    audio-processing-service actually use.
    """
    audio_info = track.audio_info or {}
    object_key = audio_info.get("derivative_object_key")
    if not isinstance(object_key, str) or not object_key:
        return None

    bucket = audio_info.get("derivative_bucket")
    if not isinstance(bucket, str) or not bucket:
        bucket = _bucket_from_location(audio_info.get("location"))
    if not bucket:
        logger.error(
            f"Track {track.id} has derivative_object_key={object_key!r} but no resolvable bucket "
            f"(no derivative_bucket, unparseable location) -- treating it as not playable"
        )
        return None

    return PlayableAudio(bucket=bucket, object_key=object_key)
