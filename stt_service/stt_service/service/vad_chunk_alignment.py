"""Pack VAD speech spans into Whisper chunks and map transcripts back to them.

Speech spans are packed into chunks of at most 30 seconds with a short silence
between spans. While packing, each span records where it sits in the chunk
(``packed_start``/``packed_end``) and in the source recording
(``source_start``/``source_end``), all in samples. Whisper's word timestamps
(seconds, chunk time) are then used to give every word to one span; no audio
marker is needed, and a sentence running across two spans is split between them.

This module only depends on numpy so it can be unit tested without models.
"""

from __future__ import annotations

import numpy as np

from stt_service.constants.constants import WHISPER_SAMPLE_RATE

# Algorithm profile, versioned in code on purpose: changing one requires a
# transcript QA run.
MAX_PACKED_S = 30.0
SILENCE_GAP_S = 0.5


def pack_speech_with_silence(
    audio: np.ndarray,
    spans: list[dict],
    gap_s: float = SILENCE_GAP_S,
    max_s: float = MAX_PACKED_S,
    sampling_rate: int = WHISPER_SAMPLE_RATE,
) -> list[dict]:
    """Pack source spans into chunks of at most ``max_s`` seconds.

    Returns a list of ``{"audio": np.ndarray, "children": [...]}``. Each child
    has ``speech_id``, ``source_start``, ``source_end``, ``packed_start`` and
    ``packed_end``, all in samples.
    """
    max_samples = round(max_s * sampling_rate)
    gap = np.zeros(round(gap_s * sampling_rate), dtype=np.float32)
    chunks: list[dict] = []
    parts: list[np.ndarray] = []
    children: list[dict] = []
    cursor = 0

    def flush() -> None:
        nonlocal parts, children, cursor
        if children:
            chunks.append(
                {
                    "audio": np.ascontiguousarray(np.concatenate(parts), dtype=np.float32),
                    "children": children,
                }
            )
        parts, children, cursor = [], [], 0

    for speech_id, span in enumerate(spans):
        start, end = int(span["start"]), int(span["end"])
        speech = audio[start:end]
        if len(speech) > max_samples:
            raise ValueError("A VAD span is longer than the packed chunk limit")
        if children and cursor + len(gap) + len(speech) > max_samples:
            flush()
        if children:
            parts.append(gap)
            cursor += len(gap)
        children.append(
            {
                "speech_id": speech_id,
                "source_start": start,
                "source_end": end,
                "packed_start": cursor,
                "packed_end": cursor + len(speech),
            }
        )
        parts.append(speech)
        cursor += len(speech)
    flush()
    return chunks


def packed_to_source_seconds(
    time_s: float,
    child: dict,
    sampling_rate: int = WHISPER_SAMPLE_RATE,
) -> float:
    """Convert a chunk time to source time using the child's own offset."""
    packed_start = child["packed_start"] / sampling_rate
    packed_end = child["packed_end"] / sampling_rate
    clamped = min(max(time_s, packed_start), packed_end)
    return child["source_start"] / sampling_rate + (clamped - packed_start)


def _distance(point: float, low: float, high: float) -> float:
    """Zero inside [low, high], otherwise the distance to the nearest edge."""
    return max(low - point, 0.0, point - high)


def assign_words(
    words: list[dict],
    children: list[dict],
    sampling_rate: int = WHISPER_SAMPLE_RATE,
) -> list[list[dict]]:
    """Give each word (chunk seconds) to the child holding its midpoint.

    A midpoint that falls in the silence between two spans goes to the nearer
    one (the earlier one on a tie). Word order is kept within each slot.
    """
    bounds = [
        (child["packed_start"] / sampling_rate, child["packed_end"] / sampling_rate)
        for child in children
    ]
    slots: list[list[dict]] = [[] for _ in children]
    for word in words:
        middle = (float(word["start"]) + float(word["end"])) / 2
        index = min(
            range(len(bounds)),
            key=lambda i: (_distance(middle, *bounds[i]), i),
        )
        slots[index].append(word)
    return slots
