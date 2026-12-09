"""Room OGG mixing, OGG inspection, and the legacy PCM transcode, via subprocesses.

mix_ogg_tracks / probe_ogg_duration serve the full-room mix: its inputs are
the agent's original Ogg/Opus recordings (since record-service stores the
capture as Ogg directly, there is no PCM step in front of it any more).

transcode_pcm_to_ogg is the retired PCM -> OGG derivative step, kept only
while the derivative consumer still exists. Its command line was recovered
from the deleted agent-side encoder (agents/src/services/
audio_recording_manager.py, see git history), kept identical so the output
matched what client/bot integrated against (audio-ingestion PLAN.md D20).

File-based rather than piped (see infra/storage.py's docstring for why):
every command here reads and writes local files.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from audio_processing_service.config import TranscodeConfig


class TranscodeError(Exception):
    pass


async def transcode_pcm_to_ogg(
    input_path: Path,
    output_path: Path,
    config: TranscodeConfig,
    sample_rate: int | None = None,
    channels: int | None = None,
) -> None:
    """sample_rate/channels declare the *input* raw PCM's actual format
    (ffmpeg needs this -- raw PCM has no header to sniff it from) and default
    to config's values for callers that don't have a per-task rate. Pass the
    task's own capture rate here instead of relying on the global default --
    it only holds for one capture source (audio-ingestion PLAN.md D28 point 1
    hardcoded it before a second real rate, the agent's 24kHz TTS track
    D3x, existed)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    args = [
        config.ffmpeg_path,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-f", "s16le",
        "-ar", str(sample_rate or config.sample_rate),
        "-ac", str(channels or config.channels),
        "-i", str(input_path),
        "-c:a", "libopus",
        "-b:a", f"{config.opus_bitrate_kbps}k",
        "-vbr", "on",
        "-application", "voip",
        "-f", "ogg",
        str(output_path),
    ]

    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    try:
        _, stderr = await asyncio.wait_for(
            process.communicate(), timeout=config.ffmpeg_timeout_seconds
        )
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise TranscodeError(
            f"ffmpeg timed out after {config.ffmpeg_timeout_seconds}s: {input_path.name}"
        )

    if process.returncode != 0:
        raise TranscodeError(
            f"ffmpeg exited {process.returncode} for {input_path.name}: "
            f"{stderr.decode(errors='replace')[:1000]}"
        )

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise TranscodeError(f"ffmpeg produced no output for {input_path.name}")


async def _run_audio_command(
    args: list[str], *, timeout_seconds: float, operation: str,
) -> bytes:
    """Collect command output and stop the child on timeout or cancellation."""
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise TranscodeError("Audio command timeout must be finite and positive")
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise TranscodeError(f"Could not start {operation}: {exc}") from exc

    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=timeout_seconds,
        )
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.communicate()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise TranscodeError(f"{operation} timed out after {timeout_seconds}s") from exc

    if process.returncode != 0:
        raise TranscodeError(
            f"{operation} exited {process.returncode}: {stderr.decode(errors='replace')[:1000]}"
        )
    return stdout


@dataclass(frozen=True)
class MixTrack:
    """One already-downloaded room track and where it starts on the room timeline."""

    path: Path
    offset_ns: int  # >= 0, relative to the room timeline origin


# amix's own normalization divides every input by the number of active
# inputs. Every track is silence-padded for its whole lifetime, so all of
# them are "active" all the time and each voice would end up at 1/N volume.
# Sum at unity gain instead and let a soft limiter catch the peaks of
# overlapping speech. level=false turns off alimiter's auto-level, which
# would otherwise add make-up gain on top of the limiting.
_MIX_LIMITER = "alimiter=limit=0.95:attack=5:release=50:level=false"


async def mix_ogg_tracks(
    tracks: Sequence[MixTrack],
    output_path: Path,
    config: TranscodeConfig,
    *,
    timeout_seconds: float,
    sample_rate: int | None = None,
) -> None:
    """Mix local OGG/Opus tracks at their offsets into one new OGG/Opus file.

    sample_rate is the output rate (the worker passes
    RoomMixConfig.sample_rate); it defaults to config.sample_rate. Channels,
    bitrate and the ffmpeg path always come from config.

    Each input is resampled to the output format following its own
    timestamps (aresample async=1:first_pts=0): the first sample lands at 0,
    so the container's own start time can't shift it, and a hole inside the
    file -- e.g. a multipart upload that lost a part while MinIO was full --
    is filled with silence instead of pulling the rest of that track earlier.
    The now gap-free stream is then renumbered by sample count
    (asetpts=N/SR/TB) and delayed by its offset in whole samples.

    No -xerror here (unlike the probes): a single damaged packet inside one
    long track shouldn't fail the whole room's mix -- ffmpeg skips it.
    """
    if not tracks:
        raise TranscodeError("Room audio mix requires at least one track")
    if config.channels not in (1, 2):
        raise TranscodeError("Room audio mix supports mono or stereo output")
    rate = config.sample_rate if sample_rate is None else sample_rate
    if rate <= 0:
        raise TranscodeError(f"Invalid room audio mix sample rate: {rate}")
    if output_path.exists():
        raise TranscodeError(f"Mix output already exists: {output_path}")

    layout = "mono" if config.channels == 1 else "stereo"
    args = [config.ffmpeg_path, "-hide_banner", "-loglevel", "error", "-nostdin", "-n"]
    filters = []
    for index, track in enumerate(tracks):
        if track.offset_ns < 0:
            raise TranscodeError(f"Invalid offset_ns for track {index}: {track.offset_ns}")
        # Round once at the target sample rate, without a float timestamp.
        delay_samples = (track.offset_ns * rate + 500_000_000) // 1_000_000_000
        args.extend(["-i", str(track.path)])
        filters.append(
            f"[{index}:a:0]aresample={rate}:async=1:first_pts=0,"
            f"aformat=sample_fmts=fltp:channel_layouts={layout},"
            f"asetpts=N/SR/TB,adelay={delay_samples}S:all=1[a{index}]"
        )

    inputs = "".join(f"[a{index}]" for index in range(len(tracks)))
    filters.append(
        f"{inputs}amix=inputs={len(tracks)}:duration=longest:"
        f"dropout_transition=0:normalize=0,{_MIX_LIMITER}[out]"
    )
    args.extend([
        "-filter_complex", ";".join(filters), "-map", "[out]",
        "-c:a", "libopus", "-b:a", f"{config.opus_bitrate_kbps}k",
        "-vbr", "on", "-application", "voip", "-f", "ogg", str(output_path),
    ])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    await _run_audio_command(args, timeout_seconds=timeout_seconds, operation="Room audio mix")
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise TranscodeError("Room audio mix produced no output")


async def probe_ogg_duration(
    output_path: Path, *, ffprobe_path: str, timeout_seconds: float,
) -> float:
    """Check OGG/Opus stream metadata and return its positive duration.

    Used both as a defensive check on every downloaded input track and on
    the mixed output. Reads container/stream headers only (no full decode).
    """
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise TranscodeError("Cannot inspect missing or empty audio output")
    stdout = await _run_audio_command([
        ffprobe_path, "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_name,codec_type:format=format_name,duration",
        "-of", "json", str(output_path),
    ], timeout_seconds=timeout_seconds, operation="OGG output probe")
    try:
        info = json.loads(stdout)
        streams = info["streams"]
        container = info["format"]
        if not streams or streams[0]["codec_type"] != "audio" or streams[0]["codec_name"] != "opus":
            raise ValueError("Expected an Opus audio stream")
        if "ogg" not in container["format_name"].split(","):
            raise ValueError("Expected an OGG container")
        duration = float(container["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Expected a finite, positive duration")
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        raise TranscodeError(f"Invalid OGG/Opus output metadata: {exc}") from exc
    return duration
