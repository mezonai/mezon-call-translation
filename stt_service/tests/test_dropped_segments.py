"""Words left out of the transcript are kept in ``PreparedAudio.dropped``.

The model is never loaded: ``_transcribe_with_whisper`` is replaced.
"""

import json
import unittest

from test_repetition_rerun import run_prepared, word

from stt_service.models.save_transcription_task import SaveTranscriptionTask

SPAM = "Hãy subscribe cho kênh"


def spam(at: float) -> list[dict]:
    return [word(text, at + 0.1 * index, probability=0.95) for index, text in enumerate(SPAM.split())]


def summary(dropped) -> list[tuple]:
    return [(d.start, d.end, d.filter_reason, d.text) for d in dropped]


class DroppedSegmentsTest(unittest.TestCase):
    def test_looping_span_keeps_its_time_reason_and_word_probabilities(self) -> None:
        with self.assertLogs(level="WARNING"):
            segments, prepared = run_prepared(
                [(1, 3)], [[word("tên", 0.2, 17.0, probability=0.4), word("tên", 0.8, 17.0, probability=0.6)]]
            )

        self.assertEqual(segments, [])
        self.assertEqual(summary(prepared.dropped), [(1.0, 3.0, "loop", "tên tên")])
        metadata = prepared.dropped[0].metadata
        self.assertEqual(
            metadata["words"], [{"word": "tên", "probability": 0.4}, {"word": "tên", "probability": 0.6}]
        )
        self.assertEqual((metadata["compression_ratio"], metadata["rerun"]), (17.0, False))

    def test_blacklisted_words_are_cut_from_the_text_but_kept_apart(self) -> None:
        segments, prepared = run_prepared([(0, 3)], [[word("ok", 0.1), *spam(1.0), word("nhé", 2.0)]])

        self.assertEqual([s.text for s in segments], ["ok nhé"])
        self.assertEqual(summary(prepared.dropped), [(0.0, 3.0, "blacklist", SPAM)])
        self.assertEqual([w["probability"] for w in prepared.dropped[0].metadata["words"]], [0.95] * 4)

    def test_blacklisted_words_belong_to_the_span_they_were_heard_in(self) -> None:
        # In the chunk the second span starts at 2.5 s: 2 s of speech, 0.5 s of silence.
        segments, prepared = run_prepared([(0, 2), (4, 6)], [[word("xin", 0.5), *spam(3.0), word("chào", 4.0)]])

        self.assertEqual([(s.start, s.text) for s in segments], [(0.0, "xin"), (4.0, "chào")])
        self.assertEqual(summary(prepared.dropped), [(4.0, 6.0, "blacklist", SPAM)])

    def test_span_with_only_spam_is_decoded_again_and_reported_once(self) -> None:
        segments, prepared = run_prepared([(0, 2), (4, 6)], [[word("xin", 0.5), *spam(3.0)], spam(0.2)])

        self.assertEqual([s.text for s in segments], ["xin"])
        self.assertEqual(summary(prepared.dropped), [(4.0, 6.0, "blacklist", SPAM)])
        self.assertTrue(prepared.dropped[0].metadata["rerun"])

    def test_first_decode_of_a_looping_chunk_is_not_reported(self) -> None:
        segments, prepared = run_prepared(
            [(0, 2), (4, 6)],
            [[word("tên", 0.5, 17.0), *spam(3.0)], [word("xin", 0.2)], [word("chào", 0.2)]],
        )

        self.assertEqual([s.text for s in segments], ["xin", "chào"])
        self.assertEqual(prepared.dropped, [])

    def test_only_the_span_that_still_loops_is_reported(self) -> None:
        with self.assertLogs(level="WARNING"):
            segments, prepared = run_prepared(
                [(0, 2), (4, 6)],
                [[word("tên", 0.5, 17.0)], [word("tên", 0.2, 9.0)], [word("chào", 0.2)]],
            )

        self.assertEqual([s.text for s in segments], ["chào"])
        self.assertEqual(summary(prepared.dropped), [(0.0, 2.0, "loop", "tên")])
        self.assertTrue(prepared.dropped[0].metadata["rerun"])


class SaveTaskMessageTest(unittest.TestCase):
    def message(self, **extra) -> dict:
        return SaveTranscriptionTask(
            track_ref_id="track-1", segments=[], chunk_index=0, start_time=0.0, end_time=1.0,
            item_count=0, is_final=False, **extra,
        ).to_dict()

    def test_field_is_sent_only_when_something_was_dropped(self) -> None:
        dropped = [{"start": 0.0, "end": 1.0, "text": SPAM, "filter_reason": "blacklist", "metadata": {}}]

        self.assertNotIn("dropped_segments", self.message())
        self.assertEqual(json.loads(self.message(dropped_segments=dropped)["dropped_segments"]), dropped)


if __name__ == "__main__":
    unittest.main()
