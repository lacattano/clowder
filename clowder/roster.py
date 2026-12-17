"""The live roster, its idle capacity, and health flags.

The live roster is the multiplexer's agent list plus any live pane that list does not
know. After a herdr crash or restart its agent list can drop agents that are still
alive in panes; `herdr pane list` still shows those panes, so they are listed with
their pane id and folder instead of being hidden.

An idle agent is a named agent whose status is idle and that holds no open step, so
the front door can see who is free without being reminded. An agent is flagged when
it is working and has made no state or report change for longer than the configured
threshold, or when its pane text shows a lost provider connection or an error prompt.
"""

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from dataclasses import dataclass

from .errors import MuxError
from .mux import AgentInfo, Mux, PaneInfo
from .state import StateStore
from .timeutil import human_age, to_epoch

NO_LABEL = "(no agent label)"

# How many non-empty lines from the bottom of the visible pane are inspected. A pane
# keeps its scrollback above this, and an old error in scrollback is not its state.
PANE_TAIL_LINES = 20
ERROR_PROMPT_LINES = 8

# A label for each strong sign that the pane lost its provider or is sitting at an
# error prompt. The footer always names the provider, so a bare provider name is never
# a match; the word has to be with an error word on the same line.
PROBLEM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "connection error",
        re.compile(r"\bconnection (?:error|lost|reset|refused|closed|timed out)\b", re.I),
    ),
    (
        "network error",
        re.compile(
            r"\b(?:ECONNREFUSED|ECONNRESET|ETIMEDOUT|ENOTFOUND|EAI_AGAIN|"
            r"fetch failed|socket hang up)\b",
            re.I,
        ),
    ),
    (
        "provider disconnected",
        re.compile(
            r"\bopencode-go\b[^\r\n]{0,60}\b"
            r"(?:error|failed|unavailable|disconnected|not connected|offline)\b",
            re.I,
        ),
    ),
    (
        "provider error",
        re.compile(
            r"\b(?:provider|stream|api) (?:error|failed|unavailable|disconnected)\b", re.I
        ),
    ),
    (
        "remote-pi disconnected",
        re.compile(
            r"(?:\[remote-pi\]|remote-pi)[^\r\n]{0,140}\b"
            r"(?:offline|disconnected|disconnect|not connected|not running|lost|"
            r"error|failed)\b",
            re.I,
        ),
    ),
    ("reconnecting", re.compile(r"\breconnecting\b", re.I)),
)

ERROR_PROMPT = re.compile(r"^\s*(?:Error|ERROR)\s*:\s*\S")


@dataclass(frozen=True)
class RosterEntry:
    """One live agent or pane, as the multiplexer sees it now."""

    name: str | None
    pane_id: str | None = None
    cwd: str | None = None
    status: str | None = None
    workspace_id: str | None = None
    session_path: str | None = None
    focused: bool = False
    terminal_title: str | None = None
    detected_agent: str | None = None

    @property
    def labeled(self) -> bool:
        return self.name is not None

    @property
    def key(self) -> str:
        return self.name or self.pane_id or "?"

    @property
    def label(self) -> str:
        return self.name or NO_LABEL

    @property
    def status_label(self) -> str:
        if self.name is not None:
            return self.status or "unknown"
        detail = self.status if self.status and self.status != "unknown" else None
        if self.detected_agent and detail:
            return f"no agent label ({self.detected_agent}, {detail})"
        if detail:
            return f"no agent label ({detail})"
        if self.detected_agent:
            return f"no agent label ({self.detected_agent})"
        return "no agent label"


@dataclass(frozen=True)
class Roster:
    """The merged roster and any trouble reading the pane list."""

    entries: tuple[RosterEntry, ...]
    pane_error: str | None = None


def merge_roster(agents: Sequence[AgentInfo], panes: Sequence[PaneInfo]) -> list[RosterEntry]:
    """Named agents first, then live panes no agent record names.

    A pane is matched to an agent by pane id, never by terminal title or folder: a
    name is not guessed. An unmatched pane is kept as an unlabelled entry.
    """
    by_pane: dict[str, PaneInfo] = {}
    for candidate in panes:
        if candidate.pane_id and candidate.pane_id not in by_pane:
            by_pane[candidate.pane_id] = candidate

    entries: list[RosterEntry] = []
    seen_panes: set[str] = set()
    for agent in agents:
        pane = by_pane.get(agent.pane_id) if agent.pane_id else None
        if agent.pane_id:
            seen_panes.add(agent.pane_id)
        entries.append(
            RosterEntry(
                name=agent.name,
                pane_id=agent.pane_id or (pane.pane_id if pane else None),
                cwd=agent.cwd or (pane.cwd if pane else None),
                status=agent.status or (pane.status if pane else None),
                workspace_id=agent.workspace_id or (pane.workspace_id if pane else None),
                session_path=agent.session_path or (pane.session_path if pane else None),
                focused=agent.focused or (pane.focused if pane else False),
                terminal_title=pane.terminal_title if pane else None,
            )
        )
    for orphan in by_pane.values():
        if not orphan.pane_id or orphan.pane_id in seen_panes:
            continue
        entries.append(
            RosterEntry(
                name=None,
                pane_id=orphan.pane_id,
                cwd=orphan.cwd,
                status=orphan.status,
                workspace_id=orphan.workspace_id,
                session_path=orphan.session_path,
                focused=orphan.focused,
                terminal_title=orphan.terminal_title,
                detected_agent=orphan.agent_kind,
            )
        )
    return entries


def collect(mux: Mux, timeout_s: float = 15.0) -> Roster:
    """Read the agent list and the pane list, and merge them.

    The agent list is required: if it cannot be read, the roster is unknown. The pane
    list is best effort: a multiplexer that cannot answer it still leaves the named
    agents listed, with the pane-list error carried beside them.
    """
    agents = mux.list_agents(timeout_s)
    try:
        panes = mux.list_panes(timeout_s)
        pane_error = None
    except MuxError as exc:
        panes = []
        pane_error = str(exc)
    return Roster(entries=tuple(merge_roster(agents, panes)), pane_error=pane_error)


def re_register_help(entry: RosterEntry) -> str | None:
    """How to give an unlabelled pane a name, without guessing one."""
    if entry.labeled or not entry.pane_id:
        return None
    pane = entry.pane_id
    return (
        f"give it a name: `herdr agent rename {pane} <name>` if herdr detects the agent, "
        f"or `herdr agent start <name> --kind pi --pane {pane}` if the pane is at a "
        "shell prompt. The name is not guessed from the folder or the window title."
    )


def _record_epochs(record: object) -> list[float]:
    to_dict = getattr(record, "to_dict", None)
    if not callable(to_dict):
        return []
    data = to_dict()
    moments: list[float] = []
    if not isinstance(data, dict):
        return moments
    for key, value in data.items():
        if key != "created_at" and not key.endswith("_at"):
            continue
        epoch = to_epoch(value)
        if epoch is not None:
            moments.append(epoch)
    return moments


def last_activity(store: StateStore, name: str) -> float | None:
    """The newest state or report moment recorded for one agent, as epoch seconds.

    Every timestamp on a task sent to the agent and on a job it writes or reviews
    counts. None means the record holds no moment for that agent at all.
    """
    latest: float | None = None
    for task in store.all():
        if task.agent != name:
            continue
        for epoch in _record_epochs(task):
            if latest is None or epoch > latest:
                latest = epoch
    for job in store.all_jobs():
        if job.agent != name and job.reviewer != name:
            continue
        for epoch in _record_epochs(job):
            if latest is None or epoch > latest:
                latest = epoch
    return latest


def open_steps(store: StateStore, name: str) -> list[str]:
    """The ids of open steps dispatched to one agent."""
    return [task.id for task in store.all() if task.agent == name and task.is_open]


def is_idle(entry: RosterEntry, store: StateStore) -> bool:
    """A named agent that is free and holds no open step: capacity waiting for work.

    herdr reports a finished agent as `done`, while a resting agent is `idle`; both
    are free for more work. `working` and `blocked` are not.
    """
    if not entry.labeled or not entry.name:
        return False
    if (entry.status or "").lower() not in ("idle", "done"):
        return False
    return not open_steps(store, entry.name)


def pane_problem(text: str | None) -> str | None:
    """A short label for a lost connection or error prompt in the pane, or None."""
    if not text:
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    tail = "\n".join(lines[-PANE_TAIL_LINES:])
    for label, pattern in PROBLEM_PATTERNS:
        if pattern.search(tail):
            return label
    for line in lines[-ERROR_PROMPT_LINES:]:
        if ERROR_PROMPT.match(line):
            return "error prompt"
    return None


def flags_for(
    entry: RosterEntry,
    store: StateStore,
    *,
    quiet_seconds: float,
    now_epoch: float | None = None,
    pane_text: str | None = None,
) -> list[str]:
    """Why a live agent needs its pane checked, one short line per reason.

    `quiet_seconds` is the configured threshold; zero disables the quiet check. A
    working agent is quiet when its newest state or report moment is at least that
    old. A pane with a lost provider connection or error prompt is flagged whatever
    its status says.
    """
    flags: list[str] = []
    problem = pane_problem(pane_text)
    if problem is not None:
        flags.append(f"pane shows a lost connection ({problem}) - check the pane")
    if entry.name and (entry.status or "").lower() == "working" and quiet_seconds > 0:
        latest = last_activity(store, entry.name)
        if latest is not None:
            now = time.time() if now_epoch is None else now_epoch
            quiet = now - latest
            if quiet >= quiet_seconds:
                flags.append(f"working, quiet for {human_age(quiet)} - check the pane")
    return flags
