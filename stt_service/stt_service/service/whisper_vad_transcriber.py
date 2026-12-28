"""Sequential Whisper transcription over VAD speech spans.

Speech spans are packed into chunks of at most 30 seconds separated by short
silences, decoded once per chunk, and mapped back to their source spans word by
word using Whisper's word timestamps (see ``vad_chunk_alignment``). A span that
got no word is decoded again on its own, and so is every span of a chunk whose
decode ran into a repetition loop. Output timestamps are always the VAD span's
source time.

The STT service receives headerless PCM16.  This module therefore
only accepts an already decoded, mono float32 waveform at 16 kHz; it must not
try to infer a container format from a recording path.
"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

import numpy as np
from faster_whisper import WhisperModel

from stt_service.constants.constants import WHISPER_SAMPLE_RATE
from stt_service.service import silero_v63_vad
from stt_service.service.vad_chunk_alignment import (
    assign_words,
    pack_speech_with_silence,
)

logger = logging.getLogger(__name__)

MAX_VAD_SEGMENT_S = 30.0
# Text that compresses better than this is a repetition loop (Whisper's default).
MAX_COMPRESSION_RATIO = 2.4

# Algorithm profile. These are intentionally code-versioned rather than
# deployment environment variables: changing one requires a transcript QA run.
VAD_THRESHOLD = 0.5
VAD_NEG_THRESHOLD_OFFSET = 0.15
VAD_MIN_SPEECH_DURATION_MS = 250
VAD_MIN_SILENCE_DURATION_MS = 1000
VAD_SPEECH_PAD_MS = 250

HALLUCINATION_BLACKLIST = (
    "hay subscribe cho kenh ghien mi go de khong bo lo nhung video hap dan",
    "de khong bo lo nhung video hap dan",
    "cam on cac ban da theo doi va hen gap lai",
    "hay subscribe cho kenh la la school",
    "hay subscribe cho kenh",
)


@dataclass(frozen=True)
class VadTranscriptionSegment:
    """One transcript whose time range is owned by a source VAD span."""

    start: float
    end: float
    text: str
    metadata: dict | None = None


@dataclass(frozen=True)
class DroppedSegment:
    """Words of one VAD span that were left out of its transcript, and why."""

    start: float
    end: float
    text: str
    # "loop": the decode ran into a repetition loop. "blacklist": known Whisper spam.
    filter_reason: str
    metadata: dict


@dataclass
class TranscriptionStats:
    """Decode counters for one recording, updated while segments are yielded."""

    whisper_calls: int = 0
    rerun_empty: int = 0
    rerun_repetition: int = 0
    # Spans whose whole text was thrown away because its decode looped.
    dropped_repetition: int = 0
    elapsed_sec: float = 0.0


@dataclass
class PreparedAudio:
    """VAD and packed audio work prepared once for one recording."""

    audio: np.ndarray
    spans: list[dict]
    packed_chunks: list[dict]
    stats: TranscriptionStats
    # Filled by iter_segments before it yields the segments of a chunk. The
    # consumer may empty it at any time.
    dropped: list[DroppedSegment] = field(default_factory=list)

    @property
    def duration_after_vad_sec(self) -> float:
        return sum(span["end"] - span["start"] for span in self.spans) / WHISPER_SAMPLE_RATE


def make_vad_options():
    """Build the fixed, tested VAD profile for transcription."""
    from faster_whisper.vad import VadOptions

    return VadOptions(
        threshold=VAD_THRESHOLD,
        neg_threshold=max(0.01, VAD_THRESHOLD - VAD_NEG_THRESHOLD_OFFSET),
        min_speech_duration_ms=VAD_MIN_SPEECH_DURATION_MS,
        max_speech_duration_s=MAX_VAD_SEGMENT_S,
        min_silence_duration_ms=VAD_MIN_SILENCE_DURATION_MS,
        speech_pad_ms=VAD_SPEECH_PAD_MS,
    )


def detect_speech(audio: np.ndarray) -> list[dict]:
    """Return non-overlapping 16 kHz speech spans in original audio time."""
    from faster_whisper.vad import get_speech_timestamps

    timestamps = get_speech_timestamps(
        audio,
        vad_options=make_vad_options(),
        sampling_rate=WHISPER_SAMPLE_RATE,
    )
    spans = [
        {"start": max(0, int(item["start"])), "end": min(len(audio), int(item["end"]))}
        for item in timestamps
        if int(item["end"]) > int(item["start"])
    ]
    spans.sort(key=lambda item: item["start"])
    if any(
        current["start"] < previous["end"]
        for previous, current in zip(spans, spans[1:])
    ):
        raise RuntimeError("VAD returned overlapping speech spans")
    return spans


def normalize_tokens(text: str) -> list[str]:
    """Normalize Vietnamese/ASCII tokens for robust phrase matching."""
    decomposed = unicodedata.normalize("NFD", text.lower())
    unaccented = "".join(
        character
        for character in decomposed
        if unicodedata.category(character) != "Mn"
    ).replace(chr(0x0111), "d")
    return re.findall(r"[a-z0-9]+", unaccented)


def filter_whisper_hallucinations(
    tokens: list[dict],
    decoder_boundaries: list[int],
) -> tuple[list[dict], list[int]]:
    """Remove known Whisper spam before segments are assigned to VAD spans.

    This operates on the complete raw output of one Whisper decode, so a
    phrase is still detectable when it would later be split across VAD spans.
    """
    normalized = [
        parts[0] if len(parts) == 1 else ""
        for parts in (normalize_tokens(token["text"]) for token in tokens)
    ]
    remove_indexes: set[int] = set()
    for phrase in HALLUCINATION_BLACKLIST:
        expected = normalize_tokens(phrase)
        for index in range(len(tokens) - len(expected) + 1):
            if normalized[index : index + len(expected)] == expected:
                remove_indexes.update(range(index, index + len(expected)))

    if not remove_indexes:
        return tokens, decoder_boundaries

    filtered = []
    raw_to_filtered = [0] * (len(tokens) + 1)
    for index, token in enumerate(tokens):
        raw_to_filtered[index] = len(filtered)
        if index not in remove_indexes:
            filtered.append(token)
    raw_to_filtered[len(tokens)] = len(filtered)

    remapped_boundaries = []
    for boundary in decoder_boundaries:
        remapped = raw_to_filtered[boundary]
        if 0 < remapped < len(filtered) and remapped not in remapped_boundaries:
            remapped_boundaries.append(remapped)
    return filtered, remapped_boundaries


def text_tokens(text: str, metadata: dict | None = None) -> list[dict]:
    """Split decoded text into the tokens used by the hallucination filter."""
    return [{"text": token, "metadata": metadata} for token in text.strip().split()]


def drop_hallucinations(segments: list[dict]) -> tuple[list[dict], list[dict]]:
    """Apply the blacklist across one whole decode, keeping segment boundaries.

    Filtering the concatenated tokens still catches a phrase that Whisper split
    over two segments. Returns the segments kept, and those left without text.
    """
    tokens = [
        token
        for index, segment in enumerate(segments)
        for token in text_tokens(segment["text"], metadata={"segment": index})
    ]
    kept, _ = filter_whisper_hallucinations(tokens, [])
    words: dict[int, list[str]] = {}
    for token in kept:
        words.setdefault(token["metadata"]["segment"], []).append(token["text"])
    remaining = [
        {**segment, "text": " ".join(words[index])}
        for index, segment in enumerate(segments)
        if index in words
    ]
    return remaining, [segment for index, segment in enumerate(segments) if index not in words]


def is_repetition(word: dict) -> bool:
    """Whether the word comes from a decoded segment that looped."""
    return (word.get("metadata") or {}).get("compression_ratio", 0.0) > MAX_COMPRESSION_RATIO


def average_metadata(segments: list[dict]) -> dict | None:
    """Average Whisper's quality metrics over the words they belong to."""
    weighted = [
        (segment["metadata"], len(segment["text"].split()))
        for segment in segments
        if segment.get("metadata")
    ]
    total = sum(count for _, count in weighted)
    if not total:
        return None
    return {
        key: sum(metrics[key] * count for metrics, count in weighted) / total
        for key in ("temperature", "avg_logprob", "compression_ratio", "no_speech_prob")
    }


def word_probabilities(words: list[dict]) -> list[dict]:
    """Whisper's probability for each word of a segment, in text order."""
    return [
        {"word": word["text"], "probability": round(float(word["probability"]), 2)}
        for word in words
    ]


def segment_metadata(words: list[dict], rerun: bool) -> dict:
    """Quality metrics and word probabilities of the words of one span."""
    return {**(average_metadata(words) or {}), "rerun": rerun, "words": word_probabilities(words)}


def dropped_segment(child: dict, words: list[dict], reason: str, rerun: bool) -> DroppedSegment:
    """Describe the words dropped from one span, timed like its transcript."""
    return DroppedSegment(
        start=round(child["source_start"] / WHISPER_SAMPLE_RATE, 3),
        end=round(child["source_end"] / WHISPER_SAMPLE_RATE, 3),
        text=" ".join(word["text"] for word in words),
        filter_reason=reason,
        metadata=segment_metadata(words, rerun),
    )


class VadWhisperTranscriber:
    """Coordinates sequential Whisper decoding of packed VAD spans."""

    def __init__(
        self,
        *,
        model_size: str | Path,
        compute_type: str,
        cpu_threads: int,
        temperature: list[float] | float,
        language: str | None,
        vad_model_path: str | Path,
    ) -> None:
        if cpu_threads < 1:
            raise ValueError("cpu_threads must be positive")

        if isinstance(temperature, list):
            if any(t < 0 for t in temperature):
                raise ValueError("temperatures must be non-negative")
        elif temperature < 0:
            raise ValueError("temperature must be non-negative")

        # Accept either a faster-whisper model name (e.g. ``large-v3-turbo``)
        # or an explicit local CTranslate2 directory for offline deployments.
        self._model_size = model_size
        self._compute_type = compute_type
        self._cpu_threads = cpu_threads
        self._temperature = temperature
        self._language = language
        self._vad_model_path = vad_model_path
        self._model: WhisperModel | None = None

    def initialize(self) -> None:
        """Load/cache the models before accepting Redis work."""
        if self._model is None:
            self._model = WhisperModel(
                str(self._model_size),
                device="cpu",
                compute_type=self._compute_type,
                cpu_threads=self._cpu_threads,
                # This must stay one: the production flow owns one model worker
                # and processes one recording/batch sequence at a time.
                num_workers=1,
            )

        # Load the Silero v6.3 VAD during startup, not on the first recording.
        silero_v63_vad.install(self._vad_model_path)

    def _transcribe_with_whisper(self, audio: np.ndarray) -> list[dict]:
        """Decode one waveform into ``{start, end, text, probability, metadata}`` words.

        Each word carries its own probability and the quality metrics of the
        segment it came from.
        """
        if self._model is None:
            raise RuntimeError("VadWhisperTranscriber is not initialized")
        stream, _ = self._model.transcribe(
            audio,
            language=self._language,
            task="transcribe",
            beam_size=1,
            best_of=1,
            temperature=self._temperature,
            condition_on_previous_text=False,
            compression_ratio_threshold=MAX_COMPRESSION_RATIO,
            repetition_penalty=1.0,
            log_prob_threshold=-1.0,
            no_speech_threshold=0.6,
            without_timestamps=False,
            word_timestamps=True,
            vad_filter=False,
        )
        words = []
        for decoded in stream:
            metadata = {
                "temperature": decoded.temperature,
                "avg_logprob": decoded.avg_logprob,
                "compression_ratio": decoded.compression_ratio,
                "no_speech_prob": decoded.no_speech_prob,
            }
            words.extend(
                {
                    "start": word.start,
                    "end": word.end,
                    "text": word.word.strip(),
                    "probability": word.probability,
                    "metadata": metadata,
                }
                for word in decoded.words or []
                if word.word.strip()
            )
        return words

    def prepare_audio(self, audio: np.ndarray) -> PreparedAudio:
        """Create source spans and packed model inputs for one raw PCM recording."""
        if self._model is None:
            raise RuntimeError("VadWhisperTranscriber is not initialized")
        audio = np.ascontiguousarray(audio, dtype=np.float32)
        if audio.ndim != 1:
            raise ValueError(f"Expected mono waveform, got shape {audio.shape}")
        spans = detect_speech(audio)
        return PreparedAudio(
            audio=audio,
            spans=spans,
            packed_chunks=pack_speech_with_silence(audio, spans),
            stats=TranscriptionStats(),
        )

    def iter_segments(self, prepared: PreparedAudio) -> Iterator[VadTranscriptionSegment]:
        """Yield final segments in source order, one packed chunk at a time.

        Words left out of the transcript are added to ``prepared.dropped``.
        """
        if self._model is None:
            raise RuntimeError("VadWhisperTranscriber is not initialized")
        stats = prepared.stats

        for chunk_idx, chunk in enumerate(prepared.packed_chunks):
            children = chunk["children"]
            # Only time spent decoding is counted, not time the consumer takes
            # between yields.
            started = time.perf_counter()
            decoded, spam = drop_hallucinations(self._transcribe_with_whisper(chunk["audio"]))
            stats.whisper_calls += 1
            logger.debug(
                "Chunk %d - Whisper result: %r",
                chunk_idx,
                [(w["start"], w["end"], w["text"]) for w in decoded],
            )

            # A one-span chunk is exactly that span: nothing to assign, and
            # decoding the same audio again would not change the result.
            rerun: set[int] = set()
            looped = False
            # At most one entry per span and reason: a later decode replaces an earlier one.
            dropped: dict[tuple[int, str], DroppedSegment] = {}
            if len(children) == 1:
                slots, spam_slots = [decoded], [spam]
            else:
                # A loop spreads its words over several spans and hides the
                # speech in them, so nothing from that decode can be trusted.
                looped = any(is_repetition(word) for word in decoded)
                slots = [[] for _ in children] if looped else assign_words(decoded, children)
                spam_slots = [[] for _ in children] if looped else assign_words(spam, children)
                rerun = {index for index, slot in enumerate(slots) if not slot}
            for index, words in enumerate(spam_slots):
                if words:
                    dropped[index, "blacklist"] = dropped_segment(children[index], words, "blacklist", rerun=False)

            for index in sorted(rerun):
                child = children[index]
                slots[index], spam = drop_hallucinations(
                    self._transcribe_with_whisper(prepared.audio[child["source_start"] : child["source_end"]])
                )
                if spam:
                    dropped[index, "blacklist"] = dropped_segment(child, spam, "blacklist", rerun=True)
                stats.whisper_calls += 1
                if looped:
                    stats.rerun_repetition += 1
                else:
                    stats.rerun_empty += 1
                logger.info(
                    "Chunk %d - span %d decoded again (%s)",
                    chunk_idx, child["speech_id"], "repetition" if looped else "no word",
                )
            stats.elapsed_sec += time.perf_counter() - started
            for index, slot in enumerate(slots):
                kept = [word for word in slot if not is_repetition(word)]
                looping = [word for word in slot if is_repetition(word)]
                if looping:
                    dropped[index, "loop"] = dropped_segment(children[index], looping, "loop", index in rerun)
                if slot and not kept:
                    stats.dropped_repetition += 1
                    logger.warning(
                        "Chunk %d - span %d dropped: its decode looped (compression_ratio above %.1f), %d words lost",
                        chunk_idx, children[index]["speech_id"], MAX_COMPRESSION_RATIO, len(slot),
                    )
                slots[index] = kept
            prepared.dropped.extend(dropped.values())

            for index, (child, slot) in enumerate(zip(children, slots)):
                text = " ".join(segment["text"] for segment in slot).strip()
                if not text:
                    continue
                yield VadTranscriptionSegment(
                    start=round(child["source_start"] / WHISPER_SAMPLE_RATE, 3),
                    end=round(child["source_end"] / WHISPER_SAMPLE_RATE, 3),
                    text=text,
                    metadata=segment_metadata(slot, index in rerun),
                )

    def shutdown(self) -> None:
        """Release the reference held to the model."""
        self._model = None
