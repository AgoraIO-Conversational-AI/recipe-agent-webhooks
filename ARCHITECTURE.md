# Architecture — Webhooks Recipe

Two processes. The browser talks only to Next.js `/api/*`, which rewrites to the
agent backend. The agent backend owns Agora tokens, agent lifecycle, and a
self-contained NCS webhook receiver. OpenAI is Agora-managed (keyless) — no
separate LLM service is needed.

The net-new work in this recipe is the **server-side receiver**
(`server/src/webhooks.py`) plus a web timeline driven by Server-Sent Events.
The agent attaches a `session` label so callbacks can be correlated to the tab
that started them.

## Request / callback flow

```
Browser
  │  GET  /api/get_config           → token + channel/UIDs
  │  POST /api/startAgent {sessionId}→ start agent session (labels attached)
  │  EventSource /api/webhooks/stream→ subscribe to the live timeline (SSE)
  ▼
Next.js  (rewrites /api/* → AGENT_BACKEND_URL)
  ▼
Agent backend (server/, :8000)
  │  builds session with:
  │    Agent(instructions=friendly assistant), OpenAI(model=OPENAI_MODEL)
  │    create_async_session(labels={"recipe": "webhooks", "session": sessionId})
  ▼
Agora ConvoAI Cloud
  │  user speech → Deepgram STT (managed, nova-3, en)
  │  text → OpenAI (Agora-managed, keyless)
  │  reply → MiniMax TTS (managed)
  │
  │  Notification Center Service (NCS) → POST /ncsNotify on the backend:
  │    1001 session state changed (running / stopped), 1002–1004, 1101
  │    (payload.labels carries the labels)
  ▼
NCS receiver (server/src/webhooks.py)
  │  verify-if-secret-set (HMAC-SHA256 over the raw body)
  │  store append-only (SQLite, WEBHOOKS_DB_PATH)
  │  fan-out to in-process SSE subscribers
  ▼
GET /webhooks/stream  ──SSE──▶  Server-side webhook timeline in the web UI
```

`POST /api/stopAgent { agentId }` ends the session (producing a `1001` with
status `stopped`).
`POST /api/webhooks/reset` clears the stored events.

## Why no llm/ service

This recipe uses the **managed OpenAI vendor**
(`agora_agent.agentkit.vendors.OpenAI`). Agora holds the OpenAI API key on its
cloud; the recipe is zero provider-key by default. An optional `OPENAI_API_KEY`
env var lets you bring your own account if needed.

This means:
- No `llm/` service to expose publicly.
- The only required credentials are `AGORA_APP_ID` + `AGORA_APP_CERTIFICATE`.
- The optional `AGORA_NOTIFICATION_SECRET` is the **Agora-side** signing secret
  of the webhook you create in Agent Studio, used only to verify callback
  signatures — it is **not** an LLM/provider key.

## The receiver (`server/src/webhooks.py`)

A single self-contained module, mounted via `app.include_router(webhooks.router)`:

| Piece | Responsibility |
| --- | --- |
| `store_event` / `recent_events` / `reset_events` | Append-only SQLite store (`WEBHOOKS_DB_PATH`, default `server/webhooks.db` locally and `/tmp/webhooks.db` in Docker). `recent_events` returns oldest-first for the timeline. |
| `verify_signature(secret, raw_body, signature_v2)` | Accept if no secret is configured (dev mode); otherwise require a matching `Agora-Signature-V2` HMAC-SHA256 over the raw body. |
| `parse_event` / `event_display_name` | Normalize the NCS envelope (`{noticeId, productId (23), eventType, notifyMs, sid, payload}`; retain the raw payload verbatim); map `1001`→"Session <status>", `1002`→"Session transcripts", `1003`→"Session errors", `1004`→"Turns finished", `1101`→"RTC token expiring". |
| `SseHub` | In-process fan-out of received events to connected SSE clients. |
| `router` | `POST /ncsNotify`, `GET /webhooks/stream`, `POST /webhooks/reset`. |

## Webhook event surface

NCS callbacks (V3 Platform, product ID `23`) arrive at `/ncsNotify` for the
events you subscribe to in the Agent Studio webhook. The web client subscribes
over SSE.

| Event type | Display name | What it carries |
| --- | --- | --- |
| `1001` | Session `<status>` (e.g. Session running, Session stopped) | `status`, `transport.channel`, `message` (where provided), labels (`recipe`, `session`) |
| `1002` | Session transcripts | Raw payload retained verbatim |
| `1003` | Session errors | Raw payload retained verbatim |
| `1004` | Turns finished | Raw payload retained verbatim |
| `1101` | RTC token expiring | Raw payload retained verbatim |
| other | `Event <n>` | Raw payload retained verbatim |

> **Note:** received payloads can contain transcript or error data. The SQLite
> store is ephemeral by default and gitignored; **Clear** / `/webhooks/reset`
> wipes it.

## API (agent backend, port 8000)

| Endpoint | Method | Description |
| --- | --- | --- |
| `/get_config` | GET | Token + channel/UID config |
| `/startAgent` | POST | Start the agent session (optional `sessionId` label) |
| `/stopAgent` | POST | Stop the agent by `agent_id` |
| `/ncsNotify` | POST | Receive an Agora NCS notification callback |
| `/webhooks/stream` | GET | SSE: replay recent events, then stream new ones |
| `/webhooks/reset` | POST | Clear the stored events |

The browser calls these as `/api/*`; Next rewrites them to `AGENT_BACKEND_URL`.

## Auth

- Browser → agent backend: none (local dev).
- Agent backend → Agora cloud: Token007, generated from `AGORA_APP_ID` +
  `AGORA_APP_CERTIFICATE`.
- Agora cloud → agent backend (NCS): HMAC-SHA256 signature in `Agora-Signature-V2`,
  verified against `AGORA_NOTIFICATION_SECRET` when set (dev mode otherwise).
- Agora cloud → OpenAI: Agora-managed key (transparent to this recipe).
  Optionally overridden by `OPENAI_API_KEY` if provided.
