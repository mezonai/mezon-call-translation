"""count_participants: participant_count in the room list and room statistics APIs."""

import unittest

from orchestrator_service.utils.participant_identity import count_participants


def participants(*identities: object) -> list[dict[str, object]]:
    return [{"participant_identity": identity} for identity in identities]


class CountParticipantsTest(unittest.TestCase):
    def test_duplicate_identities_are_counted_once(self) -> None:
        self.assertEqual(count_participants(participants("1", "1", "2")), 2)

    def test_egress_identity_is_not_counted(self) -> None:
        self.assertEqual(count_participants(participants("1", "EG_abc")), 1)

    def test_null_or_non_list_counts_zero(self) -> None:
        for value in (None, {}, {"participant_identity": "1"}, "1", 1, []):
            with self.subTest(value=value):
                self.assertEqual(count_participants(value), 0)

    def test_invalid_entries_are_skipped(self) -> None:
        value = [
            "1",  # not an object
            None,  # not an object
            {"username": "a"},  # missing identity
            {"participant_identity": ""},  # empty identity
            {"participant_identity": None},  # null identity
            {"participant_identity": "2"},  # the only valid entry
        ]
        self.assertEqual(count_participants(value), 1)
