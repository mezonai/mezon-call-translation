# orchestrator_service

FastAPI service that is the central coordination layer of `mezon-call-translation`. It does not touch media itself — it registers rooms/calls, receives recording lifecycle events, dispatches STT work over Redis Streams, persists transcripts/tracks/summaries to Postgres, pushes live updates over SSE, and generates end-of-call summaries.

## Role in the system

Depends on:
- **PostgreSQL** — primary datastore (rooms, tracks, transcript chunks, summaries, outbox, users/auth). Schema managed by Alembic (`migrations_pg/`).
- **Redis** — Streams for async work dispatch (`services/redis/`) and a hash-based room-name registry (`services/room_registry.py`).
- **`stt_service`** (repo-root `stt_service/`) — consumes the `transcription:stream` Redis Stream this service produces to; it is not called directly over HTTP by Orchestrator.
- **An LLM provider** (Gemini via `google-genai`, or an OpenAI-compatible local endpoint) — for meeting summaries (`services/llm/`).
- **The Go `agents-bot`** (`AGENTS_BOT_BASE_URL`, see `Architect_MultiClient_Server/agents`) — voice-channel roster and Mezon `user_id` → username resolution during room registration (`services/agents_bot_user_client.py`).
- **Mezon OAuth2** — end-user login (`auth/`, `services/auth_service.py`).

Depended on by:
- **`audio-ingestion/record-service`** — POSTs recording lifecycle events (`recording.started`/`completed`/`failed`) to `POST /api/v2/recordings/events`. See that service's README for its side of this contract.
- **`audio-ingestion/audio-processing-service`** — consumes the `room_audio_mix:stream` jobs this service produces and POSTs `room_audio_mix.updated` to the same `POST /api/v2/recordings/events`.
- **A frontend/dashboard** — reads rooms/transcripts/summaries via the v2 REST API and subscribes to the remaining chat/metadata SSE endpoints.

## Architecture / data flow

```
record-service  ──POST /api/v2/recordings/events──▶ recording_events_api.py
                                                       │
                                                       ▼
                                           recording_event_service.py
                                              │                  │
                                    recording.completed    recording.failed
                                              │                  │
                                              ▼                  │
                              save original Ogg key in Track      │
                              XADD transcription:stream ──▶ stt_service
                                              │                  │
                                              └────────┬─────────┘
                                                       ▼
                         check_and_notify_room_recordings_ready
                         (room finalized + every Ogg ready/failed)
                                                       ▼
                         RoomAudioMixService.prepare_and_enqueue
                         XADD room_audio_mix:stream ──▶ audio-processing-service
                                                       ▼
                                          SSE room_record_done

audio-processing-service ──POST room_audio_mix.updated──▶ recording_events_api.py
                                                       ▼
                         rooms.full_audio_info (guarded by job_id)
                                                       ▼
                         SSE room_full_audio_done (completed / partial / failed)

stt_service ──(elsewhere: batches of transcript segments)──▶ save_transcription:stream
                                                    │
                                                    ▼
                              RedisSaveTranscriptionService (consumer, main.py startup)
                                - progressively saves segments to Postgres
                                - on is_final: Track.status=completed
                                - check_and_complete_room → SummaryService.generate_summary
```

Two identifiers matter throughout this flow: `room_id` (orchestrator's own stable UUID for one call, minted at registration) and `room_name` (the reused Mezon channel name). `services/recording_event_service.py`'s `_resolve_room_ref_id` accepts either from record-service (it sends whatever the agent had), preferring a direct `room_id` lookup and only falling back to the Redis name registry (`services/room_registry.py`) if the value isn't a UUID.

Recording completion and room finalization may arrive in either order. Both paths call the atomic `check_and_notify_room_recordings_ready` guard, which fires `room_record_done` once the room is finalized and every track has an original Ogg object (or failed). Transcript completion independently drives summary generation.

Right before `room_record_done`, the same guard creates the room's full-room audio mix job (`services/room_audio_mix_service.py`). Which tracks go into the mix is decided by `utils/playable_audio.py`, the same rule `get_audio_info` uses, so the mixed file always contains exactly the per-participant files a client can list. The result is stored in `rooms.full_audio_info` and served by `GET /api/v2/rooms/full_audio_info/{room_id}` (also included in summary responses).

A `SummaryOutboxWorker` (started in `main.py`'s lifespan) polls `OutboxTask` rows on an interval (`OUTBOX_CHECK_INTERVAL_SEC`) to retry summarization for rooms whose summary generation failed, rather than losing it silently.

## Requirements & setup

- Python 3.11 (`.venv` in this checkout is built against 3.11.15).
- PostgreSQL (primary datastore) and Redis (streams + room registry) reachable.
- Dependencies: `pip install -r requirements-orchestrator.txt` (FastAPI/uvicorn, SQLAlchemy + asyncpg + Alembic, redis-py, google-genai, openai, tenacity, PyJWT, motor/pymongo — the latter two are "kept for reference" from the pre-Postgres MongoDB era and not used on the active code path).
- Copy `.env.example` to `.env` and fill in real values before starting (`main.py` calls `load_dotenv()` before importing anything else — see the `E402` ruff exemption for `main.py` in `pyproject.toml`).

### Database migrations (Alembic)

`alembic.ini` (`script_location = migrations_pg`) points at `postgresql+psycopg2://postgres:postgres@localhost:5432/mezon_transcripts` by default — override via `-x` or edit the URL for your environment, or set the `sqlalchemy.url` in `alembic.ini` to match `POSTGRES_*` from your `.env`.

```bash
cd Architect_MultiClient_Server/orchestrator_service
alembic upgrade head
```

Current migrations end at `011_add_filtered_segments` (adds the `filtered_segments` table). Run it before starting code that uses the table: without it, re-transcribing a room fails. The chain is linear: `007_add_correction_progress` → `008_summary_dm_deliveries` → `009_remove_derivative_tracking` (removes the obsolete `tracks.derivative_status` column while retaining `rooms.record_notified_at` as the once-only recording-ready notification guard) → `010_add_room_full_audio_info` (adds `rooms.full_audio_info`) → `011_add_filtered_segments`.

### Filtered segments

Segments left out of a transcript are kept in `filtered_segments`, only to study the filters. Transcripts and summaries never read this table.

- `source`: which service dropped the segment, `orchestrator` (`services/hallucination_filter_service.py`) or `stt` (the `dropped_segments` field of a save task).
- `filter_reason`, `filter_score`: why it was dropped.
- `segment_metadata`: the metrics Whisper returned, including the probability of each word (`words`).

Processing a batch twice updates the same rows, and re-transcribing a room deletes its rows. Segments dropped in one room:

```sql
SELECT f.source, f.filter_reason, f.filter_score, f.start_time, f.end_time, f.text, f.segment_metadata
FROM filtered_segments f
JOIN tracks t ON t.id = f.track_ref_id
WHERE t.room_ref_id = '<room id>'
ORDER BY f.start_time;
```

## Configuration

All configuration is environment-driven, loaded once into a `Config` singleton at import time (`config/application_config.py`); `.env.example` documents most of it but not all — vars marked "not in `.env.example`" below still work via their code default and can be set directly in the environment. Only the vars this service actually reads are listed; several `.env.example` sections (`MONGODB_*`) are legacy/unused leftovers from before the Postgres/mezon-sfu migration and are not read by any code in this service.

| Variable | Required / default | Meaning |
|---|---|---|
| `POSTGRES_HOST` / `POSTGRES_PORT` / `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DATABASE` | no — `localhost`/`5432`/`postgres`/`postgres`/`mezon_transcripts` | Primary database connection (asyncpg at runtime, psycopg2 for Alembic). |
| `POSTGRES_POOL_SIZE` / `POSTGRES_MAX_OVERFLOW` | no — `10` / `20` | SQLAlchemy async engine pool sizing. |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_PASSWORD` / `REDIS_DB` | no — `localhost`/`6379`/``/`0` | Not in `.env.example`. Redis connection for streams + room registry. |
| `REDIS_MAX_CONNECTIONS` / `REDIS_SOCKET_TIMEOUT` / `REDIS_SOCKET_CONNECT_TIMEOUT` / `REDIS_BLOCK_TIMEOUT_MS` | no | Not in `.env.example`. Connection pool / `XREADGROUP` blocking behavior tuning. |
| `REDIS_MAX_RETRIES` / `REDIS_CLAIM_MIN_IDLE_TIME_MS` / `REDIS_HEARTBEAT_INTERVAL_SEC` / `REDIS_WORKER_TIMEOUT_SEC` | no | Not in `.env.example`. Stream consumer retry/claim/orphan-recovery tuning (`services/redis/redis_stream_service.py`). |
| `AGENT_HOST` / `AGENT_PORT` | no — `0.0.0.0` / `8002` | Not in `.env.example`. Server bind address (also the port `agents/README.md`'s `ORCHESTRATOR_BASE_URL` default of `:8002` assumes). |
| `AUTHENTICATE_ACCOUNT_URL` | no | External account-auth service used by the legacy (v1) transcript-push endpoint's `authenticate_account` check. |
| `MEZON_CLIENT_ID` / `MEZON_CLIENT_SECRET` / `MEZON_REDIRECT_URI` / `MEZON_AUTH_URL` / `MEZON_TOKEN_URL` / `MEZON_USERINFO_URL` | `client_id`/`client_secret` required (validated at startup) | Mezon OAuth2 login flow (`auth/`, `/api/v2/auth/mezon/*`). |
| `JWT_SECRET` | should be set | HS256 secret signing orchestrator's own session JWTs. |
| `JWT_EXPIRY_DAYS` / `REFRESH_TOKEN_EXPIRY_DAYS` | no — `1` / `5` | Session / refresh token lifetimes. |
| `INTERNAL_API_SECRET` | no — `""` | Bearer secret record-service/agents present to call service-to-service endpoints (`auth/transcript_auth.py::verify_api_key`), e.g. `POST /api/v2/recordings/events`. |
| `MINIO_ENABLED` / `MINIO_ENDPOINT` / `MINIO_ACCESS_KEY` / `MINIO_SECRET` / `MINIO_BUCKET` / `MINIO_REGION` | required if `MINIO_ENABLED=true` (validated at startup) | MinIO/S3 config for recordings storage; validated against record-service's own bucket configuration. |
| `LOG_LEVEL` | no — `INFO` | Logger level. |
| `GEMINI_API_KEY` / `GEMINI_URL` | no | Gemini LLM credentials (`GEMINI_URL` not in `.env.example`; defaults to the SDK's own default). |
| `LOCAL_LLM_API_KEY` / `LOCAL_LLM_URL` | no — url defaults to `http://localhost:8080/v1/chat/completions` | OpenAI-compatible local/self-hosted LLM endpoint. |
| `NOTIFICATION_ENABLED` / `NOTIFICATION_WEBHOOK_ENDPOINT` / `NOTIFICATION_CHANNEL_ID` / `NOTIFICATION_WEBHOOK_TOKEN` | no | Mezon webhook used for operational notifications (`utils/notification_log_handler.py`). |
| `OUTBOX_CHECK_INTERVAL_SEC` / `OUTBOX_DELAY_BETWEEN_ITEMS_SEC` / `OUTBOX_BATCH_LIMIT` | no — `30`/`30`/`5` | `SummaryOutboxWorker` polling cadence and batch size. |
| `OUTBOX_RETRY_SUMMARIZATION_TARGET_HOURS` | no — `19,20,21` | Comma-separated hours-of-day the worker prefers for retrying failed summaries. |
| `SUMMARY_LLM_PROVIDER` / `SUMMARY_LLM_MODEL` / `SUMMARY_LLM_TEMPERATURE` / `SUMMARY_LLM_TOP_P` / `SUMMARY_LLM_TIMEOUT` / `SUMMARY_LANGUAGE` / `SUMMARY_LLM_RETRY_COUNT` | no — see `.env.example` | Primary summary LLM. `SUMMARY_LLM_RETRY_COUNT` is a nominal count; see Known limitations below for what actually happens. |
| `SUMMARY_LLM_FALLBACK_ENABLE` / `SUMMARY_LLM_FALLBACK_PROVIDER` / `..._MODEL` / `..._TEMPERATURE` / `..._TOP_P` / `..._TIMEOUT` / `..._RETRY_COUNT` | no | Fallback LLM used if the primary exhausts its retries (`SummaryService._call_llm_with_fallback`). |
| `SUMMARY_THRESHOLD_MIN` | no — `20` | Minimum call duration (minutes) below which the full section-by-section summary flow is skipped in favor of the light summary. |
| `LIGHT_SUMMARY_TARGET_DURATION_MIN` / `..._EXTEND_MIN` / `..._MAX_DURATION_MIN` | no — `15`/`5`/`30` | Section windowing for `light_summary_service.py`. |
| `LIGHT_SUMMARY_LLM_PROVIDER` / `..._MODEL` / `..._TEMPERATURE` / `..._TOP_P` / `LIGHT_SUMMARY_TIMEOUT` / `..._RETRY_COUNT` | no | LLM used for per-section light summaries (defaults to Gemini). |
| `AGENTS_BOT_BASE_URL` | no — `http://localhost:8003` | Go agents-bot base URL for roster/user-id resolution during room registration. |

## Running the service

```bash
cd Architect_MultiClient_Server/orchestrator_service
uvicorn orchestrator_service.main:app --reload --host 0.0.0.0 --port 8002
```

Run from the `Architect_MultiClient_Server` directory (or with it on `PYTHONPATH`) so the `orchestrator_service.*` absolute imports resolve — this matches how `pyrightconfig.json`'s `extraPaths: [".."]` and `pyproject.toml`'s `mypy_path = ".."` are set up. There is no Dockerfile for this service in the repo today; it is run as a plain process (uvicorn), consistent with the "no Docker in dev/prod" policy documented for `record-service`/`agents`.

On startup (`main.py`'s `lifespan`) it initializes the Postgres engine, connects the shared Redis pool, initializes the room registry, and starts two background workers in-process: `RedisSaveTranscriptionService` (transcript save consumer) and `SummaryOutboxWorker`. Shutdown (SIGINT/SIGTERM) stops both workers, notifies all open SSE connections, then disposes the Redis and Postgres connections in order — see the numbered steps in `main.py`.

## API surface

Mounted in `main.py`: legacy routes directly under `/api` and the current API under `/api/v2` (`api/v2/router.py`). The v2 routes use the permission-based `AuthContext`/`require_any_permission` model. The live transcript and agent-request SSE APIs have been removed.

v2 route groups (`api/v2/endpoints/`):
- **`auth_api.py`** (`/api/v2/auth`) — Mezon OAuth2 code exchange, userinfo, refresh, logout, bot login.
- **`room_api.py`** (`/api/v2/rooms`) — list rooms, get room by id, room statistics, per-room audio info, full-room mixed audio info (`/full_audio_info/{room_id}`), and a manual re-run of the mix (`POST /id/{room_id}/retry-full-audio`, internal key `verify_api_key`, optional `skip_unreadable`).
- **`room_registry_api.py`** (`/api/v2/room-registry`) — register/unregister a room, participant roster snapshot/join events, registry status/list/clear-all.
- **`recording_events_api.py`** (`/api/v2/recordings/events`) — POST entrypoint for record-service lifecycle events and audio-processing-service's `room_audio_mix.updated`, dispatched on `event`; secured with `verify_api_key` (`INTERNAL_API_SECRET`), not user auth. Idempotent by design.
- **`dispatch_api.py`** — authenticated create/cancel dispatch compatibility endpoints (`/api/v2/create_dispatch`, `/api/v2/cancel_dispatch`, currently returning `{"status": "ok"`) and recorded participant lookup (`/api/v2/rooms/participant/{room_id}`); actual agent process lifecycle is handled through NATS and the Go worker-manager.
- **`queue_api.py`** (`/api/v2/queue`) — Redis Stream queue introspection: list queues, stats, pending/DLQ tasks, retry a DLQ task.
- **`summary_api.py`** (`/api/v2/summary`) — get summary by room name or room id, permission-gated.
- **`sse_chat_external_api.py`**, **`sse_metadata_api.py`** — remaining SSE endpoints.

SSE channels (`api/sse/channels/`, delivered through `SSEManager`, `api/sse/sse_manager.py`):
- **chat_external** — external chat bridging.
- **metadata** (`metadata_channel.py`) — room lifecycle notices, including the `room_record_done` and `room_full_audio_done` events described above.

Health endpoints (`api/health_api.py`, no auth, polled by [`monitoring/`](../../monitoring/README.md), left out of the access log): `GET /health` answers as long as the process and its event loop work; `GET /health/redis` and `GET /health/postgres` answer 503 when that dependency fails or takes more than 3 seconds.

`controller/` exists as a package (`__init__.py` only, 1 line) with no implementation yet — not currently used by any route.

## Testing

Tests live in `tests/` and use the standard library `unittest`, so they need no extra packages beyond `requirements-orchestrator.txt`, and no `.env` file.

Run from `Architect_MultiClient_Server/` with the service's virtualenv activated:

```bash
python -m unittest discover -s orchestrator_service/tests -t . -v
```

The PostgreSQL integration tests are skipped unless `SUMMARY_DM_TEST_DATABASE_URL` is set. To run them against a throwaway database:

```bash
docker run -d --rm --name orchestrator-test-pg -e POSTGRES_PASSWORD=postgres -p 55432:5432 postgres:16
SUMMARY_DM_TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:55432/postgres   python -m unittest discover -s orchestrator_service/tests -t . -v
docker stop orchestrator-test-pg
```

In PowerShell, set the variable first: `$env:SUMMARY_DM_TEST_DATABASE_URL = "postgresql+asyncpg://postgres:postgres@localhost:55432/postgres"`.

Never point this variable at a shared or production database.

- Name new files `test_*.py`.
- Unit tests mock the database and external services; see `tests/test_track_counts.py`.
- Dummy values for required settings are set in `tests/__init__.py`.

GitHub Actions runs these tests, including the PostgreSQL ones, on pull requests into `develop`, `main` and `release*` that touch this service (`.github/workflows/orchestrator-tests.yml`). A failure is shown on the pull request but does not block the merge.

## Linting & type checking

Ruff and mypy configuration for this service live in this directory's own `pyproject.toml`; a new `pyrightconfig.json` (untracked as of this writing) configures Pyright/Pylance for editor use, pointed at `.venv` with `extraPaths: [".."]` so `orchestrator_service.*` absolute imports resolve the same way they do for mypy/ruff. See [`../README.md`](../README.md) for the full ruff/mypy walkthrough shared across all services (`agents`, `orchestrator_service`, `stt_service`, `tts_service`); the orchestrator-specific pieces are:

```bash
cd Architect_MultiClient_Server/orchestrator_service
ruff check .
mypy .                      # or, from Architect_MultiClient_Server/: mypy -p orchestrator_service
```

Dependencies for linting/type-checking come from this service's own `requirements-orchestrator.txt` (installed into the local `.venv`), not a repo-wide requirements file.

## Known limitations / workarounds


- **Legacy `/api` summary endpoint has no auth.** Flagged with a `# TODO` in `main.py`: `summary_client_router` (the v1, non-`/v2` version) is mounted with no authentication at all, unlike `/api/v2/summary` which requires `rooms:view_all`/`rooms:view_own`. Not yet removed because it hasn't been confirmed that nothing downstream still calls it.
- **`.env.example` is missing several variables the code actually reads** (including Redis and server bind settings) — they still work via code-level defaults, but a fresh setup may not match a real deployment.
- **`controller/` is an empty package** (`__init__.py` only) — present but not implemented.
- **Widespread `# type: ignore[explicit-any]` / `dict[str, Any]` TODOs.** `pyproject.toml` sets `disallow_any_explicit = true` for mypy, and a large number of call sites (`services/room_service.py`, `services/summary_service.py`, `services/postgresql/models.py`, `services/redis/redis_stream_service.py`, most Pydantic models with dynamic JSON fields) carry `# TODO: Use Any type because ...` comments explaining why the strict rule is locally suppressed rather than the type actually tightened. This is the gradual-typing rollout in progress (see project memory `project_static_analysis_rollout_plan.md`), not resolved yet.
- **`motor`/`pymongo` are still in `requirements-orchestrator.txt`** ("kept for reference") from the pre-Postgres MongoDB era; not exercised by any code path found in this service today.

