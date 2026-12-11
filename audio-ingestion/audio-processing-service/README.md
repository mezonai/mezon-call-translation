# audio-processing-service

Redis Stream worker that builds a room's **full-room audio file**: all
participants' tracks mixed onto one timeline, as one Ogg/Opus file.

It does not touch per-participant tracks. Since record-service stores the
agent's original Ogg/Opus directly, there is no per-track conversion step any
more; the old PCM -> Ogg derivative consumer is still started but stays idle
(orchestrator no longer publishes `audio_derivative:stream` jobs).

## Flow

```text
orchestrator (room finalized + every track's Ogg ready or failed)
  -> RoomAudioMixService picks the playable tracks (same rule as get_audio_info)
  -> rooms.full_audio_info = {status: "pending", job_id, start_ns}
  -> XADD room_audio_mix:stream
audio-processing-service (group room-audio-mix-workers)
  -> downloads every track from MinIO, checks each with ffprobe
  -> ffmpeg mixes them at their offsets -> {room_id}/full-audio.ogg
  -> uploads it next to the tracks
  -> POST room_audio_mix.updated (processing -> completed | partial | failed)
orchestrator
  -> saves rooms.full_audio_info, SSE room_full_audio_done
  -> GET /api/v2/rooms/full_audio_info/{room_id}
```

- `completed`: every track of the room is in the mix; `partial`: some track
  had no playable audio (e.g. `recording.failed`), decided by orchestrator.
- The worker never drops a track itself: a track it cannot download or read
  fails the whole job, which is retried up to `REDIS_MAX_RETRIES`; only the
  last attempt reports `failed`, naming every unreadable track
  (`unreadable_tracks`). Orchestrator then logs an error, which goes to the
  notification channel.
- Manual re-run (internal key, `Authorization: Bearer <INTERNAL_API_SECRET>`):
  `POST /api/v2/rooms/id/{room_id}/retry-full-audio`. With
  `?skip_unreadable=true`, tracks that still can't be read on the last
  attempt are left out and the result is `partial` with `skipped_tracks`.
- A track with a hole in the middle (an upload part lost) is mixed with
  silence in the hole, so the rest of it stays at its real time.

## Requirements

- Python 3.11+, `pip install .`
- `ffmpeg` (with libopus) and `ffprobe` on the host
- Redis, MinIO (same bucket as record-service), orchestrator's
  `INTERNAL_API_SECRET`

## Configuration

See `deploy/systemd/common.env.example`. Room mix settings:

| Variable | Default | Meaning |
|---|---|---|
| `ROOM_MIX_SAMPLE_RATE` | `48000` | Output rate of the mixed file (tracks are 48kHz Opus) |
| `ROOM_MIX_FFMPEG_TIMEOUT_SECONDS` | `1800` | Timeout of one mix (a whole room) |
| `ROOM_MIX_CLAIM_MIN_IDLE_TIME_MS` | `2700000` | Idle time before another instance may claim a job; must exceed the longest job |
| `FFPROBE_PATH` | `ffprobe` | ffprobe binary |

`TRANSCODE_*` settings only apply to the legacy derivative consumer (channels
and bitrate are shared with the mix).

## Testing

Unit tests live in `tests/` and use the standard library `unittest`; Redis,
MinIO and orchestrator are faked, so no running services or `.env` file are
needed.

Run from this directory with the service's virtualenv activated:

```bash
pip install .
python -m unittest discover -s tests -v
```

- The mix timeline tests run real `ffmpeg` and `ffprobe`; without them on
  `PATH` they are skipped, not failed.
- Name new files `test_*.py`.

GitHub Actions runs these tests on pull requests into `develop`, `main` and
`release*` that touch this service
(`.github/workflows/audio-processing-service-tests.yml`). A failure is shown
on the pull request but does not block the merge.

## Deployment

See [`deploy/systemd/README.md`](deploy/systemd/README.md).
