"""iter_segments: what happens when a Whisper decode runs into a repetition loop.

The model is never loaded: ``_transcribe_with_whisper`` is replaced.
"""

import sys
import unittest
from unittest.mock import MagicMock

import numpy as np

try:
    import faster_whisper  # noqa: F401
except ImportError:  # CI installs only numpy
    sys.modules["faster_whisper"] = MagicMock()

from stt_service.service.vad_chunk_alignment import pack_speech_with_silence
from stt_service.service.whisper_vad_transcriber import (
    PreparedAudio,
    TranscriptionStats,
    VadWhisperTranscriber,
)

RATE = 16_000


def word(text: str, at: float, compression: float = 1.0, probability: float = 0.9) -> dict:
    metadata = {"temperature": 0.0, "avg_logprob": -0.2, "compression_ratio": compression, "no_speech_prob": 0.0}
    return {"start": at, "end": at + 0.1, "text": text, "probability": probability, "metadata": metadata}


def run_prepared(span_seconds: list[tuple[int, int]], decodes: list[list[dict]]):
    """Segments and the prepared audio when Whisper returns ``decodes``, one per call."""
    audio = np.zeros(20 * RATE, dtype=np.float32)
    spans = [{"start": a * RATE, "end": b * RATE} for a, b in span_seconds]
    prepared = PreparedAudio(audio, spans, pack_speech_with_silence(audio, spans), TranscriptionStats())
    transcriber = VadWhisperTranscriber(
        model_size="unused", compute_type="int8", cpu_threads=1, temperature=0.0, language="vi",
        vad_model_path="unused",
    )
    transcriber._model = MagicMock()
    transcriber._transcribe_with_whisper = MagicMock(side_effect=decodes)
    return list(transcriber.iter_segments(prepared)), prepared


def run(span_seconds: list[tuple[int, int]], decodes: list[list[dict]]):
    """Like run_prepared, with the stats instead of the prepared audio."""
    segments, prepared = run_prepared(span_seconds, decodes)
    return segments, prepared.stats


class RepetitionRerunTest(unittest.TestCase):
    def test_looping_chunk_is_decoded_again_span_by_span(self) -> None:
        segments, stats = run(
            [(0, 2), (4, 6)],
            [
                [word("tên", 0.5, 17.0), word("tên", 3.0, 17.0)],
                [word("xin", 0.2)],
                [word("chào", 0.2)],
            ],
        )

        self.assertEqual([s.text for s in segments], ["xin", "chào"])
        self.assertTrue(all(s.metadata["rerun"] for s in segments))
        self.assertEqual((stats.whisper_calls, stats.rerun_repetition, stats.rerun_empty), (3, 2, 0))
        self.assertEqual(stats.dropped_repetition, 0)

    def test_a_span_that_still_loops_is_dropped_and_counted(self) -> None:
        # Whisper gives every word of one decode the same compression_ratio.
        with self.assertLogs(level="WARNING") as logs:
            segments, stats = run(
                [(0, 2), (4, 6)],
                [
                    [word("tên", 0.5, 17.0), word("tên", 0.9, 17.0)],
                    [word("tên", 0.2, 9.0), word("tên", 0.5, 9.0)],
                    [word("chào", 0.2)],
                ],
            )

        self.assertEqual([(s.start, s.text) for s in segments], [(4.0, "chào")])
        self.assertEqual(stats.dropped_repetition, 1)
        self.assertIn("dropped", logs.output[0])
        self.assertIn("2 words lost", logs.output[0])

    def test_one_span_chunk_that_loops_is_dropped_and_counted(self) -> None:
        with self.assertLogs(level="WARNING"):
            segments, stats = run([(0, 2)], [[word("tên", 0.2, 17.0), word("tên", 0.8, 17.0)]])

        self.assertEqual(segments, [])
        self.assertEqual(stats.whisper_calls, 1)  # nothing to decode again: the span is the whole chunk
        self.assertEqual(stats.dropped_repetition, 1)

    def test_normal_decode_is_not_repeated_or_counted(self) -> None:
        segments, stats = run([(0, 2), (4, 6)], [[word("xin", 0.5), word("chào", 3.0)]])

        self.assertEqual([s.text for s in segments], ["xin", "chào"])
        self.assertEqual(stats.whisper_calls, 1)
        self.assertEqual(stats.dropped_repetition, 0)


if __name__ == "__main__":
    unittest.main()
