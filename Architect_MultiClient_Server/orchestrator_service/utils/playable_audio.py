"""
Single source of truth for "does this track have a playable single-participant
audio file, and where is it".

Used by both:
  - RoomService.get_audio_info -- the per-participant audio list clients see;
  - RoomAudioMixService.prepare_mix_input -- the input of the full-room mix.

Keeping both on this one function is what guarantees the full-room file is
always exactly the sum of the single files a client can list: a track is in
the mix if and only if it is in get_audio_info.

Where the playable file is depends on when the track was recorded:
  - since PR #316, record-service stores the capture itself as Ogg/Opus, so
    audio_info["filename"] (with audio_info["location"] =
    s3://{bucket}/{filename}) is already playable;
  - before that, "filename" is a raw .pcm capture and the playable Ogg is the
    old derivative (audio_info["derivative_object_key"], plus
    "derivative_bucket" when it was recorded).
Anything that does not end in ".ogg" (a legacy .pcm track whose derivative
never finished) is not playable: neither a client nor the mix can read it.
"""

from dataclasses import dataclass

from orchestrator_service.services.postgresql.models import Track

_S3_SCHEME = "s3://"
_PLAYABLE_SUFFIX = ".ogg"


@dataclass(frozen=True)
class PlayableAudio:
    object_key: str
    # None only if audio_info has no usable bucket at all. get_audio_info
    # doesn't need it; the mix treats it as a broken invariant (see
    # RoomAudioMixService.prepare_mix_input) rather than dropping the track.
    bucket: str | None


def _non_empty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _bucket_from_location(location: object) -> str | None:
    """Bucket part of `s3://{bucket}/{key}` (tracks.audio_info["location"]).

    For a new track this is exactly where the Ogg file lives. For a legacy
    derivative it is the raw capture's location, which matches only because
    audio-processing-service wrote the derivative back into the bucket it
    read the raw file from.
    """
    if not isinstance(location, str) or not location.startswith(_S3_SCHEME):
        return None
    bucket = location[len(_S3_SCHEME):].split("/", 1)[0]
    return bucket or None


def playable_derivative(track: Track) -> PlayableAudio | None:
    """Return where the track's playable Ogg file lives, or None if it has none.

    (Name kept from the derivative era; it now covers both new and legacy
    tracks, see the module doc.)

    Never falls back to orchestrator's own MINIO_BUCKET: that setting is a
    LiveKit-era value that differs from the bucket record-service and
    audio-processing-service actually use.
    """
    return playable_from_audio_info(track.audio_info or {})


def playable_from_audio_info(audio_info: dict) -> PlayableAudio | None:
    """Same as playable_derivative, for callers that only hold tracks.audio_info."""
    object_key = _non_empty_str(audio_info.get("derivative_object_key"))
    bucket = _non_empty_str(audio_info.get("derivative_bucket")) if object_key else None
    if object_key is None:
        object_key = _non_empty_str(audio_info.get("filename"))
    if object_key is None or not object_key.endswith(_PLAYABLE_SUFFIX):
        return None

    return PlayableAudio(
        object_key=object_key,
        bucket=bucket or _bucket_from_location(audio_info.get("location")),
    )
