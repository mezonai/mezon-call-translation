# stt_service

Batch (non-realtime) speech-to-text worker for Mezon Call Translation. It transcribes a whole recorded track after the call: there is no WebSocket and no live client. The realtime Nemotron streaming path that used to live in `Architect_MultiClient_Server/stt_service` was removed in Phase 8-2.

## How it fits in

```
orchestrator_service ──XADD transcription:stream──▶ stt_service ──XADD save_transcription:stream──▶ orchestrator_service
  (recording.completed)   group transcription-workers     │                               (RedisSaveTranscriptionService
                                                          ▼                                persists segments to Postgres)
                                                  MinIO: raw PCM16 track
```

1. `orchestrator_service/services/transcription_service.py` enqueues a `TranscriptionTask` on `transcription:stream` when record-service reports `recording.completed`.
2. `RedisTranscriptionQueueService` (`service/redis/redis_transcription_queue_service.py`) consumes it with consumer group `transcription-workers`. It retries failed tasks up to `REDIS_MAX_RETRIES` times and reclaims tasks orphaned by a crashed worker.
3. `WhisperTranscriptionProcessor` (`service/whisper_transcription_processor.py`) downloads the headerless PCM16 recording from MinIO and transcribes it. It sends `SaveTranscriptionTask` batches of `TRANSCRIPT_CHUNK_SIZE` segments to `save_transcription:stream` as they are produced, followed by a final "completed" message.

## Transcription pipeline

The pipeline lives in `service/whisper_vad_transcriber.py` (decoding) and `service/vad_chunk_alignment.py` (packing and mapping):

1. **VAD**: Silero VAD v6.3 (`service/silero_v63_vad.py`, threshold 0.5) splits the recording into speech spans. Each span's start and end become the timestamps of its segment.
2. **Packing**: consecutive spans are packed into chunks of at most 30 s with 0.5 s of silence between them. Each span records its position both in the chunk and in the recording.
3. **Whisper decode**: one decode per chunk (`faster-whisper`, CPU) with `word_timestamps=True` and `vad_filter=False`. Known Whisper spam phrases (`HALLUCINATION_BLACKLIST`) are removed from the output.
4. **Mapping**: each word goes to the span holding its midpoint (the nearest span if it falls in the silence). Word timestamps never become output timestamps.
5. **Re-decode**: a span that received no word is decoded again on its own. If a chunk's decode loops (`compression_ratio` above 2.4), all its spans are decoded again; words from a span that still loops are dropped. A one-span chunk is never re-decoded, so if it loops its text is dropped. Every span whose whole text is dropped this way is logged as a warning and counted in `dropped_repetition`.

Each output segment carries `engine: whisper_word_pack_v1`, Whisper's quality metrics, `rerun`, and `words`: one `{"word", "probability"}` per word of the segment's text, in order, with Whisper's word probability rounded to 2 decimals. Word timestamps are not kept, since they are times in the packed chunk. One "Transcription stats" log line per recording reports the number of Whisper calls, re-decoded spans and spans dropped because their decode looped.

Words left out of the transcript are not lost: each batch carries them in `dropped_segments`, one entry per span and reason, with the span's times, the text and the same metadata as a transcript segment. `filter_reason` is `blacklist` (step 3) or `loop` (step 5). The orchestrator stores them in its `filtered_segments` table, apart from the transcript. The first decode of a looping chunk is not sent, because step 5 replaces it.

Unit tests for packing and mapping (numpy only): `python -m unittest discover -s tests -v`.

### Known limitations

- **Quiet speech is lost.** Speech the VAD does not detect is never transcribed, and a very quiet speaker lost more than half of their words with the VAD bundled in faster-whisper, and Silero v6.3 recovers most of it. Lowering the VAD threshold or amplifying the audio the VAD hears did not help without adding spam lines, so the recording level has to be fixed at the source.
- **English inside Vietnamese.** Chunks are decoded with the language forced to Vietnamese, so English passages can come out short or missing. A span that still returns a few words is not decoded again.
- **More invented lines.** Silero v6.3 hears more quiet speech than the VAD bundled with faster-whisper, and that includes noise. On the dev recordings it added 8 spans: 2 were real (1-2 words) and 6 were sentences Whisper invented, 4 of them stock phrases. The word error rate on the reviewed set dropped from 37.3% to 31.4%.
- **Spam phrases.** Whisper can invent phrases such as "thanks for watching" on noise. `HALLUCINATION_BLACKLIST` and the orchestrator's filter remove most of them, not all.
- **Short loops inside long sentences** stay below the `compression_ratio` limit, so the re-decode in step 5 does not catch them.
- **Not deterministic.** When Whisper falls back to a higher temperature, two runs on the same audio can differ.
- **Slower than the previous marker pipeline** (about 35% on the recordings measured), because re-decoding a span costs a full Whisper call.

## Setup

- Python 3.11+.
- Install: `python -m venv venv && ./venv/bin/pip install -r requirements.txt`, or use `scripts/setup.sh`, which also creates `.env` and downloads models.
- Model: Whisper (`WHISPER_MODEL_SIZE`) is downloaded and cached by faster-whisper on first startup. A local CTranslate2 directory also works.
- VAD model: `bash scripts/download-silero-vad-model.sh` (also run by `scripts/setup.sh`) downloads Silero VAD v6.3 to `models/silero-vad/silero_vad.onnx` and checks its SHA-256. The service does not start without it. Set `STT_VAD_MODEL_PATH` to use another location.
- Runtime dependencies: Redis and MinIO.

## Running

Run from this directory (`stt_service/`). The package import path is `stt_service.*`, and relative paths in `.env`, such as `models/...` and `logs/`, resolve against the current working directory.

```bash
cd stt_service
./venv/bin/python -m uvicorn stt_service.main:app --host localhost --port 8000
```

In production it runs as the `mezon-stt-service` systemd unit, created by `scripts/create-systemd-services.sh`. Startup waits until Redis is connected and Whisper is loaded before it consumes any task.

HTTP endpoints (local only, for health checks and monitoring):

- `GET /health`: health checks (uptime, memory).
- `GET /health/simple`: just healthy/unhealthy.
- `GET /metrics`: Prometheus metrics, returns 404 unless `METRICS_ENABLED=true`.

## Configuration

`stt_service/config/app_config.py` reads the configuration from `.env` in this directory. See `.env.example` for a starting point.

| Var | Default | Meaning |
|---|---|---|
| `SERVER_HOST` / `SERVER_PORT` | `localhost` / `8000` | Stored in config. The actual bind address comes from the uvicorn command line. |
| `WHISPER_MODEL_SIZE` | `large-v3-turbo` | faster-whisper model name or local CTranslate2 directory. |
| `WHISPER_LANGUAGE` | `vi` | Language code; `auto` enables language detection. |
| `WHISPER_COMPUTE_TYPE` | `int8` | CTranslate2 compute type. |
| `WHISPER_CPU_THREADS` | `8` | CPU threads for Whisper. |
| `WHISPER_TEMPERATURE` | `0.0` | Single value or comma-separated fallback list, e.g. `0.0, 0.4`. |
| `STT_VAD_MODEL_PATH` | `<repo-root>/models/silero-vad/silero_vad.onnx` | Silero VAD v6.3 model file. |
| `TRANSCRIPT_CHUNK_SIZE` | `50` | Segments per `SaveTranscriptionTask` batch. Has no effect on transcription quality. |
| `SAMPLE_RATE` / `CHANNELS` | `16000` / `1` | Expected capture format (16 kHz mono PCM16). |
| `MINIO_ENDPOINT` / `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` / `MINIO_BUCKET` / `MINIO_SECURE` | `localhost:9000` / `minioadmin` / `minioadmin123` / `livekit-recordings` / `false` | Where the recordings are stored. |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_PASSWORD` / `REDIS_DB` | `localhost` / `6379` / empty / `0` | Redis connection. |
| `REDIS_CLAIM_MIN_IDLE_TIME_MS` | `60000` | Idle time before a pending task is reclaimed as orphaned. |
| `REDIS_BLOCK_TIMEOUT_MS` | `5000` | `XREADGROUP` block time. |
| `REDIS_MAX_RETRIES` | `3` | Attempts before a task is given up. |
| `REDIS_MAX_CONNECTIONS` | `10` | Connection pool size. |
| `REDIS_SOCKET_TIMEOUT` / `REDIS_SOCKET_CONNECT_TIMEOUT` | `30.0` / `10.0` | Socket timeouts in seconds. Keep the socket timeout above the block timeout. |
| `REDIS_HEARTBEAT_INTERVAL_SEC` / `REDIS_WORKER_TIMEOUT_SEC` | `10.0` / `30.0` | Worker heartbeat interval and dead-worker detection window. |
| `LOG_LEVEL` | `INFO` | Log level. Logs go to stdout, `logs/app.log` and `logs/metrics.log`. |
| `METRICS_ENABLED` / `METRICS_SYSTEM` / `METRICS_STT` / `METRICS_UPDATE_INTERVAL` | `false` / `true` / `true` / `5.0` | Prometheus metrics switches and CPU/memory sampling interval. |

Algorithm parameters (VAD thresholds, silence gap) are versioned in code in `service/whisper_vad_transcriber.py` and `service/vad_chunk_alignment.py` on purpose and cannot be set from the environment.

## Migrating from `Architect_MultiClient_Server/stt_service`

- Code moved to `<repo-root>/stt_service/`. The old directory may still hold untracked files (`.env`, `venv/`, `logs/`) after pulling. Recreate the venv here, because venv paths are absolute.
- Create a new `stt_service/.env` from `.env.example`.
- The Nemotron, realtime, WebSocket, circuit-breaker and MongoDB settings are gone; leftover values in an old `.env` are simply ignored.
- Re-run `scripts/create-systemd-services.sh`, because the unit's `WorkingDirectory` and `ExecStart` changed.
