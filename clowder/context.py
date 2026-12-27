"""Context cleanup: when to compact, and the one safe way to do it.

A long-lived Pi session sends its whole context on every turn, so a session that
grows to hundreds of thousands of tokens costs money on every exchange. Pi's own
auto-compaction waits for its context window to fill; this module cleans up at a
boundary instead, while the work is idle and settled.

The rules are narrow on purpose:

- Only at a safe boundary. A step that is still open, an uncommitted worktree, or
  an unreadable state means wait. The front door has no job boundary; its settled
  exchange is the boundary.
- Only when the session is large enough that the boundary is worth the summary
  call. The threshold is tunable; it never forces a compaction mid-task.
- The Pi extension reads the live context size with ctx.getContextUsage(); when
  that is absent, the session JSONL is read and the last assistant usage (or an
  estimate after compaction) is the fallback.

Files this module writes beside the state file:

    context/<session-id>.usage.json    latest getContextUsage reading (extension)
    context/<session-id>.compact.json  last compaction outcome (extension or CLI)
    context/notices.jsonl              one-line events for the roster and board
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from . import audit, gitcmd
from .config import Config
from .mux import AgentInfo, Mux
from .sessions import iter_records, read_model
from .state import StateStore
from .timeutil import now_iso

CONTEXT_DIR_NAME = "context"
USAGE_SUFFIX = ".usage.json"
COMPACT_SUFFIX = ".compact.json"
NOTICES_NAME = "notices.jsonl"

# `/compact` must arrive as keys: a slash command sent through `agent prompt` is
# a message, not a command. Built one char at a time the same way `agent reset`
# sends `/new`.
COMPACT_KEYS = ("/", "c", "o", "m", "p", "a", "c", "t", "enter")
NEW_SESSION_KEYS = ("/", "n", "e", "w", "enter")

MODEL_RESTORE_WAIT = 5.0


@dataclass
class ContextUsage:
    """One answer to "how large is this session's context?"."""

    tokens: int | None = None
    source: str = "none"
    context_window: int | None = None
    percent: float | None = None
    detail: str | None = None


@dataclass
class CompactOutcome:
    """What `clowder agent compact` (or the dispatch pre-check) accomplished."""

    name: str
    ok: bool
    action: str  # compacted, reset, failed, skipped
    message: str
    tokens_before: int | None = None
    tokens_after: int | None = None
    usage_source: str | None = None
    error: str | None = None
    reset: bool = False
    model_before: str | None = None
    model_after: str | None = None
    model_restored: bool | None = None
    session_before: str | None = None
    session_after: str | None = None


def outcome_dict(outcome: CompactOutcome) -> dict[str, object]:
    """The JSON shape `clowder agent compact --json` returns."""
    return {
        "agent": outcome.name,
        "ok": outcome.ok,
        "action": outcome.action,
        "message": outcome.message,
        "compacted": outcome.action == "compacted",
        "reset": outcome.reset,
        "tokens_before": outcome.tokens_before,
        "tokens_after": outcome.tokens_after,
        "usage_source": outcome.usage_source,
        "error": outcome.error,
        "model_before": outcome.model_before,
        "model_after": outcome.model_after,
        "model_restored": outcome.model_restored,
        "session_before": outcome.session_before,
        "session_after": outcome.session_after,
    }


# -- paths -----------------------------------------------------------------


def context_dir(state_path: str | Path) -> Path:
    """Where context sidecars live: beside the state file, or an override."""
    override = os.environ.get("CLOWDER_CONTEXT_DIR")
    if override:
        return Path(override).expanduser()
    return Path(state_path).parent / CONTEXT_DIR_NAME


def _same_path(left: str | Path | None, right: str | Path | None) -> bool:
    if not left or not right:
        return False
    return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(
        os.path.abspath(str(right))
    )


def session_id(path: str | Path | None) -> str | None:
    """The session id from the JSONL header, or the file's stem as a fallback."""
    if not path:
        return None
    for record in iter_records(path):
        if record.get("type") == "session":
            value = record.get("id")
            if isinstance(value, str) and value.strip():
                return value.strip()
            break
    name = Path(str(path)).stem
    return name or None


def _sidecar(state_path: str | Path, session_path: str | Path, suffix: str) -> Path | None:
    sid = session_id(session_path)
    if not sid:
        return None
    return context_dir(state_path) / f"{sid}{suffix}"


def _read_json(path: Path | None) -> dict[str, object] | None:
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return None


def format_tokens(tokens: int | None) -> str:
    """A short token count for one-line notices."""
    if tokens is None:
        return "unknown"
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M"
    if tokens >= 1000:
        return f"{tokens / 1000:.0f}k"
    return str(tokens)


# -- context size ----------------------------------------------------------


def _usage_tokens(usage: object) -> int:
    if not isinstance(usage, dict):
        return 0
    total = _int_or_none(usage.get("totalTokens")) or 0
    if total > 0:
        return total
    parts = sum(
        _int_or_none(usage.get(key)) or 0
        for key in ("input", "output", "cacheRead", "cacheWrite")
    )
    return parts


def _message_estimate(record: dict[str, object]) -> int:
    """Rough token estimate for one record, using the same 4 chars/token split."""
    kind = record.get("type")
    chars = 0
    if kind == "message":
        message = record.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            chars += len(json.dumps(content, ensure_ascii=False)) if content is not None else 0
            tool_calls = message.get("toolCalls")
            if tool_calls is not None:
                chars += len(json.dumps(tool_calls, ensure_ascii=False))
    elif kind in ("custom_message", "branch_summary"):
        content = record.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif content is not None:
            chars += len(json.dumps(content, ensure_ascii=False))
        summary = record.get("summary")
        if isinstance(summary, str):
            chars += len(summary)
    return max(0, (chars + 3) // 4)


def _assistant_usage(record: dict[str, object]) -> int:
    if record.get("type") != "message":
        return 0
    message = record["message"] if isinstance(record.get("message"), dict) else None
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return 0
    if message.get("stopReason") in ("aborted", "error"):
        return 0
    return _usage_tokens(message.get("usage"))


def read_session_context(path: str | Path | None) -> ContextUsage:
    """Read context size from a Pi session JSONL file.

    The last valid assistant usage after the latest compaction is the accurate
    value. Right after compaction there is no such turn yet, so the projection is
    estimated from the summary and kept messages; that answer is labelled as an
    estimate. An unreadable or empty file yields an unknown reading, never zero.
    """
    if not path or not Path(str(path)).is_file():
        return ContextUsage(None, "session-jsonl", detail="session file is not readable")
    records = list(iter_records(path))
    if not records:
        return ContextUsage(None, "session-jsonl", detail="session file is empty")

    last_compaction = -1
    for index, record in enumerate(records):
        if record.get("type") == "compaction":
            last_compaction = index

    if last_compaction >= 0:
        for record in reversed(records[last_compaction + 1 :]):
            tokens = _assistant_usage(record)
            if tokens > 0:
                return ContextUsage(tokens, "session-jsonl")

    # No valid assistant usage after the latest compaction.
    if last_compaction >= 0:
        compact = records[last_compaction]
        summary = compact.get("summary")
        chars = len(summary) if isinstance(summary, str) else 0
        system = compact.get("systemMessage")
        if system is not None:
            chars += len(json.dumps(system, ensure_ascii=False))
        tokens = max(0, (chars + 3) // 4)
        first_kept = compact.get("firstKeptEntryId")
        kept_from = None
        if isinstance(first_kept, str):
            for index, record in enumerate(records[:last_compaction]):
                if record.get("id") == first_kept:
                    kept_from = index
                    break
        if kept_from is not None:
            for record in records[kept_from:]:
                if record.get("type") == "compaction":
                    continue
                tokens += _message_estimate(record)
        for record in records[last_compaction + 1 :]:
            tokens += _message_estimate(record)
        return ContextUsage(tokens, "session-jsonl-estimated")

    for record in reversed(records):
        tokens = _assistant_usage(record)
        if tokens > 0:
            return ContextUsage(tokens, "session-jsonl")

    estimate = sum(_message_estimate(record) for record in records)
    return ContextUsage(estimate, "session-jsonl-estimated")


def read_usage_sidecar(state_path: str | Path, session_path: str | Path) -> ContextUsage | None:
    """The extension's last ctx.getContextUsage() reading, if it is for this session."""
    path = _sidecar(state_path, session_path, USAGE_SUFFIX)
    data = _read_json(path)
    if data is None:
        return None
    recorded_file = data.get("session_file")
    if recorded_file and not _same_path(str(recorded_file), session_path):
        return None
    tokens = _int_or_none(data.get("tokens"))
    window = _int_or_none(data.get("context_window"))
    percent_raw = data.get("percent")
    percent = (
        float(percent_raw)
        if isinstance(percent_raw, (int, float)) and not isinstance(percent_raw, bool)
        else None
    )
    return ContextUsage(tokens, "extension", window, percent)


def read_context_usage(state_path: str | Path, session_path: str | Path | None) -> ContextUsage:
    """Prefer the live extension reading; fall back to the session JSONL.

    A sidecar with tokens null (right after compaction, before the next model
    response) is not used as a value; the JSONL estimate answers instead.
    """
    if not session_path:
        return ContextUsage(None, "none", detail="no session file recorded")
    sidecar = read_usage_sidecar(state_path, session_path)
    if sidecar is not None and sidecar.tokens is not None:
        return sidecar
    fallback = read_session_context(session_path)
    if sidecar is not None and fallback.tokens is None:
        fallback.source = sidecar.source
    return fallback


def read_compact_result(
    state_path: str | Path, session_path: str | Path
) -> dict[str, object] | None:
    path = _sidecar(state_path, session_path, COMPACT_SUFFIX)
    data = _read_json(path)
    if data is None:
        return None
    recorded_file = data.get("session_file")
    if recorded_file and not _same_path(str(recorded_file), session_path):
        return None
    return data


# -- notices ---------------------------------------------------------------


def notices_path(state_path: str | Path) -> Path:
    return context_dir(state_path) / NOTICES_NAME


def write_notice(
    state_path: str | Path,
    agent: str,
    action: str,
    text: str,
    *,
    before: int | None = None,
    after: int | None = None,
    trigger: str | None = None,
    at: str | None = None,
) -> None:
    """Append one plain line about a context action, for roster and board."""
    path = notices_path(state_path)
    record: dict[str, object] = {
        "at": at or now_iso(),
        "agent": agent,
        "action": action,
        "text": " ".join(text.split()),
    }
    if before is not None:
        record["before"] = before
    if after is not None:
        record["after"] = after
    if trigger is not None:
        record["trigger"] = trigger
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    except OSError:
        # A notice is a nicety, not part of the action. The compaction or reset
        # already happened; an unwritable notice must not rewrite that fact.
        return


def latest_notices(state_path: str | Path) -> dict[str, dict[str, object]]:
    """The newest notice per agent, read from the one append-only file."""
    path = notices_path(state_path)
    latest: dict[str, dict[str, object]] = {}
    if not path.is_file():
        return latest
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return latest
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        agent = record.get("agent")
        if isinstance(agent, str) and agent:
            latest[agent] = record
    return latest


def notice_text(notice: dict[str, object] | None) -> str | None:
    if not isinstance(notice, dict):
        return None
    text = notice.get("text")
    return str(text) if isinstance(text, str) and text else None


# -- safety ----------------------------------------------------------------


def _open_step(store: StateStore, name: str) -> str | None:
    for task in store.all():
        if task.agent == name and task.is_open:
            return f"{task.id} is open ({task.question[:60]})"
    return None


def _worktree_problem(cwd: str | None) -> str | None:
    if not cwd:
        return "the agent's folder is not recorded"
    if not Path(cwd).is_dir():
        return f"the agent's folder does not exist: {cwd}"
    if not gitcmd.is_repo(cwd):
        return f"the agent's folder is not a git worktree: {cwd}"
    status = gitcmd.try_git(
        cwd, "status", "--porcelain", "--", ":(exclude).pi/remote-pi/config.json"
    )
    if status is None:
        return f"cannot confirm the worktree is clean: git status failed in {cwd}"
    entries = [line for line in status.splitlines() if line.strip()]
    if entries:
        shown = ", ".join(entry.split(maxsplit=1)[-1] for entry in entries[:3])
        more = ", and more" if len(entries) > 3 else ""
        return f"uncommitted work in {cwd}: {shown}{more}"
    return None


def safe_boundary(
    config: Config,
    store: StateStore,
    mux: Mux,
    name: str,
    agent: AgentInfo | None = None,
    *,
    settled: bool = False,
) -> tuple[bool, str]:
    """Can this agent's context be compacted without touching live work?

    `settled` means the Pi extension already confirmed the pane is idle with no
    queued prompt and no run in progress, so the multiplexer's asynchronously
    updated status is not required to have caught up yet. A manual command leaves
    it False and checks the live status too.
    """
    if agent is None:
        agent = mux.find_agent(name)
    if agent is None:
        return False, f"no live agent named {name!r}"
    if not settled:
        status = (agent.status or "").lower()
        if status not in ("idle", "done"):
            return (
                False,
                f"{name} is {agent.status or 'not idle'}, so it is not at an idle boundary",
            )
    open_step = _open_step(store, name)
    if open_step is not None:
        return False, f"{name} has an open step: {open_step}"
    front_door = bool(config.front_door_name) and name == config.front_door_name
    if front_door:
        # The front door's main checkout is the owner's own working tree. Its
        # boundary is the settled exchange, not a clean git tree.
        return True, "the front door is idle and holds no open step"
    problem = _worktree_problem(agent.cwd)
    if problem is not None:
        return False, problem
    return True, "no open step and a clean worktree"


def _input_problem(config: Config, mux: Mux, name: str) -> str | None:
    """Text in the pane's editor would merge with typed keys; wait or refuse."""
    deadline = time.monotonic() + max(0.0, config.dispatch_input_wait)
    while True:
        line = mux.read_input(name)
        if line is None:
            return f"cannot read {name}'s input box, so typing a slash command could collide"
        if not line.strip():
            return None
        if time.monotonic() >= deadline:
            return f"{name}'s input box is not empty: {line.strip()[:60]!r}"
        time.sleep(min(0.25, max(0.05, deadline - time.monotonic())))


# -- whoami ----------------------------------------------------------------


def resolve_agent(
    mux: Mux,
    *,
    pane_id: str | None = None,
    session_file: str | None = None,
) -> AgentInfo | None:
    """Find the live agent by pane id first, then by its Pi session file."""
    pane = (pane_id or os.environ.get("HERDR_PANE_ID") or "").strip()
    if pane:
        try:
            for agent in mux.list_agents():
                if agent.pane_id and agent.pane_id == pane:
                    return agent
        except Exception:  # noqa: BLE001 - a roster read is best effort for whoami
            return None
    wanted = (session_file or os.environ.get("PI_SESSION_FILE") or "").strip()
    if not wanted:
        return None
    try:
        for agent in mux.list_agents():
            if _same_path(agent.session_path, wanted):
                return agent
    except Exception:  # noqa: BLE001
        return None
    return None


def whoami_report(
    config: Config,
    store: StateStore,
    mux: Mux,
    *,
    pane_id: str | None = None,
    session_file: str | None = None,
    settled: bool = False,
) -> dict[str, object]:
    """The policy the Pi extension needs for this pane, without any compaction."""
    agent = resolve_agent(mux, pane_id=pane_id, session_file=session_file)
    enabled = config.context_enabled
    known = agent is not None
    name = agent.name if agent else None
    front_door = bool(name and config.front_door_name and name == config.front_door_name)
    threshold = (
        config.front_door_context_threshold if front_door else config.context_threshold_tokens
    )
    if not known:
        safe, reason = False, "no live agent matches this pane or session"
    elif not enabled:
        safe, reason = False, "context cleanup is switched off in the config"
    else:
        safe, reason = safe_boundary(config, store, mux, name or "", agent, settled=settled)
    return {
        "known": known,
        "agent": name,
        "pane_id": agent.pane_id if agent else (pane_id or os.environ.get("HERDR_PANE_ID")),
        "role": "front_door" if front_door else ("worker" if known else None),
        "front_door": front_door,
        "enabled": enabled,
        "threshold_tokens": threshold,
        "safe": safe,
        "reason": reason,
        "session_file": agent.session_path if agent else session_file,
        "cwd": agent.cwd if agent else None,
        "state_path": str(store.path),
        "context_dir": str(context_dir(store.path)),
    }


# -- performing a compaction -----------------------------------------------


def _wait_for_session_change(
    mux: Mux, name: str, before: str | None, timeout_s: float
) -> str | None:
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        agent = mux.find_agent(name)
        after = agent.session_path if agent is not None else None
        if after and after != before:
            return after
        if time.monotonic() >= deadline:
            return None
        time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))


def _compaction_count(path: str | None) -> int:
    if not path:
        return 0
    return sum(1 for record in iter_records(path) if record.get("type") == "compaction")


def _latest_compaction(path: str | None) -> dict[str, object] | None:
    if not path:
        return None
    latest: dict[str, object] | None = None
    for record in iter_records(path):
        if record.get("type") == "compaction":
            latest = record
    return latest


def _wait_for_compaction(
    config: Config,
    store: StateStore,
    mux: Mux,
    agent: AgentInfo,
    *,
    timeout_s: float,
    count_before: int,
    sidecar_before: str | None,
) -> tuple[bool, dict[str, object]]:
    """Wait until a new compaction record or extension result appears."""
    name = agent.name
    session_before = agent.session_path
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        live = mux.find_agent(name)
        session_now = live.session_path if live is not None else session_before
        if session_now:
            result = read_compact_result(store.path, session_now)
            signature = json.dumps(result, sort_keys=True) if result is not None else None
            if result is not None and signature != sidecar_before:
                action = str(result.get("action") or "")
                if action == "failed":
                    error = result.get("error")
                    return True, {
                        "ok": False,
                        "confirmed": True,
                        "error": str(error) if error else "compaction failed",
                        "session_file": session_now,
                    }
                if action == "compacted":
                    return True, {
                        "ok": True,
                        "session_file": session_now,
                        "tokens_before": _int_or_none(result.get("tokens_before")),
                        "tokens_after": _int_or_none(result.get("tokens_after")),
                        "source": "extension",
                    }
            if _compaction_count(session_now) > count_before:
                record = _latest_compaction(session_now)
                return True, {
                    "ok": True,
                    "session_file": session_now,
                    "tokens_before": _int_or_none(record.get("tokensBefore"))
                    if record
                    else None,
                    "tokens_after": None,
                    "source": "session-jsonl",
                }
        if time.monotonic() >= deadline:
            return False, {
                "ok": False,
                "confirmed": False,
                "error": f"did not finish within {timeout_s:g}s",
            }
        time.sleep(min(0.2, max(0.05, deadline - time.monotonic())))


def _typed_command(text: str) -> list[str]:
    """Turn a slash command line into the key sequence send-keys expects."""
    keys: list[str] = []
    for char in text.strip():
        keys.append("space" if char == " " else char)
    keys.append("enter")
    return keys


def _restore_model(mux: Mux, name: str, session_file: str, before_model) -> None:
    """Best effort: type `/model` and `/thinking` for the model the pane had."""
    if before_model is None or not before_model.provider or not before_model.model:
        return
    target = f"{before_model.provider}/{before_model.model}"
    current = read_model(session_file)
    if (
        current is None
        or current.provider != before_model.provider
        or current.model != before_model.model
    ):
        result = mux.send_keys(name, _typed_command(f"/model {target}"))
        if not result.ok:
            return
        _wait_for_model(mux, name, session_file, before_model.provider, before_model.model)
    if before_model.thinking:
        current = read_model(session_file)
        if current is None or current.thinking != before_model.thinking:
            result = mux.send_keys(name, _typed_command(f"/thinking {before_model.thinking}"))
            if not result.ok:
                return
            _wait_for_thinking(mux, name, session_file, before_model.thinking)


def _wait_for_model(mux: Mux, name: str, session_file: str, provider: str, model: str) -> None:
    deadline = time.monotonic() + MODEL_RESTORE_WAIT
    while True:
        current = read_model(session_file)
        if current is not None and current.provider == provider and current.model == model:
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.1)


def _wait_for_thinking(mux: Mux, name: str, session_file: str, thinking: str) -> None:
    deadline = time.monotonic() + MODEL_RESTORE_WAIT
    while True:
        current = read_model(session_file)
        if current is not None and current.thinking == thinking:
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.1)


def _reset_after_failure(
    config: Config,
    store: StateStore,
    mux: Mux,
    agent: AgentInfo,
    *,
    timeout_s: float,
    compaction_error: str,
) -> CompactOutcome:
    name = agent.name
    session_before = agent.session_path
    model_before = read_model(session_before) if session_before else None
    model_before_label = model_before.label if model_before else "unknown"
    result = mux.send_keys(name, list(NEW_SESSION_KEYS))
    if not result.ok:
        message = (
            f"{name}: compaction failed ({compaction_error}); reset could not be typed: "
            f"{result.error_text()}"
        )
        return CompactOutcome(
            name,
            False,
            "failed",
            message,
            error=compaction_error,
            session_before=session_before,
            model_before=model_before_label,
        )
    session_after = _wait_for_session_change(mux, name, session_before, max(5.0, timeout_s))
    if session_after is None:
        message = (
            f"{name}: compaction failed ({compaction_error}); reset did not change the "
            "session, so it is unchanged"
        )
        return CompactOutcome(
            name,
            False,
            "failed",
            message,
            error=compaction_error,
            session_before=session_before,
            model_before=model_before_label,
        )
    if model_before is not None:
        _restore_model(mux, name, session_after, model_before)
    model_after = read_model(session_after)
    model_after_label = model_after.label if model_after else "unknown"
    restored = bool(
        model_before
        and model_after
        and model_after.provider == model_before.provider
        and model_after.model == model_before.model
        and (not model_before.thinking or model_after.thinking == model_before.thinking)
    )
    store.set_agent_record(
        name,
        {
            "name": name,
            "pane_id": agent.pane_id,
            "cwd": agent.cwd,
            "session_file": session_after,
            "role": None,
            "skill": None,
            "ready": False,
            "ready_mode": None,
            "ready_reason": "the session was reset after a failed compaction",
            "ack": None,
            "at": now_iso(),
        },
    )
    store.save()
    audit.append_audit(
        store.path,
        {
            "at": now_iso(),
            "by": (config.front_door_name or "unknown").strip(),
            "action": "agent-compact-reset",
            "agent": name,
            "session_before": session_before,
            "session_after": session_after,
            "model_before": model_before_label,
            "model_after": model_after_label,
            "model_restored": restored,
            "error": compaction_error,
        },
    )
    if restored:
        model_line = f"model restored ({model_after_label})"
    else:
        model_line = f"model is {model_after_label}, was {model_before_label}"
    text = f"context reset after compaction failed ({compaction_error}); {model_line}"
    write_notice(
        store.path,
        name,
        "reset",
        text,
        trigger="manual",
    )
    return CompactOutcome(
        name,
        True,
        "reset",
        f"{name}: compaction failed ({compaction_error}); reset to a fresh session; "
        f"{model_line}",
        error=compaction_error,
        reset=True,
        model_before=model_before_label,
        model_after=model_after_label,
        model_restored=restored,
        session_before=session_before,
        session_after=session_after,
    )


def compact_agent(
    config: Config,
    store: StateStore,
    mux: Mux,
    agent: AgentInfo,
    *,
    timeout_s: float | None = None,
    allow_reset: bool = True,
    trigger: str = "manual",
) -> CompactOutcome:
    """Compact one idle agent's context, with a reset fallback when allowed.

    The caller still has to decide whether a compaction failure may wipe a
    session: automatic boundaries pass allow_reset=False and leave the session
    untouched; the manual command passes True and falls back only after the
    boundary is confirmed again.
    """
    name = agent.name
    timeout = config.context_timeout_seconds if timeout_s is None else timeout_s
    safe, reason = safe_boundary(config, store, mux, name, agent)
    if not safe:
        return CompactOutcome(
            name, False, "skipped", f"{name}: not compacted: {reason}", error=reason
        )
    dirty = _input_problem(config, mux, name)
    if dirty is not None:
        return CompactOutcome(
            name, False, "skipped", f"{name}: not compacted: {dirty}", error=dirty
        )

    session_before = agent.session_path
    before = read_context_usage(store.path, session_before)
    tokens_before = before.tokens
    count_before = _compaction_count(session_before)
    existing_result = (
        read_compact_result(store.path, session_before) if session_before else None
    )
    sidecar_before = (
        json.dumps(existing_result, sort_keys=True) if existing_result is not None else None
    )

    sent = mux.send_keys(name, list(COMPACT_KEYS))
    if not sent.ok:
        message = f"{name}: could not type /compact into the pane: {sent.error_text()}"
        return CompactOutcome(
            name,
            False,
            "failed",
            message,
            tokens_before=tokens_before,
            usage_source=before.source,
            error=message,
            session_before=session_before,
        )

    done, info = _wait_for_compaction(
        config,
        store,
        mux,
        agent,
        timeout_s=timeout,
        count_before=count_before,
        sidecar_before=sidecar_before,
    )
    if done and info.get("ok"):
        session_after = str(info.get("session_file") or session_before or "")
        reported_before = tokens_before
        if reported_before is None:
            reported_before = _int_or_none(info.get("tokens_before"))
        tokens_after = _int_or_none(info.get("tokens_after"))
        source = str(info.get("source") or "session-jsonl")
        if tokens_after is None and session_after:
            tokens_after = read_session_context(session_after).tokens
        text = (
            f"context compacted: {format_tokens(reported_before)} -> "
            f"{format_tokens(tokens_after)} tokens"
        )
        write_notice(
            store.path,
            name,
            "compacted",
            text,
            before=reported_before,
            after=tokens_after,
            trigger=trigger,
        )
        audit.append_audit(
            store.path,
            {
                "at": now_iso(),
                "by": (config.front_door_name or "unknown").strip(),
                "action": "agent-compact",
                "agent": name,
                "tokens_before": reported_before,
                "tokens_after": tokens_after,
                "source": source,
                "trigger": trigger,
            },
        )
        return CompactOutcome(
            name,
            True,
            "compacted",
            f"{name} compacted: {format_tokens(reported_before)} -> "
            f"{format_tokens(tokens_after)} tokens ({source})",
            tokens_before=reported_before,
            tokens_after=tokens_after,
            usage_source=source,
            session_before=session_before,
            session_after=session_after,
        )

    error = str(info.get("error") or "compaction failed")
    confirmed_failure = bool(info.get("confirmed"))
    benign = any(
        phrase in error.lower()
        for phrase in ("nothing to compact", "already compacted", "cancelled", "aborted")
    )
    if allow_reset and confirmed_failure and not benign:
        still_safe, why = safe_boundary(config, store, mux, name)
        if still_safe:
            dirty = _input_problem(config, mux, name)
            if dirty is None:
                return _reset_after_failure(
                    config, store, mux, agent, timeout_s=timeout, compaction_error=error
                )
            why = dirty
        text = f"context compaction failed ({error}); left untouched: {why}"
        write_notice(store.path, name, "failed", text, trigger=trigger)
        return CompactOutcome(
            name,
            False,
            "failed",
            f"{name}: compaction failed ({error}); not reset: {why}",
            tokens_before=tokens_before,
            usage_source=before.source,
            error=error,
            session_before=session_before,
        )
    if not confirmed_failure:
        error = f"{error}; the outcome is unconfirmed, so the session was left untouched"
    text = f"context compaction failed ({error}); session left untouched"
    write_notice(store.path, name, "failed", text, trigger=trigger)
    return CompactOutcome(
        name,
        False,
        "failed",
        f"{name}: compaction failed ({error}); session left untouched",
        tokens_before=tokens_before,
        usage_source=before.source,
        error=error,
        session_before=session_before,
    )


def maybe_compact_before_dispatch(
    config: Config,
    store: StateStore,
    mux: Mux,
    name: str,
    agent: AgentInfo,
) -> CompactOutcome | None:
    """Compact a large idle agent just before it picks up new work.

    Never fails a dispatch: a compaction that cannot run or fails leaves the
    session untouched and the dispatch continues. A new dispatch is the most
    natural boundary there is, but only when the session is already safe and
    large enough to be worth it.
    """
    if not config.context_enabled:
        return None
    if config.front_door_name and name == config.front_door_name:
        return None
    if (agent.status or "").lower() not in ("idle", "done"):
        return None
    usage = read_context_usage(store.path, agent.session_path)
    if usage.tokens is None or usage.tokens < config.context_threshold_tokens:
        return None
    safe, _ = safe_boundary(config, store, mux, name, agent, settled=True)
    if not safe:
        return None
    return compact_agent(
        config,
        store,
        mux,
        agent,
        timeout_s=config.context_timeout_seconds,
        allow_reset=False,
        trigger="dispatch",
    )
