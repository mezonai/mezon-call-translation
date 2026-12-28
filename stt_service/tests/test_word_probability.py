"""Each segment's metadata lists Whisper's probability for every word of its text.

The model is never loaded: ``_transcribe_with_whisper`` is replaced, except in
one test, which replaces only the model's ``transcribe``.
"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
from test_repetition_rerun import run, word

from stt_service.service.whisper_vad_transcriber import VadWhisperTranscriber, drop_hallucinations


def words_of(segment) -> list[tuple[str, float]]:
    return [(w["word"], w["probability"]) for w in segment.metadata["words"]]


class WordProbabilityTest(unittest.TestCase):
    def test_words_follow_the_text_of_each_span(self) -> None:
        segments, _ = run(
            [(0, 2), (4, 6)],
            [[word("xin", 0.5, probability=0.98), word("chào", 0.9, probability=0.4123),
              word("anh", 3.0, probability=0.756)]],
        )

        self.assertEqual([s.text for s in segments], ["xin chào", "anh"])
        self.assertEqual(words_of(segments[0]), [("xin", 0.98), ("chào", 0.41)])
        self.assertEqual(words_of(segments[1]), [("anh", 0.76)])

    def test_a_span_decoded_again_has_the_probabilities_of_that_decode(self) -> None:
        segments, _ = run(
            [(0, 2), (4, 6)],
            [
                [word("tên", 0.5, 17.0, probability=0.2), word("tên", 3.0, 17.0, probability=0.2)],
                [word("xin", 0.2, probability=0.81)],
                [word("chào", 0.2, probability=0.67)],
            ],
        )

        self.assertEqual([words_of(s) for s in segments], [[("xin", 0.81)], [("chào", 0.67)]])

    def test_dropped_looping_words_are_not_listed(self) -> None:
        with self.assertLogs(level="WARNING"):
            segments, _ = run(
                [(0, 2), (4, 6)],
                [
                    [word("tên", 0.5, 17.0), word("tên", 0.9, 17.0)],
                    [word("tên", 0.2, 9.0), word("tên", 0.5, 9.0)],
                    [word("chào", 0.2, probability=0.7)],
                ],
            )

        self.assertEqual([words_of(s) for s in segments], [[("chào", 0.7)]])

    def test_whisper_word_probability_reaches_the_metadata_without_spam_words(self) -> None:
        def decoded(text: str, probability: float, at: float):
            return SimpleNamespace(start=at, end=at + 0.1, word=f" {text}", probability=probability)

        spam = "hay subscribe cho kenh".split()
        segment = SimpleNamespace(
            temperature=0.0, avg_logprob=-0.2, compression_ratio=1.0, no_speech_prob=0.0,
            words=[decoded("xin", 0.93, 0.1), *(decoded(t, 0.99, 0.5) for t in spam), decoded("chào", 0.52, 1.0)],
        )
        transcriber = VadWhisperTranscriber(
            model_size="unused", compute_type="int8", cpu_threads=1, temperature=0.0, language="vi",
            vad_model_path="unused",
        )
        transcriber._model = MagicMock()
        transcriber._model.transcribe.return_value = (iter([segment]), None)

        kept, dropped = drop_hallucinations(
            transcriber._transcribe_with_whisper(np.zeros(16_000, dtype=np.float32))
        )

        self.assertEqual([(w["text"], w["probability"]) for w in kept], [("xin", 0.93), ("chào", 0.52)])
        self.assertEqual([(w["text"], w["probability"]) for w in dropped], [(t, 0.99) for t in spam])

    def test_metadata_stays_json_serializable(self) -> None:
        segments, _ = run([(0, 2)], [[word("xin", 0.5, probability=np.float32(0.876))]])

        self.assertEqual(json.loads(json.dumps(segments[0].metadata))["words"], [{"word": "xin", "probability": 0.88}])


if __name__ == "__main__":
    unittest.main()
