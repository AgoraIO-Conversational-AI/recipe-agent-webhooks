"""V3 Platform API contract: the wire body the real Agent sends, arg limits, stop, routes.

The SDK's HTTP transport is monkeypatched, so no Agora cloud or real credentials are used.
"""
import asyncio
import json
import sys

import httpx
import pytest

EXPECTED_AUDIO_SCENARIO = "chorus"
SESSIONS_URL = "https://agents.api.agora.io/v1/projects/0123456789abcdef0123456789abcdef/sessions"


def _fresh_agent_module():
    sys.modules.pop("agent", None)
    import agent

    return agent


def _mock_api(monkeypatch, stop_response=(200, {"agent_session_id": "session-id", "status": "stopping"})):
    """Answer the SDK's HTTP requests and record (method, url, json body)."""
    api = {"requests": [], "stop": stop_response}

    async def send(self, request, **kwargs):
        body = json.loads(request.content) if request.content else None
        api["requests"].append((request.method, str(request.url), body))
        if request.url.path.endswith(":stop"):
            status_code, payload = api["stop"]
        else:
            status_code, payload = 201, {"agent_session_id": "session-id", "create_ts": 1, "status": "starting"}
        return httpx.Response(status_code, json=payload, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return api


def _start_body(monkeypatch):
    api = _mock_api(monkeypatch)
    agent = _fresh_agent_module()
    instance = agent.Agent()
    result = asyncio.run(instance.start("ch", 111, 222))
    assert result == {"agent_id": "session-id", "channel_name": "ch", "status": "started"}
    (method, url, body), = api["requests"]
    assert (method, url) == ("POST", f"{SESSIONS_URL}/ephemeral")
    return agent, instance, body


def test_start_sends_v3_ephemeral_session(fake_env, monkeypatch):
    agent, instance, body = _start_body(monkeypatch)
    config = body["agent"]
    # V2-only fields are gone: RTM, metrics and error messages are always on in V3.
    assert {"advanced_features", "parameters"}.isdisjoint(config)
    assert config["greeting"] == {"mode": "text", "text": instance.greeting}
    assert isinstance(config["instructions"], str) and config["instructions"]

    pipeline = config["pipeline"]
    assert pipeline["llm"]["vendor"] == "openai"
    assert pipeline["llm"]["model"] == "gpt-4o-mini"
    assert pipeline["llm"]["failure_message"]
    assert pipeline["llm"]["max_history"] > 0
    assert "system_messages" not in pipeline["llm"]
    assert pipeline["tts"]["vendor"] == "minimax"
    assert pipeline["tts"]["params"]["model"] == "speech-2.6-turbo"
    assert pipeline["tts"]["params"]["voice_setting"]["voice_id"]
    assert pipeline["turn_detection"] == agent.TURN_DETECTION
    for stage in ("asr", "llm", "tts"):
        assert pipeline[stage]["credential"] == {"mode": "managed"}

    transport = body["transport"]
    assert transport["type"] == "rtc" and transport["channel"] == "ch"
    assert transport["uid"] == "111" and transport["subscribe_uids"] == ["222"]
    assert transport.get("audio_scenario") == (EXPECTED_AUDIO_SCENARIO or None)
    assert transport["token"]
    assert "enable_string_uid" not in transport
    assert body["lifecycle"] == {"idle_timeout_ms": 30000, "max_duration_ms": 3600000}


def test_byo_openai_key_uses_byok_credential(fake_env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    _, _, body = _start_body(monkeypatch)
    llm = body["agent"]["pipeline"]["llm"]
    assert llm["credential"] == {"mode": "byok", "fields": {"api_key": "sk-test"}}
    assert llm["url"] == "https://api.openai.com/v1/chat/completions"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"channel_name": "", "agent_uid": 1, "user_uid": 2},
        {"channel_name": "c", "agent_uid": 0, "user_uid": 2},
        {"channel_name": "c", "agent_uid": 1, "user_uid": 0},
        {"channel_name": "c" * 65, "agent_uid": 1, "user_uid": 2},
        {"channel_name": "é" * 33, "agent_uid": 1, "user_uid": 2},  # 66 UTF-8 bytes
        {"channel_name": "c", "agent_uid": 2147483648, "user_uid": 2},
        {"channel_name": "c", "agent_uid": 1, "user_uid": 2147483648},
    ],
)
def test_start_rejects_values_beyond_rtc_limits(fake_env, monkeypatch, kwargs):
    api = _mock_api(monkeypatch)
    with pytest.raises(ValueError):
        asyncio.run(_fresh_agent_module().Agent().start(**kwargs))
    assert api["requests"] == []


def test_start_accepts_rtc_limits(fake_env, monkeypatch):
    api = _mock_api(monkeypatch)
    result = asyncio.run(
        _fresh_agent_module().Agent().start(channel_name="c" * 64, agent_uid=2147483647, user_uid=2147483647)
    )
    assert result["agent_id"] == "session-id"
    assert len(api["requests"]) == 1


def test_stop_uses_session_or_agent_id(fake_env, monkeypatch):
    api = _mock_api(monkeypatch)
    instance = _fresh_agent_module().Agent()
    asyncio.run(instance.start("ch", 111, 222))
    asyncio.run(instance.stop("session-id"))
    asyncio.run(instance.stop("unknown-id"))
    stops = [(m, u) for m, u, _ in api["requests"] if u.endswith(":stop")]
    assert stops == [
        ("POST", f"{SESSIONS_URL}/session-id:stop"),
        ("POST", f"{SESSIONS_URL}/unknown-id:stop"),
    ]


@pytest.mark.parametrize("status_code, reason", [(404, "TaskNotFound"), (409, "TaskNotRunning")])
def test_stop_treats_finished_session_as_success(fake_env, monkeypatch, status_code, reason):
    _mock_api(monkeypatch, (status_code, {"reason": reason}))
    instance = _fresh_agent_module().Agent()
    asyncio.run(instance.start("ch", 111, 222))
    asyncio.run(instance.stop("session-id"))


def test_failed_stop_is_raised_and_can_be_retried(fake_env, monkeypatch):
    api = _mock_api(monkeypatch, (500, {"reason": "InternalError"}))
    instance = _fresh_agent_module().Agent()
    asyncio.run(instance.start("ch", 111, 222))
    with pytest.raises(Exception):
        asyncio.run(instance.stop("session-id"))
    api["stop"] = (200, {"agent_session_id": "session-id", "status": "stopping"})
    asyncio.run(instance.stop("session-id"))
    assert sum(1 for _, u, _ in api["requests"] if u.endswith("session-id:stop")) == 2


def test_get_config_returns_client_contract(client):
    r = client.get("/get_config", params={"uid": 0})
    assert r.status_code == 200
    data = r.json()["data"]
    assert set(data) == {"app_id", "token", "uid", "channel_name", "agent_uid"}
    assert int(data["uid"]) > 0 and int(data["agent_uid"]) > 0
    assert len(data["channel_name"].encode("utf-8")) <= 64


@pytest.mark.parametrize(
    "params", [{"uid": 2147483648}, {"channel": "c" * 65}],
)
def test_get_config_rejects_values_beyond_rtc_limits(client, params):
    assert client.get("/get_config", params=params).status_code == 400


def test_start_and_stop_routes(client):
    r = client.post("/startAgent", json={"channelName": "ch", "rtcUid": 111, "userUid": 222})
    assert r.status_code == 200
    assert r.json()["data"]["agent_id"] == "fake-agent-111"
    r = client.post("/stopAgent", json={"agentId": "fake-agent-111"})
    assert r.status_code == 200 and r.json()["code"] == 0
    assert client.fake_agent.stopped == ["fake-agent-111"]


def test_start_route_tolerates_legacy_output_audio_codec(client):
    r = client.post(
        "/startAgent",
        json={"channelName": "ch", "rtcUid": 111, "userUid": 222, "parameters": {"output_audio_codec": "PCMU"}},
    )
    assert r.status_code == 200
    assert client.fake_agent.started[0][:3] == ("ch", 111, 222)
