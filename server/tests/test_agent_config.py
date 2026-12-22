import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
os.environ.setdefault("AGORA_APP_ID", "x")
os.environ.setdefault("AGORA_APP_CERTIFICATE", "y")
import agent as a  # noqa: E402
import server as s  # noqa: E402


def test_agent_constructs():
    inst = a.Agent()
    assert inst.openai_model


def _all_route_paths(app):
    """Collect paths from both direct routes and included sub-routers (FastAPI compat)."""
    paths = set()
    for r in app.routes:
        if hasattr(r, "path"):
            paths.add(r.path)
        if hasattr(r, "original_router"):
            for sr in r.original_router.routes:
                if hasattr(sr, "path"):
                    paths.add(sr.path)
    return paths


def test_webhooks_routes_are_mounted():
    paths = _all_route_paths(s.app)
    assert "/ncsNotify" in paths
    assert "/webhooks/stream" in paths
    assert "/webhooks/reset" in paths


def _start_wire_body(monkeypatch, **start_kwargs):
    """Start the real Agent with the SDK transport mocked; return the session request body."""
    import asyncio
    import json

    import httpx

    bodies = []

    async def send(self, request, **kwargs):
        if request.method == "POST" and request.url.path.endswith("/sessions/ephemeral"):
            bodies.append(json.loads(request.content))
        return httpx.Response(
            201, json={"agent_session_id": "session-id", "create_ts": 1, "status": "starting"}, request=request
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    sys.modules.pop("agent", None)
    import agent

    instance = agent.Agent()
    asyncio.run(instance.start("ch", 111, 222, **start_kwargs))
    (body,) = bodies
    return instance, body


def test_session_labels_replace_with_labels(fake_env, monkeypatch):
    """V3 passes labels on the session; webhook payloads echo them for correlation."""
    _, body = _start_wire_body(monkeypatch, session_id="tab-123")
    assert body["labels"] == {"recipe": "webhooks", "session": "tab-123"}


def test_session_label_defaults_when_no_session_id(fake_env, monkeypatch):
    _, body = _start_wire_body(monkeypatch)
    assert body["labels"]["recipe"] == "webhooks"
    assert body["labels"]["session"].startswith("agent_ch_111_")
