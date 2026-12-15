import unittest

import numpy as np

from stt_service.service.vad_chunk_alignment import (
    assign_words,
    pack_speech_with_silence,
    packed_to_source_seconds,
)

SR = 16_000


def span(start, end):
    return {"start": int(start * SR), "end": int(end * SR)}


def word(start, end, text):
    return {"start": start, "end": end, "text": text, "metadata": None}


def three_children():
    """A 0-5, B 8-14, C 17-20 in the source; 0-5, 5.5-11.5, 12-15 packed."""
    audio = np.zeros(20 * SR, dtype=np.float32)
    chunks = pack_speech_with_silence(audio, [span(0, 5), span(8, 14), span(17, 20)])
    return chunks[0]["children"]


def texts(slots):
    return [[item["text"] for item in slot] for slot in slots]


class PackTest(unittest.TestCase):
    def test_table_matches_example(self):
        children = three_children()
        table = [
            (c["packed_start"] / SR, c["packed_end"] / SR, c["source_start"] / SR)
            for c in children
        ]
        self.assertEqual(table, [(0, 5, 0), (5.5, 11.5, 8), (12, 15, 17)])

    def test_gap_is_silence_and_speech_is_unchanged(self):
        audio = np.arange(1, 10 * SR + 1, dtype=np.float32)
        chunk = pack_speech_with_silence(audio, [span(0, 2), span(5, 7)])[0]
        self.assertEqual(len(chunk["audio"]), int(4.5 * SR))
        self.assertTrue(np.all(chunk["audio"][2 * SR : int(2.5 * SR)] == 0))
        np.testing.assert_array_equal(chunk["audio"][int(2.5 * SR) :], audio[5 * SR : 7 * SR])

    def test_chunks_never_exceed_limit(self):
        audio = np.zeros(100 * SR, dtype=np.float32)
        spans = [span(0, 14), span(20, 35), span(40, 41), span(50, 80)]
        chunks = pack_speech_with_silence(audio, spans)
        self.assertTrue(all(len(c["audio"]) <= 30 * SR for c in chunks))
        self.assertEqual(
            [[child["speech_id"] for child in c["children"]] for c in chunks],
            [[0, 1], [2], [3]],
        )

    def test_span_longer_than_limit_is_rejected(self):
        audio = np.zeros(40 * SR, dtype=np.float32)
        with self.assertRaises(ValueError):
            pack_speech_with_silence(audio, [span(0, 31)])

    def test_no_spans(self):
        self.assertEqual(pack_speech_with_silence(np.zeros(SR, dtype=np.float32), []), [])

    def test_packed_to_source_uses_each_childs_offset(self):
        children = three_children()
        self.assertAlmostEqual(packed_to_source_seconds(5.7, children[1]), 8.2)
        self.assertAlmostEqual(packed_to_source_seconds(12.1, children[2]), 17.1)


class AssignWordsTest(unittest.TestCase):
    def test_sentence_across_two_spans_is_split(self):
        words = [
            word(4.0, 4.2, "cam"), word(4.2, 4.4, "on"), word(4.4, 4.6, "cac"),
            word(4.6, 5.2, "ban"), word(5.6, 5.9, "hom"), word(5.9, 6.5, "nay"),
            word(12.1, 12.4, "chao"),
        ]
        slots = assign_words(words, three_children())
        self.assertEqual(texts(slots), [["cam", "on", "cac", "ban"], ["hom", "nay"], ["chao"]])

    def test_midpoint_in_silence_goes_to_nearest_span(self):
        slots = assign_words([word(5.0, 5.2, "a"), word(5.3, 5.5, "b")], three_children())
        self.assertEqual(texts(slots), [["a"], ["b"], []])

    def test_word_past_the_end_stays_in_last_span(self):
        slots = assign_words([word(15.2, 15.6, "z")], three_children())
        self.assertEqual(texts(slots), [[], [], ["z"]])

    def test_span_without_words_is_left_empty(self):
        slots = assign_words([word(0.2, 0.5, "a")], three_children())
        self.assertEqual(texts(slots), [["a"], [], []])

    def test_equal_offsets_are_still_told_apart(self):
        # The source pause equals the inserted gap, so both offsets are 0.
        audio = np.zeros(11 * SR, dtype=np.float32)
        children = pack_speech_with_silence(audio, [span(0, 5), span(5.5, 10.5)])[0]["children"]
        slots = assign_words([word(1.0, 1.5, "a"), word(6.0, 6.5, "b")], children)
        self.assertEqual(texts(slots), [["a"], ["b"]])


if __name__ == "__main__":
    unittest.main()
