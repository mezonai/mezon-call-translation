"""Transcript turns carry start_ns/end_ns for the dashboard's audio sync, and these
timing fields never reach the LLM prompts."""

import unittest
from typing import Any

from orchestrator_service.services.summary_service import build_transcript_turns
from orchestrator_service.utils.participant_identity import mask_messages

T0 = 1_797_931_005_147_207_936  # epoch ns, above 2^53 like real data


def seg(start_s: float, end_s: float, participant: str, text: str) -> dict[str, Any]:  # type: ignore[explicit-any]
    return {
        "timestamp": T0 + int(start_s * 1_000_000_000),
        "end_timestamp": T0 + int(end_s * 1_000_000_000),
        "participant_id": participant,
        "text": text,
    }


class BuildTranscriptTurnsTest(unittest.TestCase):
    def test_merges_same_speaker_within_3s_and_keeps_exact_ns_as_strings(self) -> None:
        turns = build_transcript_turns([seg(0.0, 2.0, "a", "one"), seg(4.5, 6.0, "a", "two")])

        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["content"], "one two")
        self.assertEqual(turns[0]["start_ns"], str(T0))
        self.assertEqual(turns[0]["end_ns"], str(T0 + 6_000_000_000))

    def test_splits_on_gap_over_3s_or_other_speaker(self) -> None:
        turns = build_transcript_turns([
            seg(0.0, 2.0, "a", "one"),
            seg(5.5, 6.0, "a", "two"),  # 3.5 s after "one" ended
            seg(6.5, 7.0, "b", "three"),
        ])

        self.assertEqual([t["content"] for t in turns], ["one", "two", "three"])
        self.assertEqual([t["participant_id"] for t in turns], ["a", "a", "b"])
        self.assertEqual(turns[1]["start_ns"], str(T0 + 5_500_000_000))
        self.assertEqual(turns[2]["end_ns"], str(T0 + 7_000_000_000))

    def test_end_ns_never_moves_back(self) -> None:
        # Same participant on two overlapping tracks: the later-starting segment ends first.
        turns = build_transcript_turns([seg(0.0, 10.0, "a", "long"), seg(2.0, 4.0, "a", "short")])

        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["end_ns"], str(T0 + 10_000_000_000))

    def test_keeps_existing_fields(self) -> None:
        turn = build_transcript_turns([seg(0.0, 1.0, "a", "hi")])[0]

        self.assertEqual(set(turn), {"timestamp", "participant_id", "content", "start_ns", "end_ns"})


class MaskMessagesTest(unittest.TestCase):
    def test_drops_timing_fields_on_a_copy_and_masks_ids(self) -> None:
        messages = [{"timestamp": "10:00:00", "participant_id": "123", "content": "hi",
                     "start_ns": str(T0), "end_ns": str(T0 + 1)}]

        masked = mask_messages(messages, {"123": "alice"})

        self.assertEqual(masked, [{"timestamp": "10:00:00", "participant_id": "alice", "content": "hi"}])
        self.assertEqual(messages[0]["start_ns"], str(T0))  # original untouched
        self.assertEqual(messages[0]["participant_id"], "123")

    def test_works_on_messages_without_timing_fields(self) -> None:
        messages = [{"timestamp": "10:00:00", "participant_id": "123", "content": "hi"}]

        self.assertEqual(
            mask_messages(messages, {}),
            [{"timestamp": "10:00:00", "participant_id": "123", "content": "hi"}],
        )


if __name__ == "__main__":
    unittest.main()
