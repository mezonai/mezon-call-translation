# agents-bot

A standalone Go service that logs into the Mezon platform as a bot account and is the only component that sees Mezon's own identity/chat events. It exists because `mezon-sfu` is a pure meeting/media SFU with no data channel and no participant-identity API of its own (SFU peers are just numeric user ids) — `agents-bot` fills that gap by joining Mezon's real chat/voice events and exposing what it learns over a small internal HTTP API.

Concretely, it:
- Logs into Mezon via `mezon-sdk-go` and listens for `VoiceJoinedEvent`/`VoiceLeavedEvent` and channel chat messages, building an in-memory `user_id -> {username, display_name, clan_nick, avatar}` cache (`internal/userresolver`) — the only source of Mezon display names, since `mezon-sfu`/the Go `agent` only ever carry the numeric user id.
- Forwards inbound Mezon chat messages to `orchestrator_service` (`POST /api/v2/agent_push_chat_external`) for any channel a room has been registered against, so the meeting UI can show real chat alongside transcripts.
- Subscribes to the orchestrator metadata SSE stream. When it receives `room_summary_done`, it fetches the completed summary and persisted room roster, opens a Mezon DM with each eligible participant, and sends the summary through Mezon's protobuf `SendSystemMessage` HTTP route.
- Serves an HTTP API so other services can resolve user profiles, look up a room's participant roster, and register/unregister which Mezon channel maps to which active call.

Who talks to it:
- `agents/cmd/agent` (`internal/agentsbotclient`) calls `POST /api/rooms/register` / `/unregister` when it joins/leaves a `mezon-sfu` room, and `GET /api/bot/profile`.
- `orchestrator_service` (`services/agents_bot_user_client.py`, `AGENTS_BOT_BASE_URL`) calls `GET /api/users/{id}` / `POST /api/users` to resolve display names for participant rosters and transcripts.
- `agents-bot` calls the orchestrator bot-login, metadata SSE, summary, and room-participant endpoints for post-meeting DM delivery.

The post-meeting notification is deliberately narrow: it sends only completed summaries triggered by `room_summary_done`; it does not restore the old general-purpose outbound chat endpoint.

## Requirements

- Go 1.26.4 (from `go.mod`; not yet verified against an older toolchain).
- A Mezon bot account (app id + token) with permission to see voice and channel events on the target Mezon clans/channels.
- `orchestrator_service` reachable over HTTP if inbound-chat forwarding is needed — otherwise `agents-bot` still starts and serves user/room APIs, chat forwarding just fails per-message (logged, non-fatal, see `forwardChatIfActive`).

## Configuration

All via environment variables (`internal/config/config.go`), loaded from a `.env` file if present (see `.env.example`):

| Var | Required | Default | Meaning |
|---|---|---|---|
| `MEZON_BOT_ID` | yes | — | Mezon bot application id used to log in. |
| `MEZON_BOT_TOKEN` | yes | — | Mezon bot token used to log in. |
| `MEZON_HOST` | no | SDK default (`gw.mezon.ai`, per `.env.example`) | Mezon server host to connect to. |
| `MEZON_PORT` | no | SDK default (`443`) | Mezon server port. |
| `MEZON_USE_SSL` | no | `true` | Any value other than `"false"` is treated as SSL-on. |
| `MEZON_TLS_INSECURE` | no | `false` | Skip TLS certificate verification — only for dev self-signed certs. |
| `GATEWAY_PORT` | no | `8003` | Port the internal HTTP API listens on. |
| `ORCHESTRATOR_BASE_URL` | no | `http://localhost:8002` | Base URL used to POST forwarded chat to `orchestrator_service`. |
| `INTERNAL_API_SECRET` | when summary DMs enabled | `""` (unset) | Shared Bearer secret for orchestrator chat push and summary DM claim and result calls. Set the same value in both services. |
| `MEZON_SYSTEM_API_URL` | no | `http://127.0.0.1:7350` | Base URL of the Mezon API HTTP listener that exposes `SendSystemMessage`. |
| `SUMMARY_DM_ENABLED` | no | `false` | Enable the summary SSE notifier and DM delivery. Restart after changing; events emitted while disabled are not replayed. |
| `SUMMARY_DM_RATE_PER_SEC` | no | `100` | Positive integer limiting SendSystemMessage requests per second across all rooms in this agents-bot process. Burst allowance is one. Restart after changing. |
| `MEETING_DETAIL_BASE_URL` | when summary DMs enabled | None | Recipient-accessible frontend URL prefix; the room UUID is appended. Required and validated at startup when `SUMMARY_DM_ENABLED=true`. Put the real environment-specific URL in the server's uncommitted `.env`; replace the example placeholder. |
| `MEETING_TIMEZONE` | no | `Asia/Ho_Chi_Minh` | IANA timezone for meeting timestamps in the summary DM. |
| `LOG_LEVEL` | no | `info` | Any `log/slog`-parseable level string. |

## Running standalone

Summary delivery caches each participant's DM clan and nonzero channel IDs in memory, avoiding repeated `CreateDMChannel` calls. A send error removes that participant's cached channel, and restart clears the cache. The shared send limiter covers `SendSystemMessage` HTTP calls within one process. Channel creation and other SDK calls have separate behavior and are outside this limiter.

```bash
go build ./cmd/agents-bot
MEZON_BOT_ID=... MEZON_BOT_TOKEN=... ./agents-bot
```

Exits non-zero and logs the reason if config validation fails, the Mezon SDK client can't be constructed, Mezon login fails, or the HTTP server fails to start. On SIGINT/SIGTERM it shuts the HTTP server down (5s grace) and returns.

### HTTP API

| Method & path | Purpose |
|---|---|
| `GET /healthz` | Liveness + current user-cache size. |
| `GET /api/bot/profile` | This bot account's own username/avatar (used by `agent` to attribute chat/UI as the bot). |
| `GET /api/users/{id}` | Resolve one cached user profile; optional `?room_name=` for clan-scoped nickname. |
| `POST /api/users` | Batch-resolve `{user_ids, room_name?}` -> profiles + not-found list. |
| `POST /api/rooms/register` | Register `{room_name, room_id}` as an active call so its channel's chat gets forwarded. `room_name` is the Mezon voice-channel id (as string); `room_id` is orchestrator's UUID for the call. |
| `POST /api/rooms/unregister` | Unregister a room; ignored (not an error) if `room_id` doesn't match the currently-registered session, to protect against a stale unregister racing a newer session reusing the same `room_name`. |
| `GET /api/rooms/{room_name}/participants` | Current voice-channel roster (identities + resolved display labels) from the passive cache — not a live Mezon API call. |

## Layout

```
cmd/agents-bot/main.go        entrypoint: env/config -> gateway.New -> gateway.Run, signal-driven shutdown
internal/config/              env var parsing/validation
internal/gateway/             core service: Mezon SDK client + event handlers, HTTP server/handlers, active-room registry
internal/userresolver/        thread-safe in-memory user_id -> profile cache, populated passively from Mezon events
internal/orchestratorclient/  HTTP/SSE client for chat forwarding, bot auth, summaries, and room rosters
internal/logging/             process-wide slog logger
```

## Design notes / caveats

Summary DM delivery is coordinated by orchestrator's PostgreSQL `summary_dm_deliveries` table, keyed by room UUID and recipient ID. Apply orchestrator's `008_summary_dm_deliveries` migration before deploying this bot version. From `Architect_MultiClient_Server/orchestrator_service`, run `alembic -c alembic.ini upgrade head` using the deployment's database configuration.

The bot calls authenticated `POST /api/v2/rooms/{room_id}/summary-dm/claim` with the eligible recipient IDs and sends only to the returned IDs. Each outcome is reported to `/summary-dm/result`. Both endpoints use `INTERNAL_API_SECRET` as a Bearer credential. A claim failure stops delivery for that event. Failed deliveries and pending claims older than 10 minutes are eligible when another claim arrives. If a successful send is never recorded, an expired claim can lead to a duplicate DM.

The PostgreSQL integration tests use an isolated schema in a test database configured through `SUMMARY_DM_TEST_DATABASE_URL` (an asyncpg SQLAlchemy URL). From `Architect_MultiClient_Server`, run `python -m unittest orchestrator_service.tests.test_summary_dm_deliveries orchestrator_service.tests.test_summary_dm_api -v` with the orchestrator dependencies installed.

- **One long-lived process, not a per-room subprocess.** Unlike `agents/cmd/agent` (one process per call, spawned by `agents/cmd/worker-manager`), `agents-bot` logs into Mezon once and stays up for as long as the deployment runs; it multiplexes every concurrently active room through its own event handlers and a `room_name -> RoomInfo` map guarded by a mutex (see `internal/config`'s package doc and `Gateway.activeRooms`).
- **Passive-only user cache, and it can only know what it has seen.** `internal/userresolver`'s package doc explains why: the SDK's `Users.Fetch` only opens DM channels and never returns username/display_name, so the cache is populated solely by observing `VoiceJoinedEvent` and channel messages. A user who joins voice but never speaks still resolves (coarser voice-only name); a user `agents-bot` has never seen in either event returns not-found. Voice data never overwrites a richer chat-derived entry (see `CacheFromVoiceJoined`'s fill-if-empty policy).
- **Chat forwarding is scoped to registered rooms only.** `forwardChatIfActive` forwards a channel message only if that channel id is a currently-registered `room_name`; unregistered/unrelated channel traffic (e.g. other clan chats the bot account can see) is never pushed to orchestrator.
- **Two identifiers per room, not one.** `room_name` is the Mezon voice-channel id as a string (stable per channel, reused across calls over time); `room_id` is orchestrator's own per-call UUID, used to reject a stale unregister from an older session after a channel gets reused.
- **Two different bearer tokens are involved.** The orchestrator bot-login response supplies the JWT used for SSE/summary/participant reads. With `mezon-sdk-go v0.4.1`, `mezonSessionToken()` calls `client.EnsureValidSession()` immediately before the raw `SendSystemMessage` HTTP send. The SDK owns session renewal; no cached `Clans.Get("0").SessionToken` copy or configured bot secret is used as the bearer token. Renewal failure prevents sending. Profile lookup uses the same helper and the SDK-owned `client.Api()` so it follows SDK node changes. The separate `MEZON_SYSTEM_API_URL` still configures the HTTP system-message endpoint. No automatic failed-send retry is added.
- **The summary roster comes from orchestrator persistence.** `room_summary_done` contains the `room_id`; the notifier reads `/api/v2/rooms/participant/{room_id}` and ignores guest/non-numeric identities and the agent's own id before creating DMs.
- **One styled embed DM per recipient.** The card contains a title, local meeting time description, participant speaking minutes/percentages, the Context paragraph directly under “Nội dung cuộc hội thoại” (without a Context label), and the detail link. The author heading, Key Discussions and action items are omitted. Mezon's client controls card styling. Participant count matches the displayed roster and excludes the bot. Duration uses `finalized_at - created_at`; speaking percentages use that duration and need not sum to 100%. The entire JSON is budgeted to 4000 UTF-16 units to match the supplied team's example: the paragraph is shortened at a Unicode-safe word boundary when necessary, preserving the link. Oversized card metadata is rejected rather than sending invalid content.
- **Summary notification currently follows the live SSE stream.** If `agents-bot` is offline at the exact time an event is emitted, this implementation does not replay the persisted metadata-event history after restart.
- **Orchestrator read retries.** Login uses `/api/v2/auth/mezon/bot/login`. Summary/roster reads stay inside one simple three-attempt loop, with 1s/2s backoff. A `401` schedules token refresh before the next read; missing/rejected refresh credentials fall back to login. Both rotated tokens are saved. Successful reads are kept in local variables so only missing data is fetched again. Temporary network/server errors can retry; `403` stops immediately. The callback retains the current event in memory during recovery, with no restart persistence. DM delivery is outside the retry loop and is never repeated by authentication recovery. Mezon session validity is handled separately by the SDK helper described above; failed DM sends are not retried. An SSE subscription `403` stops the notifier until permissions are fixed and the service is restarted.
- **Why this is a separate binary from `agents`/`worker-manager`:** it isn't discoverable from `agents-bot`'s own code — `mezon-sfu` has no data channel, so chat/identity had to be solved by a bot joining Mezon's real chat API directly, architecturally unrelated to the per-room SFU media pipeline `agent`/`worker-manager` implement. It shares the bot's `AGENT_USER_ID` identity with the SFU agents by convention, not by any code-level coupling.

## Open questions

- Go 1.26.4 in `go.mod` has not been cross-checked against what's actually available in CI/deploy images (unlike `agents/README.md`, which specifies a `1.24+` floor deliberately) — worth confirming before relying on this file for a minimum-version claim.
- No Dockerfile/deploy manifest was found for `agents-bot` in this repo at the time of writing; how it's actually deployed (systemd unit, container, etc.) is not documented anywhere and wasn't guessed at here.

