"""The multiplexer adapter.

Transport is the multiplexer's own names. Nothing here holds a session address,
because session addresses move when panes reload; names do not.

The live agent list is the roster, so there is no roster file to maintain. It
also hands back each agent's Pi session file, which is how a report finds its
own worker's usage without guessing.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .errors import MuxError

# A brief is passed as one argv element. Windows caps a command line near 32k
# characters; this leaves room for the rest of the arguments.
MAX_BRIEF_CHARS = 8000


@dataclass(frozen=True)
class AgentInfo:
    """One agent as the multiplexer sees it, right now."""

    name: str
    pane_id: str | None = None
    cwd: str | None = None
    workspace_id: str | None = None
    status: str | None = None
    session_path: str | None = None
    focused: bool = False


@dataclass(frozen=True)
class PaneInfo:
    """One live pane as the multiplexer's pane list sees it.

    A pane can exist without a named agent after a multiplexer crash or restart. Its
    pane id and folder are still real, so the roster keeps it.
    """

    pane_id: str
    cwd: str | None = None
    workspace_id: str | None = None
    status: str | None = None
    session_path: str | None = None
    focused: bool = False
    agent_kind: str | None = None
    terminal_title: str | None = None


@dataclass(frozen=True)
class MuxResult:
    """What happened when a prompt was submitted."""

    argv: tuple[str, ...]
    returncode: int | None
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return not self.timed_out and self.returncode == 0

    def error_text(self) -> str:
        if self.timed_out:
            return f"the multiplexer did not return within {self.duration_ms}ms"
        payload = _first_json(self.stdout)
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                joined = ": ".join(
                    str(x) for x in (error.get("code"), error.get("message")) if x
                )
                if joined:
                    return joined
        detail = (self.stderr or self.stdout or "").strip()
        return detail or f"exit code {self.returncode}"


class Mux:
    """Drives one multiplexer binary by agent name."""

    def __init__(
        self,
        binary: str,
        prompt_argv: Sequence[str],
        bus_send_argv: Sequence[str] | None = None,
        bus_peers_argv: Sequence[str] | None = None,
        bus_read_argv: Sequence[str] | None = None,
    ) -> None:
        self.binary = binary
        self.prompt_argv = tuple(prompt_argv)
        self.bus_send_argv = tuple(bus_send_argv) if bus_send_argv else None
        self.bus_peers_argv = tuple(bus_peers_argv) if bus_peers_argv else None
        self.bus_read_argv = tuple(bus_read_argv) if bus_read_argv else None

    # -- argv --------------------------------------------------------------

    @staticmethod
    def _fill(parts: Sequence[str], agent: str, brief: str) -> list[str]:
        """Substitute {agent} and {brief}; append the brief when it is unnamed."""
        if len(brief) > MAX_BRIEF_CHARS:
            raise MuxError(
                f"brief is {len(brief)} characters; the limit is {MAX_BRIEF_CHARS}. "
                "Put it in a file and pass --brief-file."
            )
        argv: list[str] = []
        filled = False
        for part in parts:
            argv.append(part.replace("{agent}", agent).replace("{brief}", brief))
            if "{brief}" in part:
                filled = True
        if not filled:
            argv.append(brief)
        return argv

    def build_prompt_argv(self, agent: str, brief: str) -> list[str]:
        """Fill the configured template. {agent} and {brief} are substituted."""
        return [self.binary, *self._fill(self.prompt_argv, agent, brief)]

    def build_bus_send_argv(self, agent: str, brief: str) -> list[str]:
        """The agent-bus send command. Unlike the prompt, this is a full argv."""
        if self.bus_send_argv is None:
            raise MuxError("no agent-bus send command is configured")
        return self._fill(self.bus_send_argv, agent, brief)

    def build_bus_read_argv(self, agent: str) -> list[str]:
        """The agent-bus read command. {agent} names whose acknowledgement to read."""
        if self.bus_read_argv is None:
            raise MuxError("no agent-bus read command is configured")
        return [part.replace("{agent}", agent) for part in self.bus_read_argv]

    # -- running -----------------------------------------------------------

    def _run(self, argv: Sequence[str], timeout_s: float) -> MuxResult:
        started = time.monotonic()
        try:
            completed = subprocess.run(
                list(argv),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed = int((time.monotonic() - started) * 1000)
            return MuxResult(
                argv=tuple(argv),
                returncode=None,
                stdout=_as_text(exc.stdout),
                stderr=_as_text(exc.stderr),
                duration_ms=elapsed,
                timed_out=True,
            )
        except FileNotFoundError as exc:
            raise MuxError(
                f"cannot run {argv[0]!r}: not found on PATH. Set mux.bin in the config."
            ) from exc
        except OSError as exc:
            raise MuxError(f"cannot run {argv[0]!r}: {exc}") from exc

        elapsed = int((time.monotonic() - started) * 1000)
        return MuxResult(
            argv=tuple(argv),
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
            duration_ms=elapsed,
        )

    def prompt(
        self,
        agent: str,
        brief: str,
        timeout_s: float = 60.0,
        wait: bool = False,
        until: Sequence[str] = (),
    ) -> MuxResult:
        """Submit a brief to an agent. Returns as soon as it is accepted.

        Waiting is off by default: a report arrives later, on its own turn.
        """
        argv = self.build_prompt_argv(agent, brief)
        if wait:
            argv.append("--wait")
        for state in until:
            argv.extend(["--until", state])
        return self._run(argv, timeout_s)

    def list_agents(self, timeout_s: float = 15.0) -> list[AgentInfo]:
        """Ask the multiplexer which agents exist. This is the live roster."""
        argv = [self.binary, "agent", "list"]
        result = self._run(argv, timeout_s)
        if not result.ok:
            raise MuxError(f"{' '.join(argv)}: {result.error_text()}")
        return parse_agent_list(result.stdout)

    def find_agent(self, name: str, timeout_s: float = 15.0) -> AgentInfo | None:
        for agent in self.list_agents(timeout_s):
            if agent.name == name:
                return agent
        return None

    def list_panes(self, timeout_s: float = 15.0) -> list[PaneInfo]:
        """Ask the multiplexer for every live pane, named or not."""
        argv = [self.binary, "pane", "list"]
        result = self._run(argv, timeout_s)
        if not result.ok:
            raise MuxError(f"{' '.join(argv)}: {result.error_text()}")
        return parse_pane_list(result.stdout)

    def pane_text(
        self,
        pane_id: str,
        timeout_s: float = 15.0,
        source: str = "visible",
        lines: int | None = None,
    ) -> str | None:
        """The visible text of a pane, or None when it cannot be read."""
        argv = [
            self.binary,
            "pane",
            "read",
            pane_id,
            "--source",
            source,
            "--format",
            "text",
        ]
        if lines is not None:
            argv.extend(["--lines", str(lines)])
        try:
            result = self._run(argv, timeout_s)
        except MuxError:
            return None
        if not result.ok:
            return None
        return result.stdout

    # -- creating topology -------------------------------------------------

    def build_split_argv(
        self,
        cwd: str | Path,
        direction: str = "right",
        focus: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> list[str]:
        """The command that makes a pane. `env` reaches the pane's own shell."""
        argv = [
            self.binary,
            "pane",
            "split",
            "--current",
            "--cwd",
            str(cwd),
            "--direction",
            direction,
            "--focus" if focus else "--no-focus",
        ]
        for key, value in (env or {}).items():
            argv.extend(["--env", f"{key}={value}"])
        return argv

    def split_pane(
        self,
        cwd: str | Path,
        direction: str = "right",
        focus: bool = False,
        env: Mapping[str, str] | None = None,
        timeout_s: float = 20.0,
    ) -> str:
        """Open a sibling pane whose working directory is `cwd`.

        A pane gets its directory when it is made and cannot be moved later, so
        this is the only place the directory can be set. `env` is set for the
        pane's shell, and every agent started in the pane inherits it, so it is
        also the only place a crew-wide git identity can reach a new pane.
        Returns the pane id.
        """
        argv = self.build_split_argv(cwd, direction, focus, env)
        payload = self._result(argv, timeout_s)
        pane_id = _dig(payload, "result", "pane", "pane_id")
        if not isinstance(pane_id, str) or not pane_id:
            raise MuxError(
                "pane split returned no pane_id, so the new pane cannot be addressed"
            )
        return pane_id

    def move_pane(
        self,
        pane_id: str,
        workspace_id: str | None = None,
        focus: bool = False,
        timeout_s: float = 20.0,
    ) -> MuxResult:
        """Move a pane into a new tab.

        The pane keeps its working directory. `--no-focus` is the default and is
        passed explicitly, so making a pane never pulls the human's view to it.

        When `workspace_id` is given the tab opens in that workspace, which is how
        a new agent joins the repo's peers. When it is None the tab opens in the
        pane's own workspace, which is the caller's, so the caller's tab is left
        whole instead of split.
        """
        argv = [self.binary, "pane", "move", pane_id]
        if workspace_id:
            argv.extend(["--workspace", workspace_id])
        argv.extend(["--new-tab", "--focus" if focus else "--no-focus"])
        return self._run(argv, timeout_s)

    def close_pane(self, pane_id: str, timeout_s: float = 20.0) -> MuxResult:
        """Close a pane.

        Used to undo a split whose move failed. That pane never reached a tab of
        its own, so leaving it would keep the caller's tab halved. Closing by the
        id the split returned is right: a failed move does not renumber the pane.
        """
        return self._run([self.binary, "pane", "close", pane_id], timeout_s)

    def build_send_keys_argv(self, target: str, keys: Sequence[str]) -> list[str]:
        """Type key presses into a pane. A slash command must arrive as keys.

        A slash command sent through the agent prompt is a message, not a command:
        the agent answers it and the session stays. Individual key presses go into
        the editor, so Enter submits them.
        """
        return [self.binary, "agent", "send-keys", target, *keys]

    def send_keys(self, target: str, keys: Sequence[str], timeout_s: float = 20.0) -> MuxResult:
        """Type key presses into an agent's pane and report what happened."""
        return self._run(self.build_send_keys_argv(target, keys), timeout_s)

    def run_in_pane(self, pane_id: str, command: str, timeout_s: float = 20.0) -> MuxResult:
        """Run a shell command in a pane that is at its prompt.

        `pane run` sends the command text and Enter together, so it is not typed
        into whatever is currently in the editor the way `send-keys` would be.
        """
        return self._run([self.binary, "pane", "run", pane_id, command], timeout_s)

    def pane_foreground(self, pane_id: str, timeout_s: float = 15.0) -> str | None:
        """The foreground process name in a pane, or None when it cannot be read.

        After Pi quits the shell is the foreground process, so this names the
        shell that `pane run` will send a command to. PowerShell and POSIX
        shells set the environment differently.
        """
        try:
            payload = self._result(
                [self.binary, "pane", "process-info", "--pane", pane_id], timeout_s
            )
        except MuxError:
            return None
        procs = _dig(payload, "result", "process_info", "foreground_processes")
        if not isinstance(procs, list) or not procs:
            return None
        first = procs[0]
        if not isinstance(first, dict):
            return None
        name = first.get("name")
        return str(name) if name else None

    def wait_for_output(
        self,
        pane_id: str,
        pattern: str,
        timeout_s: float,
        *,
        regex: bool = False,
        source: str = "visible",
        lines: int | None = None,
    ) -> MuxResult:
        """Wait until a pane's output matches `pattern`, or the timeout runs out.

        A literal match is the default; `regex` uses the multiplexer's pattern
        syntax. `lines` restricts the search to the last N lines of the snapshot,
        which is how a caller matches a shell prompt on the final line.
        """
        argv = [self.binary, "pane", "wait-output"]
        argv += ["--regex" if regex else "--match", pattern]
        argv += ["--source", source]
        if lines is not None:
            argv += ["--lines", str(lines)]
        argv += ["--timeout", str(int(max(0.0, timeout_s) * 1000))]
        argv.append(pane_id)
        return self._run(argv, timeout_s + 5.0)

    # -- the agent bus -----------------------------------------------------

    def bus_send(self, agent: str, brief: str, timeout_s: float = 60.0) -> MuxResult:
        """Send a brief over the agent bus. The command is the configured one."""
        return self._run(self.build_bus_send_argv(agent, brief), timeout_s)

    def bus_read(self, agent: str, timeout_s: float = 15.0) -> MuxResult:
        """Read incoming bus messages for an acknowledgement."""
        return self._run(self.build_bus_read_argv(agent), timeout_s)

    def bus_peers(self, timeout_s: float = 15.0) -> list[tuple[str, str]] | None:
        """The peers joined to the bus, as (path, name). None = cannot tell.

        None is not the same as an empty list: an empty list means the bus was
        read and nobody is on it, while None means the probe itself failed. The
        caller treats the first as "not joined" and the second as "do not guess".
        """
        if self.bus_peers_argv is None:
            return None
        try:
            result = self._run(list(self.bus_peers_argv), timeout_s)
        except MuxError:
            return None
        if not result.ok:
            return None
        return parse_peer_addresses(result.stdout)

    def is_bus_joined(
        self, agent: str, cwd: str | None = None, timeout_s: float = 15.0
    ) -> bool | None:
        """Whether the target agent is on the bus.

        True when the peers probe says so, or when no probe is configured but a
        send command is. False when the probe names other peers and not this
        one. None when the probe ran but could not be read - the caller then
        treats it as "not joined" and types under the guard, because a failed
        probe is not proof the box is clear.
        """
        if self.bus_peers_argv is None:
            return True
        peers = self.bus_peers(timeout_s)
        if peers is None:
            return None
        return peer_joined(peers, agent, cwd)

    def read_input(self, target: str, timeout_s: float = 15.0) -> str | None:
        """The text sitting in an agent's input box. None = cannot read it.

        This is the pane the owner types in, so the caller must not send while
        it holds text. The read is a screen snapshot, because the multiplexer
        exposes the input box no other way.
        """
        argv = [
            self.binary,
            "agent",
            "read",
            target,
            "--source",
            "visible",
            "--format",
            "text",
        ]
        try:
            result = self._run(argv, timeout_s)
        except MuxError:
            return None
        if not result.ok:
            return None
        return input_line(result.stdout)

    def build_start_agent_argv(
        self,
        name: str,
        pane_id: str,
        kind: str = "pi",
        agent_args: Sequence[str] = (),
    ) -> list[str]:
        """The command that starts an agent in a pane at its shell prompt.

        Public so a caller whose start failed can print this same command for
        the owner to run by hand. A second copy of the argv would drift from
        the one the tool actually runs.
        """
        argv = [
            self.binary,
            "agent",
            "start",
            name,
            "--kind",
            kind,
            "--pane",
            pane_id,
        ]
        if agent_args:
            argv.append("--")
            argv.extend(agent_args)
        return argv

    def start_agent(
        self,
        name: str,
        pane_id: str,
        kind: str = "pi",
        timeout_s: float | None = None,
        agent_args: Sequence[str] = (),
    ) -> MuxResult:
        """Start an agent in a pane that is sitting at a shell prompt.

        Returns only once the multiplexer has detected the agent and considers it
        ready, or with a failure that names the reason. `agent_args` are passed
        to the agent after `--`, e.g. `--continue` to resume the last session.
        """
        argv = self.build_start_agent_argv(name, pane_id, kind, agent_args)
        return self._run(argv, timeout_s if timeout_s is not None else 45.0)

    def wait_for_agent(self, name: str, until: Sequence[str], timeout_s: float) -> MuxResult:
        """Wait until an agent reaches one of the named states, or the timeout.

        Used after a restart to prove the agent is ready for input before the
        command returns.
        """
        argv = [self.binary, "agent", "wait", name]
        for state in until:
            argv += ["--until", state]
        argv += ["--timeout", str(int(max(0.0, timeout_s) * 1000))]
        return self._run(argv, timeout_s + 5.0)

    def rename_agent(self, old: str, new: str, timeout_s: float = 20.0) -> MuxResult:
        """Rename a live agent. The name is the one `agent list` reports.

        The pane, its tab and its session survive; only the name changes. The
        caller re-reads `agent list` to prove the new name is live.
        """
        return self._run([self.binary, "agent", "rename", old, new], timeout_s)

    def _result(self, argv: Sequence[str], timeout_s: float) -> object:
        """Run a command that must succeed, and hand back its JSON."""
        result = self._run(argv, timeout_s)
        if not result.ok:
            raise MuxError(f"{' '.join(argv[:3])}: {result.error_text()}")
        payload = _first_json(result.stdout)
        if payload is None:
            raise MuxError(f"{' '.join(argv[:3])}: the reply was not JSON")
        return payload


def _dig(node: object, *keys: str) -> object | None:
    """Walk a JSON payload: _dig(payload, "result", "pane", "pane_id")."""
    current = node
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def reply_pane_id(result: MuxResult) -> str | None:
    """The pane id a multiplexer reply names, if it names one.

    A move gives the pane a new id in the target workspace, so the reply is the
    only place the new id can be read. None means the reply did not carry one.

    The paths differ by command and by harness version: a raw `pane move` reply
    nests the pane under `move_result`, while the fake and older replies put it at
    `result.pane`. Both are tried.
    """
    payload = _first_json(result.stdout)
    for path in (
        ("result", "move_result", "pane", "pane_id"),
        ("result", "pane", "pane_id"),
    ):
        pane_id = _dig(payload, *path)
        if isinstance(pane_id, str) and pane_id:
            return pane_id
    return None


def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


# The box-drawing and dash characters a Pi editor border is made of. The code
# points are named so this file stays ASCII.
_RULE_CHARS = set("-=_\u2500\u2501\u2550")


def _is_border(line: str) -> bool:
    """A line the Pi editor draws as a border.

    Two shapes, both captured in the fixtures: a bare rule, and a header rule
    that carries a short label between two runs of rule characters (the
    "Working" line the spinner writes). The label is short, so most of a
    header line is still rule characters.
    """
    stripped = line.strip()
    if len(stripped) < 8:
        return False
    if all(ch in _RULE_CHARS for ch in stripped):
        return True
    if stripped[0] in _RULE_CHARS and stripped[-1] in _RULE_CHARS:
        fill = sum(1 for ch in stripped if ch in _RULE_CHARS)
        return fill >= len(stripped) // 2
    return False


def input_line(snapshot: str) -> str | None:
    """The text in a Pi pane's input box, read from a screen snapshot.

    The editor is the region between its two border lines: the last two border
    lines in the snapshot. An empty box reads as ""; a snapshot with fewer
    than two borders reads as None, because the box cannot be judged and the
    caller must not type blind.

    The borders are the anchor, not the usage arrows: a fresh pane with no
    usage line still draws both borders, so it is still readable. The earlier
    version read below the bottom border and returned "" for every box.
    """
    lines = [line.rstrip() for line in snapshot.splitlines()]
    borders = [index for index, line in enumerate(lines) if _is_border(line)]
    if len(borders) < 2:
        return None
    top, bottom = borders[-2], borders[-1]
    box = lines[top + 1 : bottom]
    return "\n".join(part for part in box if part.strip())


def parse_peer_addresses(output: str) -> list[tuple[str, str]]:
    """Read `remote-pi peers` output as (path, name) pairs.

    A peer line is `<path>@<name>`, optionally prefixed by a cross-PC label
    (`<pc>:`). The path is kept so a name that repeats in another folder cannot
    pass the membership check on its own.
    """
    peers: list[tuple[str, str]] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line or "@" not in line:
            continue
        path, _, name = line.rpartition("@")
        name = name.strip()
        if not name or " " in name or not path:
            continue
        peers.append((path.strip(), name))
    return peers


def _normalize_path(value: str) -> str:
    return value.replace("/", "\\").rstrip("\\").lower()


def peer_joined(peers: Sequence[tuple[str, str]], agent: str, cwd: str | None = None) -> bool:
    """Whether `agent` is on the bus. With a cwd, the folder must match too."""
    want = _normalize_path(cwd) if cwd else None
    for path, name in peers:
        if name != agent:
            continue
        if want is None:
            return True
        have = _normalize_path(path)
        # The peer path may drop the drive letter (a receive-side alias), so a
        # suffix match in either direction is the identity here.
        if have.endswith(want) or want.endswith(have):
            return True
    return False


def parse_agent_list(output: str) -> list[AgentInfo]:
    """Read the multiplexer's agent list.

    The documented shape is {"result": {"agents": [...]}}. Anything else is
    searched for the first object that carries an "agents" list, so a small
    wrapper change does not break dispatch.
    """
    payload = _first_json(output)
    if payload is None:
        raise MuxError("agent list did not return JSON; cannot read the live roster")

    records = _find_agents(payload)
    if records is None:
        raise MuxError("agent list JSON had no 'agents' list")

    agents: list[AgentInfo] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        name = record.get("name")
        if not isinstance(name, str) or not name:
            continue
        agents.append(
            AgentInfo(
                name=name,
                pane_id=_opt_str(record.get("pane_id")),
                cwd=_opt_str(record.get("cwd")),
                workspace_id=_opt_str(record.get("workspace_id")),
                status=_opt_str(record.get("agent_status") or record.get("status")),
                session_path=_session_path(record),
                focused=bool(record.get("focused", False)),
            )
        )
    return agents


def parse_pane_list(output: str) -> list[PaneInfo]:
    """Read the multiplexer's pane list. Any wrapper carrying a `panes` list works."""
    payload = _first_json(output)
    if payload is None:
        raise MuxError("pane list did not return JSON; cannot read live panes")
    records = _find_named_list(payload, "panes")
    if records is None:
        raise MuxError("pane list JSON had no 'panes' list")
    panes: list[PaneInfo] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        pane_id = record.get("pane_id")
        if not isinstance(pane_id, str) or not pane_id:
            continue
        panes.append(
            PaneInfo(
                pane_id=pane_id,
                cwd=_opt_str(record.get("cwd")),
                workspace_id=_opt_str(record.get("workspace_id")),
                status=_opt_str(record.get("agent_status") or record.get("status")),
                session_path=_session_path(record),
                focused=bool(record.get("focused", False)),
                agent_kind=_opt_str(record.get("agent")),
                terminal_title=_opt_str(
                    record.get("terminal_title_stripped") or record.get("terminal_title")
                ),
            )
        )
    return panes


def _first_json(output: str) -> object | None:
    text = output.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith(("{", "[")):
            continue
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    return None


def _find_agents(node: object, depth: int = 0) -> list[object] | None:
    return _find_named_list(node, "agents", depth)


def _find_named_list(node: object, key: str, depth: int = 0) -> list[object] | None:
    if depth > 6:
        return None
    if isinstance(node, dict):
        found = node.get(key)
        if isinstance(found, list):
            return found
        for value in node.values():
            hit = _find_named_list(value, key, depth + 1)
            if hit is not None:
                return hit
    elif isinstance(node, list):
        for value in node:
            hit = _find_named_list(value, key, depth + 1)
            if hit is not None:
                return hit
    return None


def _session_path(record: dict[str, object]) -> str | None:
    """Find the agent's Pi session file. A pane can be reset to a new one."""
    session = record.get("agent_session")
    if isinstance(session, dict):
        value = session.get("value")
        if isinstance(value, str) and value:
            return value
    for value in record.values():
        if isinstance(value, str) and value.endswith(".jsonl"):
            return value
    return None


def _opt_str(value: object) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text or None
