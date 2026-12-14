# agents-bot

A standalone Go service that logs into the Mezon platform as a bot account and is the only component that sees Mezon's own identity/chat events. It exists because `mezon-sfu` is a pure meeting/media SFU with no data channel and no participant-identity API of its own (SFU peers are just numeric user ids) — `agents-bot` fills that gap by joining Mezon's real chat/voice events and exposing what it learns over a small internal HTTP API.

Concretely, it:
- Logs into Mezon via `mezon-sdk-go` and listens for `VoiceJoinedEvent`/`VoiceLeavedEvent` and channel chat messages, building an in-memory `user_id -> {username, display_name, clan_nick, avatar}` cache (`internal/userresolver`) — the only source of Mezon display names, since `mezon-sfu`/the Go `agent` only ever carry the numeric user id.
- Forwards inbound Mezon chat messages to `orchestrator_service` (`POST /api/v2/agent_push_chat_external`) for any channel a room has been registered against, so the meeting UI can show real chat alongside transcripts.
- Consumes `DMSummaryTask` entries from the shared Redis Stream (`summary_dm:stream`) using a consumer group (`agents-bot-summary-dm`). Each task already carries the completed summary and room participant roster. `agents-bot` claims eligible recipients via orchestrator (`POST /api/v2/rooms/{room_id}/summary-dm/claim`), sends each participant a Mezon DM through Mezon's protobuf `SendSystemMessage` HTTP route, and reports each outcome to `/summary-dm/result`.
- Serves an HTTP API so other services can resolve user profiles, look up a room's participant roster, and register/unregister which Mezon channel maps to which active call.

Who talks to it:
- `agents/cmd/agent` (`internal/agentsbotclient`) calls `POST /api/rooms/register` / `/unregister` when it joins/leaves a `mezon-sfu` room, and `GET /api/bot/profile`.
- `orchestrator_service` (`services/agents_bot_user_client.py`, `AGENTS_BOT_BASE_URL`) calls `GET /api/users/{id}` / `POST /api/users` to resolve display names for participant rosters and transcripts.
- `agents-bot` consumes `DMSummaryTask` messages from the shared Redis instance and calls orchestrator's `/api/v2/rooms/{room_id}/summary-dm/claim` and `/result` endpoints (authenticated with `INTERNAL_API_SECRET`) for post-meeting DM deduplication and audit tracking.

The post-meeting notification is deliberately narrow: it sends only completed summaries delivered as `DMSummaryTask` entries on the summary DM Redis Stream; it does not restore the old general-purpose outbound chat endpoint.

## Requirements

- Go 1.26.4 (from `go.mod`; not yet verified against an older toolchain).
- A Mezon bot account (app id + token) with permission to see voice and channel events on the target Mezon clans/channels.
- `orchestrator_service` reachable over HTTP if inbound-chat forwarding or summary DM claim/result tracking is needed — otherwise `agents-bot` still starts and serves user/room APIs, chat forwarding just fails per-message (logged, non-fatal, see `forwardChatIfActive`).
- Network access to the shared **Redis** instance used by `orchestrator_service` when `SUMMARY_DM_ENABLED=true`.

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
| `MEZON_SYSTEM_API_URL` | no | empty | Base URL of the Mezon API HTTP listener that exposes `SendSystemMessage`. Empty sends to the node the SDK REST client currently uses (`client.Api().CurrentBasePath()`), so DMs follow a healthy-endpoint failover. Set it only when the API is served elsewhere, e.g. `http://127.0.0.1:7350`. |
| `SUMMARY_DM_ENABLED` | no | `false` | Enable the summary DM Redis Stream consumer and DM delivery. Restart after changing. Requires orchestrator `SUMMARY_DM_ENQUEUE_ENABLED=true` to receive tasks. |
| `SUMMARY_DM_RATE_PER_SEC` | no | `80` | Positive integer limiting summary DM requests to Mezon per second, across all rooms in this agents-bot process. Sending takes one permit; creating a DM channel takes two. Burst allowance is one. Restart after changing. |
| `SUMMARY_DM_MAX_PER_ROOM` | no | `10` | Positive integer limiting how many recipients of one room are sent to in parallel. Restart after changing. |
| `SUMMARY_DM_MAX_ROOMS` | no | `10` | Positive integer limiting how many rooms (summary DM tasks) are processed in parallel. Unstarted tasks stay in Redis. Restart after changing. |
| `MEETING_DETAIL_BASE_URL` | when summary DMs enabled | None | Recipient-accessible frontend URL prefix; the room UUID is appended. Required and validated at startup when `SUMMARY_DM_ENABLED=true`. Put the real environment-specific URL in the server's uncommitted `.env`; replace the example placeholder. |
| `MEETING_TIMEZONE` | no | `Asia/Ho_Chi_Minh` | IANA timezone for meeting timestamps in the summary DM. |
| `REDIS_HOST` | when summary DMs enabled | `localhost` | Hostname of the shared Redis instance used by `orchestrator_service`. |
| `REDIS_PORT` | no | `6379` | Redis TCP port. |
| `REDIS_PASSWORD` | no | `""` | Redis password (if authentication is enabled). |
| `REDIS_DB` | no | `0` | Redis database index (must match orchestrator). |
| `SUMMARY_DM_STREAM_KEY` | no | `summary_dm:stream` | Redis Stream key for `DMSummaryTask` entries (must match orchestrator's `SUMMARY_DM_STREAM_KEY`). DLQ entries are written to `<SUMMARY_DM_STREAM_KEY>:dlq`. |
| `SUMMARY_DM_CONSUMER_GROUP` | no | `agents-bot-summary-dm` | Shared Redis Stream consumer group name across all `agents-bot` instances so each task is delivered to only one instance. |
| `SUMMARY_DM_CONSUMER_NAME` | no | `agents-bot-<hostname>-<pid>` | Consumer name within the group; auto-generated if unset. |
| `SUMMARY_DM_BLOCK_TIMEOUT_MS` | no | `5000` | `XREADGROUP BLOCK` timeout in milliseconds (>= 100). |
| `SUMMARY_DM_CLAIM_IDLE_MS` | no | `60000` | Minimum idle time in milliseconds (>= 1000) before an un-acked pending task in PEL is reclaimed via `XAUTOCLAIM`. |
| `SUMMARY_DM_MAX_DELIVERIES` | no | `5` | Maximum Redis delivery attempts (`XPENDING` `times_delivered`, >= 1) for retryable errors before moving the task to `<stream>:dlq` and acknowledging it. |
| `LOG_LEVEL` | no | `info` | Any `log/slog`-parseable level string. |

## Running standalone

Summary delivery caches each participant's DM clan and nonzero channel IDs in memory, avoiding repeated `CreateDMChannel` calls. A send error removes that participant's cached channel, and restart clears the cache. Recipients of one room are sent to in parallel, up to `SUMMARY_DM_MAX_PER_ROOM`, and up to `SUMMARY_DM_MAX_ROOMS` rooms run at once, so at most their product of sends is in flight. While a room runs, the bot resets its Redis idle time (`XCLAIM ... JUSTID`) every third of `SUMMARY_DM_CLAIM_IDLE_MS`, so a long room is not reclaimed and its delivery count does not grow toward `SUMMARY_DM_MAX_DELIVERIES`. On shutdown the bot stops reading tasks and waits up to 30 seconds for running ones to record their results. The shared limiter covers `SendSystemMessage` and DM channel creation within one process. Other SDK calls, such as login and socket heartbeats, are outside this limiter.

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
internal/gateway/             core service: Mezon SDK client + event handlers, HTTP server/handlers, active-room registry, Redis Stream summary consumer (`summary_stream.go`), and DM delivery (`summary_notifier.go`)
internal/userresolver/        thread-safe in-memory user_id -> profile cache, populated passively from Mezon events
internal/orchestratorclient/  HTTP client for chat forwarding and summary DM claim/result endpoints
internal/logging/             process-wide slog logger
```

## Design notes / caveats

Summary DM delivery is coordinated by orchestrator's PostgreSQL `summary_dm_deliveries` table, keyed by room UUID and recipient ID, and triggered via the shared Redis Stream (`summary_dm:stream`).

### Deployment Order (Summary DM Feature)
1. Apply orchestrator's `008_summary_dm_deliveries` migration first: from `Architect_MultiClient_Server/orchestrator_service`, run `alembic -c alembic.ini upgrade head`.
2. Ensure `agents-bot` has network access to the shared Redis instance and shares the same `INTERNAL_API_SECRET` and `SUMMARY_DM_STREAM_KEY` as `orchestrator_service`.
3. Deploy and start `agents-bot` with `SUMMARY_DM_ENABLED=true` **before** enabling orchestrator enqueue. On startup, `agents-bot` creates the stream and consumer group (`XGROUP CREATE <stream> <group> $ MKSTREAM`). Because the group starts at `$`, tasks published before the group exists would not be read.
4. Enable `SUMMARY_DM_ENQUEUE_ENABLED=true` on `orchestrator_service` (defaults to `false` so prod does not write unused summary payloads into Redis while the feature is off) and restart orchestrator.

The bot calls authenticated `POST /api/v2/rooms/{room_id}/summary-dm/claim` with the eligible recipient IDs and sends only to the returned IDs. Each outcome is reported to `/summary-dm/result`. Both endpoints use `INTERNAL_API_SECRET` as a Bearer credential. A claim failure stops delivery for that attempt. Failed deliveries and pending claims older than 10 minutes are eligible when another claim arrives. If a successful send is never recorded, an expired claim can lead to a duplicate DM.

The PostgreSQL integration tests use an isolated schema in a test database configured through `SUMMARY_DM_TEST_DATABASE_URL` (an asyncpg SQLAlchemy URL). From `Architect_MultiClient_Server`, run `python -m unittest orchestrator_service.tests.test_summary_dm_deliveries orchestrator_service.tests.test_summary_dm_api -v` with the orchestrator dependencies installed.

- **One long-lived process, not a per-room subprocess.** Unlike `agents/cmd/agent` (one process per call, spawned by `agents/cmd/worker-manager`), `agents-bot` logs into Mezon once and stays up for as long as the deployment runs; it multiplexes every concurrently active room through its own event handlers and a `room_name -> RoomInfo` map guarded by a mutex (see `internal/config`'s package doc and `Gateway.activeRooms`).
- **Passive-only user cache, and it can only know what it has seen.** `internal/userresolver`'s package doc explains why: the SDK's `Users.Fetch` only opens DM channels and never returns username/display_name, so the cache is populated solely by observing `VoiceJoinedEvent` and channel messages. A user who joins voice but never speaks still resolves (coarser voice-only name); a user `agents-bot` has never seen in either event returns not-found. Voice data never overwrites a richer chat-derived entry (see `CacheFromVoiceJoined`'s fill-if-empty policy).
- **Chat forwarding is scoped to registered rooms only.** `forwardChatIfActive` forwards a channel message only if that channel id is a currently-registered `room_name`; unregistered/unrelated channel traffic (e.g. other clan chats the bot account can see) is never pushed to orchestrator.
- **Two identifiers per room, not one.** `room_name` is the Mezon voice-channel id as a string (stable per channel, reused across calls over time); `room_id` is orchestrator's own per-call UUID, used to reject a stale unregister from an older session after a channel gets reused.
- **Authentication tokens:** `INTERNAL_API_SECRET` is used as the Bearer token for orchestrator HTTP calls (`PushChatExternal`, `/summary-dm/claim`, `/summary-dm/result`). With `mezon-sdk-go v0.4.1`, `mezonSessionToken()` calls `client.EnsureValidSession()` immediately before the raw `SendSystemMessage` HTTP send. The SDK owns Mezon session renewal; no cached `Clans.Get("0").SessionToken` copy or configured bot secret is used as the Mezon bearer token. Renewal failure prevents sending. Profile lookup uses the same helper and the SDK-owned `client.Api()` so it follows SDK node changes. `SendSystemMessage` goes to `MEZON_SYSTEM_API_URL` when set, otherwise to the SDK's current node, resolved right before each send. At startup `Login` is retried with 5s→5min jittered backoff; on reconnect the SDK renews the session only when it is near expiry, older than 5 minutes, or rejected by the server.
- **The summary content and roster travel in `DMSummaryTask`:** Orchestrator serializes the completed summary and room participant roster into the Redis Stream entry (`summary_dm:stream`). `agents-bot` filters out guest/non-numeric identities and the bot's own ID before claiming and sending DMs — no extra HTTP summary or participant reads are required.
- **One styled embed DM per recipient.** The card contains a title, local meeting time description, participant speaking minutes/percentages, the Context paragraph directly under “Nội dung cuộc hội thoại” (without a Context label), and the detail link. The author heading, Key Discussions and action items are omitted. Mezon's client controls card styling. Participant count matches the displayed roster and excludes the bot. Duration uses `finalized_at - created_at`; speaking percentages use that duration and need not sum to 100%. The entire JSON is budgeted to 4000 UTF-16 units to match the supplied team's example: the paragraph is shortened at a Unicode-safe word boundary when necessary, preserving the link. Oversized card metadata is rejected rather than sending invalid content.
- **Redis Stream delivery, retries, and DLQ:**
  - `agents-bot` joins consumer group `SUMMARY_DM_CONSUMER_GROUP`, so multiple instances load-balance tasks (each task is delivered to one instance) and tasks published while `agents-bot` is briefly offline (after group creation) remain in the stream until consumed.
  - **Success:** `XACK` is called only when all claimed recipients succeed (or none are eligible/claimed).
  - **Permanent errors** (malformed payload, empty summary text, invalid timezone, or `ClaimSummaryDMs` 4xx other than `408`/`429`): logged as errors and `XACK`ed immediately so they do not loop.
  - **Retryable errors** (`ClaimSummaryDMs` network/408/429/5xx, or any participant's `sendSummaryDM` failure): left un-acked in the PEL and reclaimed via `XAUTOCLAIM` after `SUMMARY_DM_CLAIM_IDLE_MS`. On retry, Postgres `ClaimSummaryDMs` skips already-`sent` recipients and retries only `failed` ones.
  - **Max deliveries & DLQ:** Once `XPENDING` `times_delivered >= SUMMARY_DM_MAX_DELIVERIES` (default 5), the entry (with `original_message_id`, `times_delivered`, `final_error`, `dead_letter_at`) is written to `<SUMMARY_DM_STREAM_KEY>:dlq` and `XACK`ed on the main stream. If the DLQ write fails, the message stays un-acked in PEL.
- **Why this is a separate binary from `agents`/`worker-manager`:** it isn't discoverable from `agents-bot`'s own code — `mezon-sfu` has no data channel, so chat/identity had to be solved by a bot joining Mezon's real chat API directly, architecturally unrelated to the per-room SFU media pipeline `agent`/`worker-manager` implement. It shares the bot's `AGENT_USER_ID` identity with the SFU agents by convention, not by any code-level coupling.

## Open questions

- Go 1.26.4 in `go.mod` has not been cross-checked against what's actually available in CI/deploy images (unlike `agents/README.md`, which specifies a `1.24+` floor deliberately) — worth confirming before relying on this file for a minimum-version claim.
- No Dockerfile/deploy manifest was found for `agents-bot` in this repo at the time of writing; how it's actually deployed (systemd unit, container, etc.) is not documented anywhere and wasn't guessed at here.

