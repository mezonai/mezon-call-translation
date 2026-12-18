"""Silero VAD v6.3 for faster-whisper.

faster-whisper 1.2.1 ships its own export of Silero VAD v6 whose inputs
(``input``, ``h``, ``c``) differ from the official v6.3 model (``input``,
``state``, ``sr``), so the official file cannot be dropped into its assets.
``SileroV63Model`` runs the official model one 512-sample window at a time, and
``install`` makes ``faster_whisper.vad.get_speech_timestamps`` use it.

The model file is not part of the repository; ``scripts/download-silero-vad-model.sh``
downloads it. Startup fails when it is missing so the service never falls back
to a different VAD on its own.

The ``install`` hook replaces ``faster_whisper.vad.get_vad_model``, which exists
in faster-whisper 1.2.1 (pinned in requirements.txt). Check it again before
upgrading faster-whisper.
"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

WINDOW_SAMPLES = 512
CONTEXT_SAMPLES = 64
SAMPLE_RATE = 16_000
STATE_SHAPE = (2, 1, 128)


class SileroV63Model:
    """Speech probability per 512-sample window (32 ms at 16 kHz)."""

    def __init__(self, path: str | Path, session=None) -> None:
        if session is None:
            import onnxruntime

            options = onnxruntime.SessionOptions()
            options.inter_op_num_threads = 1
            options.intra_op_num_threads = 1
            options.log_severity_level = 4
            session = onnxruntime.InferenceSession(
                str(path),
                providers=["CPUExecutionProvider"],
                sess_options=options,
            )
        self.session = session

    def __call__(
        self,
        audio: np.ndarray,
        num_samples: int = WINDOW_SAMPLES,
        context_size_samples: int = CONTEXT_SAMPLES,
    ) -> np.ndarray:
        if audio.ndim != 1:
            raise ValueError("Input should be a 1D array")
        if audio.shape[0] % num_samples != 0:
            raise ValueError("Input size should be a multiple of num_samples")

        windows = audio.astype(np.float32, copy=False).reshape(-1, num_samples)
        state = np.zeros(STATE_SHAPE, dtype=np.float32)
        context = np.zeros((1, context_size_samples), dtype=np.float32)
        sr = np.array(SAMPLE_RATE, dtype=np.int64)
        probabilities = np.empty(len(windows), dtype=np.float32)
        for index, window in enumerate(windows):
            model_input = np.concatenate([context, window[None, :]], axis=1)
            output, state = self.session.run(
                None, {"input": model_input, "state": state, "sr": sr}
            )
            probabilities[index] = output[0, 0]
            context = model_input[:, -context_size_samples:]
        return probabilities


def install(model_path: str | Path) -> SileroV63Model:
    """Make faster-whisper's VAD use the official Silero v6.3 model.

    Raises ``FileNotFoundError`` when the model file has not been downloaded.
    """
    path = Path(model_path)
    if not path.is_file():
        raise FileNotFoundError(
            f"Silero VAD model not found at {path}. "
            "Run scripts/download-silero-vad-model.sh (or scripts/setup.sh), "
            "or set STT_VAD_MODEL_PATH."
        )

    import faster_whisper.vad as faster_whisper_vad

    model = SileroV63Model(path)
    faster_whisper_vad.get_vad_model = lambda: model
    logger.info("VAD: Silero v6.3 loaded from %s", path)
    return model
