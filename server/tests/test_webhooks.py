import os, sys, importlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


def _fresh(tmp_path, monkeypatch):
    """Import webhooks with an isolated DB path."""
    monkeypatch.setenv("WEBHOOKS_DB_PATH", str(tmp_path / "wh.db"))
    import webhooks
    importlib.reload(webhooks)
    return webhooks


def test_default_db_path_is_in_server_root(monkeypatch):
    monkeypatch.delenv("WEBHOOKS_DB_PATH", raising=False)
    import webhooks
    importlib.reload(webhooks)
    expected = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "webhooks.db"))
    assert os.path.normcase(webhooks._db_path()) == os.path.normcase(expected)


def test_store_and_recent_roundtrip(tmp_path, monkeypatch):
    wh = _fresh(tmp_path, monkeypatch)
    rec = wh.store_event({"eventType": 1001, "notifyMs": 111, "sid": "s1",
                          "payload": {"status": "running", "transport": {"type": "rtc", "channel": "c"}, "labels": {"session": "abc"}}})
    assert rec["id"] >= 1
    assert rec["eventType"] == 1001
    assert rec["payload"]["labels"]["session"] == "abc"
    rows = wh.recent_events()
    assert len(rows) == 1
    assert rows[0]["eventType"] == 1001


def test_recent_is_newest_last_and_append_only(tmp_path, monkeypatch):
    wh = _fresh(tmp_path, monkeypatch)
    wh.store_event({"eventType": 1001, "notifyMs": 1, "sid": "s", "payload": {}})
    wh.store_event({"eventType": 1002, "notifyMs": 2, "sid": "s", "payload": {}})
    wh.store_event({"eventType": 1002, "notifyMs": 2, "sid": "s", "payload": {}})  # duplicate kept
    rows = wh.recent_events()
    assert [r["eventType"] for r in rows] == [1001, 1002, 1002]  # newest last, dupes retained


def test_reset_clears(tmp_path, monkeypatch):
    wh = _fresh(tmp_path, monkeypatch)
    wh.store_event({"eventType": 1001, "notifyMs": 1, "sid": "s", "payload": {}})
    wh.reset_events()
    assert wh.recent_events() == []


import hashlib, hmac


def test_verify_dev_mode_when_secret_unset(tmp_path, monkeypatch):
    wh = _fresh(tmp_path, monkeypatch)
    assert wh.verify_signature(None, b'{"a":1}', None) is True
    assert wh.verify_signature("", b'{"a":1}', "anything") is True


def test_verify_requires_matching_hmac_when_secret_set(tmp_path, monkeypatch):
    wh = _fresh(tmp_path, monkeypatch)
    secret, raw = "shh", b'{"eventType":1001}'
    good = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    assert wh.verify_signature(secret, raw, good) is True
    assert wh.verify_signature(secret, raw, "deadbeef") is False
    assert wh.verify_signature(secret, raw, None) is False


def test_parse_event_extracts_envelope(tmp_path, monkeypatch):
    wh = _fresh(tmp_path, monkeypatch)
    body = {"eventType": 1002, "notifyMs": 9, "sid": "abc",
            "payload": {"agent_session_id": "abc", "status": "stopped", "transport": {"type": "rtc", "channel": "c"}, "message": "OK", "labels": {"session": "s1"}}}
    ev = wh.parse_event(body)
    assert ev["eventType"] == 1002 and ev["sid"] == "abc"
    # The V3 payload is retained verbatim, including the echoed session labels.
    assert ev["payload"]["transport"]["channel"] == "c"
    assert ev["payload"]["labels"] == {"session": "s1"}


def test_parse_event_tolerates_missing_fields(tmp_path, monkeypatch):
    wh = _fresh(tmp_path, monkeypatch)
    ev = wh.parse_event({"eventType": 777})  # unknown type, no payload
    assert ev["eventType"] == 777 and ev["payload"] == {}


def test_event_display_name(tmp_path, monkeypatch):
    wh = _fresh(tmp_path, monkeypatch)
    assert wh.event_display_name(1001) == "Session state changed"
    assert wh.event_display_name(1001, {"status": "running"}) == "Session running"
    assert wh.event_display_name(1001, {"status": "stopped"}) == "Session stopped"
    assert wh.event_display_name(1002) == "Session transcripts"
    assert wh.event_display_name(1003) == "Session errors"
    assert wh.event_display_name(1004) == "Turns finished"
    assert wh.event_display_name(1101) == "RTC token expiring"
    # V2 engine event types are no longer mapped.
    assert wh.event_display_name(101) == "Event 101"
    assert wh.event_display_name(777) == "Event 777"
    assert wh.event_display_name(None) == "Event"


import asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _client(wh):
    app = FastAPI()
    app.include_router(wh.router)
    return TestClient(app)


def test_ncsnotify_stores_and_returns_200_dev_mode(tmp_path, monkeypatch):
    wh = _fresh(tmp_path, monkeypatch)
    client = _client(wh)
    body = {"eventType": 1001, "notifyMs": 1, "sid": "s",
            "payload": {"status": "running", "transport": {"type": "rtc", "channel": "c"}, "labels": {"session": "abc"}}}
    r = client.post("/ncsNotify", json=body)
    assert r.status_code == 200 and r.json()["code"] == 0
    assert wh.recent_events()[0]["eventType"] == 1001


def test_ncsnotify_rejects_bad_signature_when_secret_set(tmp_path, monkeypatch):
    monkeypatch.setenv("AGORA_NOTIFICATION_SECRET", "shh")
    wh = _fresh(tmp_path, monkeypatch)
    client = _client(wh)
    r = client.post("/ncsNotify", json={"eventType": 1001},
                    headers={"Agora-Signature-V2": "wrong"})
    assert r.status_code == 401
    assert wh.recent_events() == []


def test_reset_endpoint(tmp_path, monkeypatch):
    wh = _fresh(tmp_path, monkeypatch)
    client = _client(wh)
    client.post("/ncsNotify", json={"eventType": 1001, "payload": {}})
    r = client.post("/webhooks/reset")
    assert r.status_code == 200
    assert wh.recent_events() == []


def test_sse_hub_publish_subscribe(tmp_path, monkeypatch):
    wh = _fresh(tmp_path, monkeypatch)

    async def go():
        hub = wh.SseHub()
        q = hub.subscribe()
        hub.publish({"eventType": 1001})
        got = await asyncio.wait_for(q.get(), timeout=1)
        hub.unsubscribe(q)
        return got

    assert asyncio.run(go())["eventType"] == 1001


def test_sse_response_disables_proxy_buffering(tmp_path, monkeypatch):
    wh = _fresh(tmp_path, monkeypatch)
    request = wh.Request({"type": "http", "method": "GET", "path": "/webhooks/stream", "headers": []})
    response = asyncio.run(wh.webhooks_stream(request))

    assert response.headers["cache-control"] == "no-cache, no-transform"
    assert response.headers["x-accel-buffering"] == "no"
