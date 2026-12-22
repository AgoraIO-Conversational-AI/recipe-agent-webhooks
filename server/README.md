# Agora Agent Backend — Webhooks Recipe

FastAPI service that owns Agora token generation, agent session lifecycle, and a
self-contained Agora NCS webhook receiver for the webhooks recipe. It is the
service the web client reaches through the Next.js `/api/*` rewrite proxy
(port 8000).

## What this service does

Starts a conversational AI agent using only Agora-managed vendors — **zero
provider-key** — and attaches correlation labels so server-side notifications can
be tied back to the session that produced them:

- `labels={"recipe": "webhooks", "session": <sessionId or name>}` passed to
  `create_async_session` (`agora-agents==3.0.0b1`, V3 Platform API); Agora echoes
  them in notification `payload.labels` (for example on `1001` session state changes)

It also receives Agora Notification Center Service (NCS) callbacks at
`POST /ncsNotify`, verifies the HMAC-SHA256 signature when a secret is set,
stores events append-only in SQLite, and streams them to the web over SSE.

**Pipeline:** `DeepgramSTT(nova-3, en)` → `OpenAI` (Agora-managed, keyless) → `MiniMaxTTS`

The `OpenAI` vendor is Agora-managed (keyless by default). There is **no
separate `llm/` service** in this recipe.

## The receiver — `src/webhooks.py`

- `store_event` / `recent_events` / `reset_events` — append-only SQLite store
  (`WEBHOOKS_DB_PATH`, default `webhooks.db` in the server root;
  `/tmp/webhooks.db` in Docker; `recent_events` oldest-first).
- `verify_signature(secret, raw_body, signature_v2)` — accept if no secret is set
  (dev mode); otherwise require a matching `Agora-Signature-V2` HMAC-SHA256.
- `parse_event` / `event_display_name` — normalize the NCS envelope
  (`{noticeId, productId (23), eventType, notifyMs, sid, payload}`); `1001` →
  "Session <status>" (e.g. "Session running"), `1002` "Session transcripts",
  `1003` "Session errors", `1004` "Turns finished", `1101` "RTC token expiring".
- `SseHub` — in-process fan-out to connected SSE clients.
- `router` — `POST /ncsNotify`, `GET /webhooks/stream`, `POST /webhooks/reset`,
  mounted via `app.include_router(webhooks.router)`.

## Run

Use the repo-root `README.md` for the full local flow (`bun run dev`) and the
Agent Studio / ngrok setup. To work on this module directly:

The root commands below select the correct virtualenv interpreter on macOS,
Linux, and Windows, so activation is not required:

```shell
bun run setup:server
bun run backend
```

Tests:

```bash
python -m py_compile src/*.py
pytest tests
```

## Environment

Required:

- `AGORA_APP_ID` — Agora project App ID.
- `AGORA_APP_CERTIFICATE` — Agora project App Certificate.

Optional:

| Variable | Default | Notes |
| --- | :---: | --- |
| `AGORA_NOTIFICATION_SECRET` | — | The webhook's signing secret (Agent Studio → Webhooks). Enables signature verification. **Not** an LLM/provider key. |
| `WEBHOOKS_DB_PATH` | `webhooks.db` | Where received events are stored. Relative paths resolve from the server root; Docker uses `/tmp/webhooks.db`. |
| `OPENAI_MODEL` | `gpt-4o-mini` | OpenAI model |
| `OPENAI_API_KEY` | — | BYO only — Agora manages the OpenAI key by default (keyless). Set only if your account requires it. |
| `AGENT_GREETING` | built-in | Optional opening line override |

## API

- `GET /get_config` — token + channel/UID config
- `POST /startAgent` — start an agent session (optional `sessionId` label)
- `POST /stopAgent` — stop an agent session
- `POST /ncsNotify` — receive an Agora NCS notification callback
- `GET /webhooks/stream` — SSE: replay recent events, then stream new ones
- `POST /webhooks/reset` — clear the stored events

`/get_config` returns a one-hour RTC + RTM client token (it cannot call the
Conversational AI REST API). `/get_config` and `/startAgent` return `400` for a
channel name over 64 UTF-8 bytes or a UID above 2147483647 (V3 limits).
`/startAgent` still accepts a legacy `parameters.output_audio_codec` field and
ignores it.

The repo-root `bun run verify:local:fastapi` exercises the agent routes through
the Next proxy using a fake agent, so no live Agora session is required. To
receive real callbacks, tunnel the backend (`ngrok http 8000`) and create a
webhook in Agent Studio with `https://<ngrok>/ncsNotify` as the receiving URL.
