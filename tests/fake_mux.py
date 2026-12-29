"""A stand-in multiplexer.

Mimics only what clowder reads, and only the commands it runs:

    agent list
    agent prompt <target> <text>
    agent send-keys <target> <key>...
    agent read <target> --source visible ...
    agent wait <target> [--until <state>] ...
    agent start <name> --kind <kind> --pane <id> [-- <arg>...]
    pane list
    pane read <pane_id> [...]
    bus peers
    bus send <target> <text>
    pane split --current --cwd <path> ...
    pane move <pane_id> [--workspace <id>] --new-tab
    pane close <pane_id>
    pane run <pane_id> <command>
    pane wait-output [--match <text>|--regex <pattern>] <pane_id>
    pane process-info --pane <pane_id>

Without CLOWDER_FAKE_STATE the fake is stateless: `agent list` reports one agent
built from the environment, and the creating commands fail. With a state file it
behaves like the real thing, so a created agent appears on the next list.

    CLOWDER_FAKE_SESSION      session file for the stateless agent
    CLOWDER_FAKE_AGENT        stateless agent name (default: maker)
    CLOWDER_FAKE_CWD          stateless agent directory (default: cwd)
    CLOWDER_FAKE_STATUS       agent status (default: idle)
    CLOWDER_FAKE_WORKSPACE    stateless agent workspace id (default: empty)
    CLOWDER_FAKE_STATE        json file holding agents and panes
    CLOWDER_FAKE_SESSION_DIR  where a created agent's session file is recorded
    CLOWDER_FAKE_LIST_FAIL    "1" makes the agent list fail
    CLOWDER_FAKE_PROMPT_FAIL  "1" makes prompt submission fail
    CLOWDER_FAKE_PROMPT_STALLED  "1" makes a --wait prompt return agent_prompt_stalled
    CLOWDER_FAKE_PROMPT_TYPES_ONLY  "1" makes prompt type into the editor but not submit
    CLOWDER_FAKE_PROMPT_DELAY  seconds a prompt takes before it answers, so a
                              slow send can be made to overlap a fast one
    CLOWDER_FAKE_START_FAIL   "1" makes agent start fail
    CLOWDER_FAKE_START_BUSY   how many starts refuse with "not an available
                              shell" before one lands; "always" never clears
    CLOWDER_FAKE_START_DELAY  seconds a start takes before it answers, so a slow
                              start can be made to outlast a small budget
    CLOWDER_FAKE_LOG          append the received argv, one JSON line per call
    CLOWDER_FAKE_RESET_FAIL   "1" makes `/new` keys leave the session unchanged
    CLOWDER_FAKE_RESET_PROVIDER / _MODEL / _THINKING  the model a reset lands on
    CLOWDER_FAKE_COMPACT_FAIL  "1" makes `/compact` keys write a failure sidecar
                              instead of appending a compaction record
    CLOWDER_FAKE_INPUT        the text left in the agent's input box (default empty)
    CLOWDER_FAKE_INPUT_FAIL   "1" makes `agent read` fail, so the box cannot be read
    CLOWDER_FAKE_BUS          "joined" makes the bus answer peers, send and read; else it is off
    CLOWDER_FAKE_BUS_SEND_FAIL  "1" makes a joined bus refuse the send
    CLOWDER_FAKE_NO_ACK       "1" makes a joined bus read return no acknowledgement
    CLOWDER_FAKE_BUS_READ_TEXT exact bus read stdout, e.g. "No new messages."
    CLOWDER_FAKE_NO_SESSION   "1" makes agent start leave the session file absent
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def _log(argv: list[str]) -> None:
    path = os.environ.get("CLOWDER_FAKE_LOG")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(argv) + "\n")


def _state_path() -> Path | None:
    value = os.environ.get("CLOWDER_FAKE_STATE")
    return Path(value) if value else None


def _stateless_agent() -> dict[str, object]:
    return {
        "name": os.environ.get("CLOWDER_FAKE_AGENT", "maker"),
        "pane_id": "w9:p1",
        "cwd": os.environ.get("CLOWDER_FAKE_CWD") or os.getcwd(),
        "status": os.environ.get("CLOWDER_FAKE_STATUS", "idle"),
        "session_file": os.environ.get("CLOWDER_FAKE_SESSION", ""),
        "workspace_id": os.environ.get("CLOWDER_FAKE_WORKSPACE", ""),
    }


def _load() -> dict[str, object]:
    path = _state_path()
    assert path is not None, "only called in state mode"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"agents": [], "panes": {}, "next_pane": 2}


def _save(state: dict[str, object]) -> None:
    path = _state_path()
    assert path is not None
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _write_fresh_session(path: Path, cwd: str) -> None:
    """A new session file, as Pi writes one: header, model, thinking level.

    The model comes from the environment so a test can prove that a reset reports
    the change. The defaults are a visible swap from any test session.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {"type": "session", "version": 3, "id": "reset-session", "cwd": cwd},
        {
            "type": "model_change",
            "provider": os.environ.get("CLOWDER_FAKE_RESET_PROVIDER", "reset-provider"),
            "modelId": os.environ.get("CLOWDER_FAKE_RESET_MODEL", "reset-model"),
        },
        {
            "type": "thinking_level_change",
            "thinkingLevel": os.environ.get("CLOWDER_FAKE_RESET_THINKING", "medium"),
        },
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def _append_jsonl(path: Path, record: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def _session_records(path: Path) -> list[dict[str, object]]:
    if not path.is_file():
        return []
    records: list[dict[str, object]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _context_tokens(records: list[dict[str, object]]) -> int:
    tokens = 0
    for record in records:
        if record.get("type") != "message":
            continue
        message = record.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        total = usage.get("totalTokens")
        if isinstance(total, (int, float)) and total > 0:
            tokens = int(total)
        else:
            parts = sum(
                int(usage.get(key) or 0)
                for key in ("input", "output", "cacheRead", "cacheWrite")
            )
            if parts > 0:
                tokens = parts
    return tokens


def _fake_compact(found: dict[str, object]) -> None:
    session_file = found.get("session_file")
    if not isinstance(session_file, str) or not session_file:
        return
    path = Path(session_file)
    records = _session_records(path)
    tokens_before = _context_tokens(records)
    last_id = None
    for record in records:
        if isinstance(record.get("id"), str):
            last_id = record["id"]
    record = {
        "type": "compaction",
        "id": "fake-compaction",
        "parentId": last_id,
        "timestamp": "2026-12-27T00:00:00.000Z",
        "summary": "compacted summary",
        "firstKeptEntryId": last_id or "",
        "tokensBefore": tokens_before,
    }
    _append_jsonl(path, record)


def _fake_compact_failure(found: dict[str, object]) -> None:
    session_file = found.get("session_file")
    context_dir = os.environ.get("CLOWDER_CONTEXT_DIR")
    if not isinstance(session_file, str) or not session_file or not context_dir:
        return
    path = Path(session_file)
    records = _session_records(path)
    sid = None
    for record in records:
        if record.get("type") == "session" and isinstance(record.get("id"), str):
            sid = record["id"]
            break
    if not sid:
        sid = path.stem
    tokens_before = _context_tokens(records)
    directory = Path(context_dir)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "at": "2026-12-27T00:00:02.000Z",
        "session_file": session_file,
        "session_id": sid,
        "action": "failed",
        "tokens_before": tokens_before,
        "tokens_after": None,
        "error": "simulated compaction failure",
        "trigger": "manual",
    }
    (directory / f"{sid}.compact.json").write_text(json.dumps(payload), encoding="utf-8")


def _agents() -> list[dict[str, object]]:
    if _state_path() is None:
        return [_stateless_agent()]
    state = _load()
    return list(state.get("agents") or [])  # type: ignore[arg-type]


def _emit(payload: dict[str, object], code: int = 0) -> int:
    print(json.dumps(payload))
    return code


def _snapshot(input_text: str) -> str:
    """A Pi pane's screen: scrollback, the editor between two rules, the footer.

    This matches the real idle layout captured in tests/fixtures: the editor is
    the region between two bare rules, and the footer follows below it.
    """
    rule = "-" * 60
    lines = [
        "some scrollback",
        rule,
        input_text,
        rule,
        "~\\code\\myrepo (task/x)",
        "\u219112k \u21933k R1k CH10% $0.01 (auto) model \u2022 high",
        "~\\code\\myrepo relay local (8)",
    ]
    return "\n".join(lines) + "\n"


def _bus_joined() -> bool:
    return os.environ.get("CLOWDER_FAKE_BUS", "").strip().lower() == "joined"


def _fail(code: str, message: str, status: int = 4) -> int:
    print(json.dumps({"error": {"code": code, "message": message}}))
    return status


def main(argv: list[str]) -> int:
    _log(argv)

    if argv[:2] == ["agent", "list"]:
        if os.environ.get("CLOWDER_FAKE_LIST_FAIL") == "1":
            print("boom", file=sys.stderr)
            return 3
        return _emit(
            {"id": "cli:agent:list", "result": {"agents": _agents()}, "type": "agent_list"}
        )

    if argv[:2] == ["agent", "prompt"]:
        if os.environ.get("CLOWDER_FAKE_PROMPT_FAIL") == "1":
            return _fail("agent_blocked", "the agent is waiting at a dialog")
        if os.environ.get("CLOWDER_FAKE_PROMPT_STALLED") == "1":
            return _fail(
                "agent_prompt_stalled",
                "the agent did not show a working state after the prompt",
            )
        target = argv[2] if len(argv) > 2 else ""
        text = argv[3] if len(argv) > 3 else ""
        delay = os.environ.get("CLOWDER_FAKE_PROMPT_DELAY")
        if delay:
            time.sleep(float(delay))
        if _state_path() is not None:
            state = _load()
            agents = state.get("agents") or []
            assert isinstance(agents, list)
            found = next((a for a in agents if a.get("name") == target), None)
            if found is not None:
                found["editor"] = text
                if os.environ.get("CLOWDER_FAKE_PROMPT_TYPES_ONLY") != "1":
                    found["submitted"] = text
                    found["editor"] = ""
                _save(state)
        return _emit({"ok": True, "target": target, "chars": len(text)})

    if argv[:2] == ["pane", "list"]:
        if os.environ.get("CLOWDER_FAKE_PANE_LIST_FAIL") == "1":
            print("boom", file=sys.stderr)
            return 3
        if _state_path() is None:
            agent = _stateless_agent()
            pane = {
                "pane_id": agent["pane_id"],
                "cwd": agent["cwd"],
                "workspace_id": agent.get("workspace_id", ""),
                "agent_status": agent["status"],
                "focused": False,
                "agent": "pi",
                "agent_session": {"value": agent.get("session_file", "")},
            }
            return _emit(
                {"id": "cli:pane:list", "result": {"panes": [pane]}, "type": "pane_list"}
            )
        state = _load()
        agents = state.get("agents") or []
        assert isinstance(agents, list)
        raw_panes = state.get("panes") or {}
        assert isinstance(raw_panes, dict)
        panes: dict[str, dict[str, object]] = {}
        for pane_id, value in raw_panes.items():
            info = dict(value) if isinstance(value, dict) else {"cwd": value}
            panes[str(pane_id)] = info
        for agent in agents:
            pane_id = str(agent.get("pane_id") or "")
            if not pane_id:
                continue
            info = panes.setdefault(pane_id, {})
            info.setdefault("cwd", agent.get("cwd") or "")
            info.setdefault("status", agent.get("status") or "idle")
            info.setdefault("session_file", agent.get("session_file") or "")
            info.setdefault("workspace_id", agent.get("workspace_id") or "")
            info.setdefault("agent", "pi")
            info["has_agent"] = True
        records = []
        for pane_id, info in panes.items():
            record: dict[str, object] = {
                "pane_id": pane_id,
                "cwd": info.get("cwd", ""),
                "workspace_id": info.get("workspace_id", ""),
                "agent_status": info.get("status", "unknown"),
                "focused": bool(info.get("focused", False)),
            }
            if info.get("has_agent") or info.get("agent"):
                record["agent"] = info.get("agent", "pi")
            if info.get("session_file"):
                record["agent_session"] = {"value": info["session_file"]}
            if info.get("title"):
                record["terminal_title"] = info["title"]
            records.append(record)
        return _emit({"id": "cli:pane:list", "result": {"panes": records}, "type": "pane_list"})

    if argv[:2] == ["pane", "read"]:
        if os.environ.get("CLOWDER_FAKE_PANE_READ_FAIL") == "1":
            print("cannot read the pane", file=sys.stderr)
            return 3
        pane_id = argv[2] if len(argv) > 2 else ""
        text: str | None = None
        if _state_path() is not None:
            state = _load()
            texts = state.get("pane_texts") or {}
            if isinstance(texts, dict) and pane_id in texts:
                text = str(texts[pane_id])
        if text is None:
            env_text = os.environ.get("CLOWDER_FAKE_PANE_TEXT")
            if env_text is not None:
                stripped = env_text.strip()
                if stripped.startswith("{"):
                    try:
                        mapping = json.loads(stripped)
                    except json.JSONDecodeError:
                        mapping = None
                    if isinstance(mapping, dict):
                        text = str(mapping.get(pane_id, ""))
                if text is None:
                    text = env_text
        if text is None:
            text = _snapshot(os.environ.get("CLOWDER_FAKE_INPUT", ""))
        sys.stdout.write(text)
        return 0

    if argv[:2] == ["pane", "split"]:
        if _state_path() is None:
            return _fail("no_state", "the fake has no state file to record a pane in", 6)
        cwd = ""
        for index, item in enumerate(argv):
            if item == "--cwd" and index + 1 < len(argv):
                cwd = argv[index + 1]
        state = _load()
        panes = state.setdefault("panes", {})
        assert isinstance(panes, dict)
        pane_id = f"w9:p{state.get('next_pane', 2)}"
        state["next_pane"] = int(state.get("next_pane", 2)) + 1  # type: ignore[arg-type]
        panes[pane_id] = cwd
        _save(state)
        return _emit(
            {"id": "cli:pane:split", "result": {"pane": {"pane_id": pane_id, "cwd": cwd}}}
        )

    if argv[:2] == ["pane", "move"]:
        if _state_path() is None:
            return _fail("no_state", "the fake has no state file to record a move in", 6)
        pane_id = argv[2] if len(argv) > 2 else ""
        workspace_id = ""
        for index, item in enumerate(argv):
            if item == "--workspace" and index + 1 < len(argv):
                workspace_id = argv[index + 1]
        state = _load()
        # A real move gives the pane a new id in the target workspace, and the old
        # id stops existing. Anything holding the old id must read the new one
        # from this reply, or its next command fails with pane-not-found.
        panes = state.get("panes") or {}
        assert isinstance(panes, dict)
        prefix = workspace_id or "w1"
        new_pane_id = f"{prefix}:p{state.get('next_pane', 2)}"
        state["next_pane"] = int(state.get("next_pane", 2)) + 1  # type: ignore[arg-type]
        if pane_id in panes:
            panes[new_pane_id] = panes.pop(pane_id)
        moves = state.setdefault("moves", [])
        assert isinstance(moves, list)
        moves.append(
            {
                "pane_id": pane_id,
                "workspace_id": workspace_id,
                "new_tab": "--new-tab" in argv,
                "focus": "--focus" in argv,
            }
        )
        # Remember which workspace the pane sits in, so a later `agent start`
        # reports it and `agent list` looks like the real thing.
        workspaces = state.setdefault("pane_workspaces", {})
        assert isinstance(workspaces, dict)
        workspaces.pop(pane_id, None)
        workspaces[new_pane_id] = workspace_id
        _save(state)
        return _emit(
            {
                "id": "cli:pane:move",
                "result": {"pane": {"pane_id": new_pane_id, "workspace_id": workspace_id}},
            }
        )

    if argv[:2] == ["pane", "close"]:
        if _state_path() is None:
            return _fail("no_state", "the fake has no state file to record a close in", 6)
        pane_id = argv[2] if len(argv) > 2 else ""
        state = _load()
        panes = state.get("panes") or {}
        assert isinstance(panes, dict)
        if pane_id not in panes:
            return _fail("no_such_pane", f"pane {pane_id} is not available", 5)
        panes.pop(pane_id)
        workspaces = state.get("pane_workspaces") or {}
        assert isinstance(workspaces, dict)
        workspaces.pop(pane_id, None)
        closed = state.setdefault("closed", [])
        assert isinstance(closed, list)
        closed.append(pane_id)
        _save(state)
        return _emit({"id": "cli:pane:close", "result": {"pane": {"pane_id": pane_id}}})

    if argv[:2] == ["pane", "run"]:
        pane_id = argv[2] if len(argv) > 2 else ""
        command = " ".join(argv[3:])
        state = _load() if _state_path() is not None else None
        if state is not None:
            runs = state.setdefault("pane_runs", [])
            assert isinstance(runs, list)
            runs.append({"pane_id": pane_id, "command": command})
            _save(state)
        return _emit({"id": "cli:pane:run", "result": {"pane_id": pane_id, "command": command}})

    if argv[:2] == ["pane", "wait-output"]:
        pane_id = argv[-1] if len(argv) > 2 else ""
        if os.environ.get("CLOWDER_FAKE_WAIT_OUTPUT_FAIL") == "1":
            return _fail("timeout", f"no output matched in {pane_id}")
        return _emit(
            {"id": "cli:pane:wait_output", "result": {"pane_id": pane_id, "matched": True}}
        )

    if argv[:2] == ["pane", "process-info"]:
        pane_id = ""
        for index, item in enumerate(argv):
            if item == "--pane" and index + 1 < len(argv):
                pane_id = argv[index + 1]
        shell = os.environ.get("CLOWDER_FAKE_SHELL", "pwsh.exe")
        process = {
            "name": shell,
            "pid": 1,
            "argv": [shell],
            "argv0": shell,
            "cmdline": shell,
            "cwd": "",
        }
        return _emit(
            {
                "id": "cli:pane:process_info",
                "result": {
                    "process_info": {
                        "pane_id": pane_id,
                        "shell_pid": 1,
                        "foreground_processes": [process],
                    }
                },
            }
        )

    if argv[:2] == ["agent", "wait"]:
        target = argv[2] if len(argv) > 2 else ""
        if os.environ.get("CLOWDER_FAKE_AGENT_WAIT_FAIL") == "1":
            return _fail("timeout", f"agent {target} did not settle")
        return _emit(
            {"id": "cli:agent:wait", "result": {"agent": {"name": target}, "state": "idle"}}
        )

    if argv[:2] == ["agent", "read"]:
        if os.environ.get("CLOWDER_FAKE_INPUT_FAIL") == "1":
            print("cannot read the pane", file=sys.stderr)
            return 3
        sys.stdout.write(_snapshot(os.environ.get("CLOWDER_FAKE_INPUT", "")))
        return 0

    if argv[:2] == ["bus", "peers"]:
        if not _bus_joined():
            print("[remote-pi] Mesh offline - no agent is running on this machine.")
            return 0
        for agent in _agents():
            print(f"{agent.get('cwd')}@{agent.get('name')}")
        return 0

    if argv[:2] == ["bus", "send"]:
        if not _bus_joined():
            return _fail("bus_offline", "no agent bus session is active")
        if os.environ.get("CLOWDER_FAKE_BUS_SEND_FAIL") == "1":
            return _fail("bus_refused", "the bus refused the send")
        target = argv[2] if len(argv) > 2 else ""
        text = argv[3] if len(argv) > 3 else ""
        return _emit({"ok": True, "bus": True, "target": target, "chars": len(text)})

    if argv[:2] == ["bus", "read"]:
        if not _bus_joined():
            return _fail("bus_offline", "no agent bus session is active")
        if "CLOWDER_FAKE_BUS_READ_TEXT" in os.environ:
            print(os.environ.get("CLOWDER_FAKE_BUS_READ_TEXT", ""))
            return 0
        if os.environ.get("CLOWDER_FAKE_NO_ACK") == "1":
            print("")
            return 0
        target = argv[2] if len(argv) > 2 and not argv[2].startswith("-") else ""
        print(f"ready {target}".strip())
        return 0

    if argv[:2] == ["agent", "send-keys"]:
        if _state_path() is None:
            return _fail("no_state", "the fake has no state file to record keys in", 6)
        target = argv[2] if len(argv) > 2 else ""
        keys = argv[3:]
        state = _load()
        agents = state.get("agents") or []
        assert isinstance(agents, list)
        found = next((a for a in agents if a.get("name") == target), None)
        if found is None:
            return _fail("no_such_agent", f"agent {target} is not live", 5)
        if keys == ["enter"]:
            editor = str(found.get("editor") or "")
            if editor:
                found["submitted"] = editor
                found["editor"] = ""
            _save(state)
            return _emit(
                {
                    "id": "cli:agent:send-keys",
                    "result": {"agent": {"name": target, "keys": keys}},
                }
            )
        typed: str | None = None
        if keys and keys[-1] == "enter":
            chars: list[str] = []
            valid = True
            for key in keys[:-1]:
                if len(key) == 1:
                    chars.append(key)
                elif key == "space":
                    chars.append(" ")
                else:
                    valid = False
                    break
            if valid:
                typed = "".join(chars)
        if typed == "/compact":
            if os.environ.get("CLOWDER_FAKE_COMPACT_FAIL") == "1":
                _fake_compact_failure(found)
            else:
                _fake_compact(found)
            _save(state)
            return _emit(
                {
                    "id": "cli:agent:send-keys",
                    "result": {"agent": {"name": target, "keys": keys}},
                }
            )
        if typed and typed.startswith("/model "):
            reference = typed[len("/model ") :].strip()
            provider, _, model = reference.partition("/")
            session_file = found.get("session_file")
            if provider and model and isinstance(session_file, str) and session_file:
                path = Path(session_file)
                records = _session_records(path)
                parent = records[-1].get("id") if records else None
                _append_jsonl(
                    path,
                    {
                        "type": "model_change",
                        "id": "fake-model-change",
                        "parentId": parent,
                        "timestamp": "2026-12-27T00:00:00.000Z",
                        "provider": provider,
                        "modelId": model,
                    },
                )
            _save(state)
            return _emit(
                {
                    "id": "cli:agent:send-keys",
                    "result": {"agent": {"name": target, "keys": keys}},
                }
            )
        if typed and typed.startswith("/thinking "):
            level = typed[len("/thinking ") :].strip()
            session_file = found.get("session_file")
            if level and isinstance(session_file, str) and session_file:
                path = Path(session_file)
                records = _session_records(path)
                parent = records[-1].get("id") if records else None
                _append_jsonl(
                    path,
                    {
                        "type": "thinking_level_change",
                        "id": "fake-thinking-change",
                        "parentId": parent,
                        "timestamp": "2026-12-27T00:00:01.000Z",
                        "thinkingLevel": level,
                    },
                )
            _save(state)
            return _emit(
                {
                    "id": "cli:agent:send-keys",
                    "result": {"agent": {"name": target, "keys": keys}},
                }
            )
        reset = keys == ["/", "n", "e", "w", "enter"]
        if reset and os.environ.get("CLOWDER_FAKE_RESET_FAIL") != "1":
            session_dir = os.environ.get("CLOWDER_FAKE_SESSION_DIR")
            base = Path(session_dir) if session_dir else Path(".")
            nonce = int(state.get("next_pane", 2))  # type: ignore[arg-type]
            state["next_pane"] = nonce + 1
            new_session = base / f"{target}-reset-{nonce}.jsonl"
            _write_fresh_session(new_session, str(found.get("cwd") or ""))
            found["session_file"] = str(new_session)
        # `/quit` exits Pi, and the name is cleared when the agent exits, so a
        # later `agent start` can take it again.
        quit_pi = keys == ["/", "q", "u", "i", "t", "enter"]
        if quit_pi and os.environ.get("CLOWDER_FAKE_QUIT_FAIL") != "1":
            agents.remove(found)
        _save(state)
        return _emit(
            {"id": "cli:agent:send-keys", "result": {"agent": {"name": target, "keys": keys}}}
        )

    if argv[:2] == ["agent", "rename"]:
        if _state_path() is None:
            return _fail("no_state", "the fake has no state file to rename an agent in", 6)
        old = argv[2] if len(argv) > 2 else ""
        new = argv[3] if len(argv) > 3 else ""
        state = _load()
        agents = state.setdefault("agents", [])
        assert isinstance(agents, list)
        found = next(
            (a for a in agents if a.get("name") == old or a.get("pane_id") == old),
            None,
        )
        if found is not None:
            if any(a is not found and a.get("name") == new for a in agents):
                return _fail("name_taken", f"agent {new} is already live", 5)
            found["name"] = new
            _save(state)
            return _emit({"id": "cli:agent:rename", "result": {"agent": {"name": new}}})
        raw_panes = state.get("panes") or {}
        assert isinstance(raw_panes, dict)
        info = raw_panes.get(old)
        if info is None:
            return _fail("no_such_agent", f"agent {old} is not live", 5)
        if not isinstance(info, dict):
            info = {"cwd": info}
        if not info.get("has_agent") and not info.get("agent"):
            return _fail("no_such_agent", f"no agent is detected in pane {old}", 5)
        if any(a.get("name") == new for a in agents):
            return _fail("name_taken", f"agent {new} is already live", 5)
        agents.append(
            {
                "name": new,
                "pane_id": old,
                "cwd": info.get("cwd") or "",
                "status": info.get("status") or "idle",
                "kind": info.get("agent") or "pi",
                "session_file": info.get("session_file") or "",
                "workspace_id": info.get("workspace_id") or "",
            }
        )
        _save(state)
        return _emit({"id": "cli:agent:rename", "result": {"agent": {"name": new}}})

    if argv[:2] == ["agent", "start"]:
        if os.environ.get("CLOWDER_FAKE_START_FAIL") == "1":
            return _fail("agent_not_ready", "the agent blocked during startup")
        # A real start can be slow: herdr waits up to 45s for the agent to come
        # up. Sleeping here lets a test outlast a small budget.
        delay = os.environ.get("CLOWDER_FAKE_START_DELAY", "").strip()
        if delay:
            time.sleep(float(delay))
        if _state_path() is None:
            return _fail("no_state", "the fake has no state file to record an agent in", 6)
        name = argv[2] if len(argv) > 2 else ""
        kind = ""
        pane_id = ""
        for index, item in enumerate(argv):
            if item == "--kind" and index + 1 < len(argv):
                kind = argv[index + 1]
            if item == "--pane" and index + 1 < len(argv):
                pane_id = argv[index + 1]
        state = _load()
        # The real thing can still believe the pane holds the agent that just
        # quit, and refuse the start until it notices the shell. Tests use this
        # to prove the retry, and that a pane that never settles is reported.
        budget = state.get("start_busy_remaining")
        if budget is None:
            setting = os.environ.get("CLOWDER_FAKE_START_BUSY", "").strip()
            if setting == "always":
                budget = "always"
            else:
                budget = int(setting) if setting.isdigit() else 0
        if budget == "always" or (isinstance(budget, int) and budget > 0):
            if isinstance(budget, int):
                state["start_busy_remaining"] = budget - 1
                _save(state)
            return _fail(
                "pane_not_shell",
                f"agent target pane {pane_id} is not an available shell",
                5,
            )
        panes = state.get("panes") or {}
        assert isinstance(panes, dict)
        if pane_id not in panes:
            return _fail("no_such_pane", f"pane {pane_id} is not available", 5)
        cwd = str(panes[pane_id])
        workspaces = state.get("pane_workspaces") or {}
        assert isinstance(workspaces, dict)
        session_dir = os.environ.get("CLOWDER_FAKE_SESSION_DIR")
        session_file = str(Path(session_dir) / f"{name}.jsonl") if session_dir else ""
        if session_file and os.environ.get("CLOWDER_FAKE_NO_SESSION") != "1":
            _write_fresh_session(Path(session_file), cwd)
        agent = {
            "name": name,
            "pane_id": pane_id,
            "cwd": cwd,
            "status": "idle",
            "kind": kind,
            "session_file": session_file,
            "workspace_id": workspaces.get(pane_id, ""),
        }
        agents = state.setdefault("agents", [])
        assert isinstance(agents, list)
        agents.append(agent)
        _save(state)
        return _emit({"id": "cli:agent:start", "result": {"agent": agent}})

    print(f"fake mux: unsupported args {argv}", file=sys.stderr)
    return 9


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
