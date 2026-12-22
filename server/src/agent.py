"""
Agent — Webhooks Recipe

High-level API for managing an Agora Conversational AI Agent. The session is
started with labels (recipe + session) so server-side webhook notifications can
be correlated to the session that produced them, then surfaced on a live web
timeline. On the V3 Platform API, session labels are echoed in notification
event payloads (`payload.labels`, e.g. on `1001` session state changes).

Pipeline:  DeepgramSTT(nova-3, en) → OpenAI (Agora-managed, keyless) → MiniMaxTTS

The backend has no special logic beyond attaching the correlation labels.
OPENAI_API_KEY is optional — set it only if your account requires a BYO key.
"""
import logging
import os
import time
from typing import Any, Dict, Optional

from agora_agent import AsyncAgora
from agora_agent.agentkit import Agent as AgoraAgent
from agora_agent.agentkit.vendors import DeepgramSTT, MiniMaxTTS, OpenAI

logger = logging.getLogger("uvicorn.error")

INSTRUCTIONS = "You are a friendly voice assistant. Keep replies to one or two sentences."
DEFAULT_GREETING = "Hi! Start and stop me, and watch the server-side webhook timeline."
OPENAI_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"

# Limits of the v3 API for RTC sessions.
MAX_CHANNEL_NAME_BYTES = 64
MAX_RTC_UID = 2147483647

TURN_DETECTION = {
    "speech_threshold": 0.5,
    "start_of_speech": {
        "type": "vad",
        "interrupt_duration_ms": 160,
        "prefix_padding_ms": 300,
    },
    "end_of_speech": {"type": "vad", "silence_duration_ms": 480},
}


def validate_session_args(channel_name: str, agent_uid: int, user_uid: int) -> None:
    """Reject values the v3 API would refuse before calling it."""
    if not channel_name or not str(channel_name).strip():
        raise ValueError("channel_name is required and cannot be empty")
    if len(str(channel_name).encode("utf-8")) > MAX_CHANNEL_NAME_BYTES:
        raise ValueError(f"channel_name must be at most {MAX_CHANNEL_NAME_BYTES} bytes")
    if agent_uid <= 0:
        raise ValueError("agent_uid is required and cannot be empty")
    if user_uid <= 0:
        raise ValueError("user_uid is required and cannot be empty")
    if agent_uid > MAX_RTC_UID or user_uid > MAX_RTC_UID:
        raise ValueError(f"agent_uid and user_uid must be at most {MAX_RTC_UID}")


class Agent:
    """
    High-level wrapper for Agora Conversational AI Agent with webhook correlation labels.

    Uses the managed OpenAI vendor (Agora-managed, keyless) with a simple
    friendly prompt. The SDK signs the agent's RTC + RTM token and authenticates
    the REST calls from the App ID and App Certificate.
    """

    def __init__(self):
        self.app_id = os.getenv("AGORA_APP_ID")
        self.app_certificate = os.getenv("AGORA_APP_CERTIFICATE")
        self.greeting = os.getenv("AGENT_GREETING", DEFAULT_GREETING)

        # OpenAI is Agora-managed (keyless). OPENAI_API_KEY is optional.
        self.openai_api_key = os.getenv("OPENAI_API_KEY")
        self.openai_model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

        if not self.app_id or not self.app_certificate:
            raise ValueError("AGORA_APP_ID and AGORA_APP_CERTIFICATE are required")

        self.client = AsyncAgora(
            app_id=self.app_id,
            app_certificate=self.app_certificate,
        )

        # Track active sessions by session ID
        self._sessions: Dict[str, Any] = {}

    def _llm(self) -> OpenAI:
        # Without a key the LLM uses Agora-managed credentials. A BYO key needs the endpoint.
        byok = (
            {"api_key": self.openai_api_key, "base_url": OPENAI_CHAT_COMPLETIONS_URL}
            if self.openai_api_key
            else {}
        )
        return OpenAI(
            model=self.openai_model,
            failure_message="Please wait a moment.",
            max_history=50,
            temperature=0.7,
            **byok,
        )

    def configuration(self) -> AgoraAgent:
        stt = DeepgramSTT(model="nova-3", language="en")
        tts = MiniMaxTTS(model="speech-2.6-turbo", voice_id="English_captivating_female1")

        return (
            AgoraAgent(
                client=self.client,
                instructions=INSTRUCTIONS,
                greeting=self.greeting,
                turn_detection=TURN_DETECTION,
            )
            .with_stt(stt)
            .with_llm(self._llm())
            .with_tts(tts)
        )

    async def start(
        self,
        channel_name: str,
        agent_uid: int,
        user_uid: int,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Start the agent with labels that webhook notifications echo back."""
        validate_session_args(channel_name, agent_uid, user_uid)

        label_session = session_id or f"agent_{channel_name}_{agent_uid}_{int(time.time())}"

        session = self.configuration().create_async_session(
            channel=channel_name,
            agent_uid=str(agent_uid),
            remote_uids=[str(user_uid)],
            idle_timeout=30,
            max_duration=3600,  # hard stop after one hour (seconds)
            audio_scenario="chorus",  # web client → ultra-low-latency chorus profile
            # Echoed in this session's notification payloads (payload.labels).
            labels={"recipe": "webhooks", "session": label_session},
        )

        logger.info(
            "Starting agent channel=%s agent_uid=%s user_uid=%s label_session=%s",
            channel_name,
            agent_uid,
            user_uid,
            label_session,
        )

        try:
            # start() returns the session ID, which /stopAgent needs.
            agent_id = await session.start()
        except Exception:
            logger.exception(
                "Failed to start agent channel=%s agent_uid=%s user_uid=%s",
                channel_name,
                agent_uid,
                user_uid,
            )
            raise

        # Save session for later stop
        self._sessions[agent_id] = session

        logger.info(
            "Started agent agent_id=%s channel=%s",
            agent_id,
            channel_name,
        )

        return {
            "agent_id": agent_id,
            "channel_name": channel_name,
            "status": "started",
        }

    async def stop(self, agent_id: str) -> None:
        """Stop a session. Succeeds if it has already ended or is already stopping."""
        if not agent_id or not str(agent_id).strip():
            raise ValueError("agent_id is required and cannot be empty")

        session = self._sessions.pop(agent_id, None)
        try:
            if session:
                await session.stop()
            else:
                # Not started by this process, for example after a restart.
                await self.client.stop_agent(agent_id)
        except Exception:
            # The agent may still be running. Keep the session so the caller can retry.
            if session:
                self._sessions[agent_id] = session
            logger.exception("Failed to stop agent agent_id=%s", agent_id)
            raise

        logger.info("Stopped agent agent_id=%s", agent_id)
