"""Silero v6.3 wrapper: windowing, context, state hand-over and a missing model file.

The ONNX model is never loaded: a fake session records what it is given.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from stt_service.service import silero_v63_vad
from stt_service.service.silero_v63_vad import (
    CONTEXT_SAMPLES,
    SileroV63Model,
    WINDOW_SAMPLES,
    install,
)


class FakeSession:
    """Returns a probability equal to the call number and a marked state."""

    def __init__(self):
        self.calls = []

    def run(self, _outputs, feeds):
        self.calls.append(
            {key: np.array(value, copy=True) for key, value in feeds.items()}
        )
        call_number = len(self.calls)
        return [np.array([[call_number / 10]], dtype=np.float32), np.full((2, 1, 128), call_number, dtype=np.float32)]


class SileroV63ModelTest(unittest.TestCase):
    def test_one_probability_per_512_sample_window(self):
        session = FakeSession()
        audio = np.arange(WINDOW_SAMPLES * 3, dtype=np.float32)
        probabilities = SileroV63Model("unused", session=session)(audio)
        np.testing.assert_allclose(probabilities, [0.1, 0.2, 0.3])
        self.assertEqual(len(session.calls), 3)

    def test_first_window_has_zero_context_and_sr_is_16k(self):
        session = FakeSession()
        audio = np.ones(WINDOW_SAMPLES, dtype=np.float32)
        SileroV63Model("unused", session=session)(audio)
        first = session.calls[0]
        self.assertEqual(first["input"].shape, (1, CONTEXT_SAMPLES + WINDOW_SAMPLES))
        self.assertTrue(np.all(first["input"][0, :CONTEXT_SAMPLES] == 0))
        self.assertTrue(np.all(first["input"][0, CONTEXT_SAMPLES:] == 1))
        self.assertEqual(int(first["sr"]), 16_000)
        self.assertEqual(first["sr"].dtype, np.int64)

    def test_next_window_starts_with_the_last_64_samples_of_the_previous_one(self):
        session = FakeSession()
        audio = np.arange(WINDOW_SAMPLES * 2, dtype=np.float32)
        SileroV63Model("unused", session=session)(audio)
        second = session.calls[1]["input"][0]
        np.testing.assert_array_equal(
            second[:CONTEXT_SAMPLES], audio[WINDOW_SAMPLES - CONTEXT_SAMPLES : WINDOW_SAMPLES]
        )
        np.testing.assert_array_equal(second[CONTEXT_SAMPLES:], audio[WINDOW_SAMPLES:])

    def test_state_returned_by_one_call_feeds_the_next(self):
        session = FakeSession()
        audio = np.zeros(WINDOW_SAMPLES * 3, dtype=np.float32)
        SileroV63Model("unused", session=session)(audio)
        self.assertTrue(np.all(session.calls[0]["state"] == 0))
        self.assertTrue(np.all(session.calls[1]["state"] == 1))
        self.assertTrue(np.all(session.calls[2]["state"] == 2))
        self.assertEqual(session.calls[0]["state"].shape, (2, 1, 128))

    def test_each_call_starts_from_a_fresh_state(self):
        session = FakeSession()
        model = SileroV63Model("unused", session=session)
        audio = np.zeros(WINDOW_SAMPLES, dtype=np.float32)
        model(audio)
        model(audio)
        self.assertTrue(np.all(session.calls[1]["state"] == 0))
        self.assertTrue(np.all(session.calls[1]["input"][0, :CONTEXT_SAMPLES] == 0))

    def test_rejects_audio_that_is_not_a_whole_number_of_windows(self):
        model = SileroV63Model("unused", session=FakeSession())
        with self.assertRaises(ValueError):
            model(np.zeros(WINDOW_SAMPLES + 1, dtype=np.float32))

    def test_rejects_audio_that_is_not_one_dimensional(self):
        model = SileroV63Model("unused", session=FakeSession())
        with self.assertRaises(ValueError):
            model(np.zeros((2, WINDOW_SAMPLES), dtype=np.float32))


class InstallTest(unittest.TestCase):
    def test_missing_model_file_fails_with_the_path_and_the_download_script(self):
        missing = Path(tempfile.gettempdir()) / "no-such-dir" / "silero_vad.onnx"
        with self.assertRaises(FileNotFoundError) as caught:
            install(missing)
        message = str(caught.exception)
        self.assertIn(str(missing), message)
        self.assertIn("download-silero-vad-model.sh", message)

    def test_install_replaces_the_faster_whisper_model_loader(self):
        fake_vad = MagicMock()
        fake_package = MagicMock()
        fake_package.vad = fake_vad
        modules = {"faster_whisper": fake_package, "faster_whisper.vad": fake_vad}
        with tempfile.NamedTemporaryFile(suffix=".onnx") as model_file:
            with patch.dict(sys.modules, modules), patch.object(
                silero_v63_vad, "SileroV63Model", side_effect=lambda path: "model:" + Path(path).name
            ):
                install(model_file.name)
                loaded = fake_vad.get_vad_model()
            self.assertEqual(loaded, "model:" + Path(model_file.name).name)


if __name__ == "__main__":
    unittest.main()
