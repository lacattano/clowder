"""The ready handshake for a newly made agent.

A pane can be live before its Pi session is ready for a brief. Sending a brief into
that gap can leave it typed in the editor while the record says it was dispatched.
So a new agent is not ready until its role skill has been sent as its first prompt
and the agent has acknowledged over the agent bus. When no bus read command is
configured, the fallback waits for the two things the tool can see: the session file
appears and the pane's input box becomes readable.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

from . import marker
from .errors import MuxError
from .mux import AgentInfo, Mux

DEFAULT_TIMEOUT_S = 30.0
POLL_S = 0.1

ACK_WORDS = ("ready", "ack", "acknowledged", "loaded")
BAD_ACK_WORDS = (
    "no messages",
    "no new messages",
    "0 new messages",
    "inbox empty",
    "empty inbox",
    "not in a session",
    "mesh offline",
    "not joined",
    "not ready",
    "no acknowledgement",
    "no acknowledgment",
    "no ack",
    "error",
    "failed",
    "denied",
)


@dataclass(frozen=True)
class HandshakeResult:
    """What the readiness wait proved, or why it stopped short."""

    ready: bool
    mode: str  # bus | session
    skill: str | None = None
    session_up: bool = False
    skill_sent: bool = False
    on_bus: bool = False
    ack: str | None = None
    why: str | None = None

    @property
    def ready_line(self) -> str:
        if self.ready:
            if self.mode == "bus":
                if self.session_up:
                    return "session up, role skill loaded, on the bus"
                return "role skill loaded, on the bus; session file not seen"
            return "session up, role skill sent; no bus configured so not checked on the bus"
        return self.why or "the readiness check did not pass"


def not_ready_line(name: str, why: str | None) -> str:
    """The one dispatch-facing sentence for an agent that is not ready."""
    detail = " ".join((why or "").split())
    if detail:
        detail = detail[:1].upper() + detail[1:]
    if detail and not detail.endswith("."):
        detail += "."
    base = f"agent {name} is not ready yet (no session / not on the bus)"
    return f"{base}. {detail}" if detail else base


def role_skill(role: str | None) -> str | None:
    """The skill command line the role loads first, or None for a role with none."""
    return marker.ROLE_SKILLS.get(role or "")


def skill_prompt(agent_name: str, skill: str | None, *, bus: bool) -> str:
    """The first prompt a new agent receives.

    It names the role skill and, when the bus can carry an acknowledgement, says the
    one line to send back.
    """
    if skill:
        line = f"/skill:{skill}"
    else:
        line = "You are starting a new crew pane."
    if bus:
        if skill:
            return (
                f"{line} Load your role skill and reply over the agent bus with one line: "
                f"ready {agent_name}."
            )
        return f"{line} Reply over the agent bus with one line: ready {agent_name}."
    if skill:
        return f"{line} Load your role skill and wait for your first brief."
    return f"{line} Wait for your first brief."


def _plain_ack(line: str, agent: str, skill: str | None) -> bool:
    """True only for an explicit, structured acknowledgement line."""
    low = " ".join(line.lower().split())
    if not low or any(bad in low for bad in BAD_ACK_WORDS):
        return False
    cleaned = low.strip(" .!?;,:")
    if cleaned in ACK_WORDS:
        return True
    tokens = re.findall(r"[a-z0-9_-]+", low)
    if not tokens:
        return False
    agent_token = re.sub(r"[^a-z0-9_-]+", "", agent.lower())
    has_agent = bool(agent_token) and agent_token in tokens
    ack_words = set(ACK_WORDS)
    if has_agent and "ok" in tokens:
        ack_words.add("ok")
    if not any(token in ack_words for token in tokens):
        return False
    skill_slug = skill.lower() if skill else ""
    skill_ref = bool(skill_slug) and f"/skill:{skill_slug}" in low
    if has_agent:
        filler = {"from", "here", "is", "the", "agent", "this", "it"}
        rest = [
            token
            for token in tokens
            if token not in ack_words and token != agent_token and token not in filler
        ]
        return not rest
    if skill_ref and skill_slug:
        filler = {"from", "here", "is", "the", "agent", "skill", skill_slug}
        rest = [token for token in tokens if token not in ack_words and token not in filler]
        return not rest
    return False


def _json_ack(raw: str, agent: str, skill: str | None) -> bool:
    """Accept a clear structured ack object, not an arbitrary JSON line."""
    text = raw.strip()
    if not text.startswith("{"):
        return False
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict):
        return False
    identity = str(
        payload.get("from") or payload.get("agent") or payload.get("name") or ""
    ).strip()
    if identity and identity.lower() != agent.lower():
        return False
    for key in ("ack", "ready"):
        if payload.get(key) is True:
            return True
    for key in ("status", "type", "kind"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip().lower() in ACK_WORDS:
            return True
    for key in ("body", "text", "message", "content"):
        value = payload.get(key)
        if isinstance(value, str) and _plain_ack(value, agent, skill):
            return True
    return False


def ack_line(output: str, agent: str, skill: str | None = None) -> str | None:
    """Find an explicit one-line acknowledgement in the bus read output."""
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        if _json_ack(line, agent, skill) or _plain_ack(line, agent, skill):
            return line
    return None


def _seconds(value: float) -> str:
    return f"{value:g}s"


def _session_file(agent: AgentInfo, refreshed: AgentInfo | None) -> str | None:
    if refreshed is not None and refreshed.session_path:
        return refreshed.session_path
    return agent.session_path


def _refresh_agent(mux: Mux, name: str, fallback: AgentInfo) -> AgentInfo:
    try:
        found = next((item for item in mux.list_agents() if item.name == name), None)
    except MuxError:
        found = None
    return found or fallback


def wait_ready(
    mux: Mux,
    agent: AgentInfo,
    role: str | None,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    sleep=time.sleep,
) -> HandshakeResult:
    """Send the role skill line and prove the agent is ready for a brief.

    With a bus read command configured, the proof is the one-line acknowledgement
    that comes back on the bus. Without one, the proof is the session file
    appearing and the input box becoming readable.
    """
    skill = role_skill(role)
    timeout_s = max(0.0, float(timeout_s))
    deadline = time.monotonic() + timeout_s
    bus_mode = mux.bus_read_argv is not None

    if bus_mode:
        prompt = skill_prompt(agent.name, skill, bus=True)
        try:
            sent = mux.prompt(
                agent.name, prompt, timeout_s=max(0.5, min(timeout_s or 0.5, 15.0))
            )
        except MuxError as exc:
            return HandshakeResult(
                ready=False,
                mode="bus",
                skill=skill,
                why=f"the role skill prompt could not be sent: {exc}",
            )
        if not sent.ok:
            return HandshakeResult(
                ready=False,
                mode="bus",
                skill=skill,
                why=f"the role skill prompt could not be sent: {sent.error_text()}",
            )
        while True:
            remaining = deadline - time.monotonic()
            read_timeout = max(0.1, min(5.0, remaining if remaining > 0 else 0.1))
            try:
                result = mux.bus_read(agent.name, timeout_s=read_timeout)
            except MuxError as exc:
                return HandshakeResult(
                    ready=False,
                    mode="bus",
                    skill=skill,
                    skill_sent=True,
                    why=f"the agent bus could not be read: {exc}",
                )
            if result.ok:
                ack = ack_line(result.stdout, agent.name, skill)
                if ack is not None:
                    return HandshakeResult(
                        ready=True,
                        mode="bus",
                        skill=skill,
                        session_up=bool(
                            agent.session_path and Path(agent.session_path).is_file()
                        ),
                        skill_sent=True,
                        on_bus=True,
                        ack=ack,
                    )
            if time.monotonic() >= deadline:
                detail = result.error_text() if not result.ok else "no acknowledgement"
                return HandshakeResult(
                    ready=False,
                    mode="bus",
                    skill=skill,
                    skill_sent=True,
                    why=(
                        f"no acknowledgement came back on the agent bus within "
                        f"{_seconds(timeout_s)} ({detail})"
                    ),
                )
            sleep(min(POLL_S, max(0.01, deadline - time.monotonic())))

    # No bus read configured: the session file must appear and the input box must
    # be readable (the same guard dispatch uses before typing).
    session_up = False
    last_box_readable = False
    while True:
        session = agent.session_path
        if not (session and Path(session).is_file()):
            live = _refresh_agent(mux, agent.name, agent)
            session = _session_file(agent, live)
        if session and Path(session).is_file():
            session_up = True
        if session_up:
            box = mux.read_input(agent.name)
            last_box_readable = box is not None
            if last_box_readable:
                break
        if time.monotonic() >= deadline:
            if not session_up:
                why = f"no session file appeared within {_seconds(timeout_s)}"
            else:
                why = f"the input box could not be read within {_seconds(timeout_s)}"
            return HandshakeResult(
                ready=False,
                mode="session",
                skill=skill,
                session_up=session_up,
                why=why,
            )
        sleep(min(POLL_S, max(0.01, deadline - time.monotonic())))

    prompt = skill_prompt(agent.name, skill, bus=False)
    try:
        sent = mux.prompt(agent.name, prompt, timeout_s=max(0.5, min(timeout_s or 0.5, 15.0)))
    except MuxError as exc:
        return HandshakeResult(
            ready=False,
            mode="session",
            skill=skill,
            session_up=session_up,
            why=f"the role skill prompt could not be sent: {exc}",
        )
    if not sent.ok:
        return HandshakeResult(
            ready=False,
            mode="session",
            skill=skill,
            session_up=session_up,
            why=f"the role skill prompt could not be sent: {sent.error_text()}",
        )
    return HandshakeResult(
        ready=True,
        mode="session",
        skill=skill,
        session_up=session_up,
        skill_sent=True,
        on_bus=False,
    )
