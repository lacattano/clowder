"""What MCP servers a pane actually has, against what the config names now.

A session's tool list is built when its prompt is built and then does not move. A
server added to the config afterwards is invisible to every pane already running, so
"the agent has no browser" can be a fact about when that pane started rather than a
fact about the machine. Two researchers on this box had different tools for exactly
that reason, and nothing said so.

Nothing here reloads anything, connects to anything, or starts a process. It reads
two kinds of file and compares them:

- the config, which is what a session started now would get: `mcp.json` and
  `mcp-adapter.json` under the Pi home, plus a project file at the repo root;
- the session, which is what one pane actually got: the newest system prompt in its
  session file names every tool it was handed, and the MCP ones among them are the
  servers it can use.

The comparison is deliberately about servers and not about tool definitions: a pane
that has the server has its tools, and a server whose URL changed underneath it is a
different question (the gateway reports its own connection state).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

# The Pi home holds the global MCP config. `mcp.json` is the built-in/gateway one and
# `mcp-adapter.json` is the adapter's; both are read because a pane gets the union.
PI_HOME = Path.home() / ".pi" / "agent"

GLOBAL_CONFIG_FILES = ("mcp.json", "mcp-adapter.json")

# A project can carry its own servers. Both spellings exist on this machine, so both
# are read; the project's definition wins over a global one with the same name.
PROJECT_CONFIG_FILES = (".mcp.json", Path(".pi") / "mcp.json")

# A tool named `mcp__<server>` is the adapter's namespace proxy for one server; a tool
# named `mcp__<server>__<tool>` is the same idea one level down. The gateway tool is
# named plain `mcp` and lists what it offers in its description.
_MCP_TOOL = re.compile(r"^mcp__([A-Za-z0-9_.-]+?)(?:__.*)?$")
_GATEWAY_SERVERS = re.compile(r"^Servers:\s*(.+)$", re.MULTILINE)


@dataclass(frozen=True)
class Server:
    """One configured server and the file that names it."""

    name: str
    source: str


@dataclass(frozen=True)
class Loaded:
    """What one pane's session was handed, and when its prompt was built."""

    servers: tuple[str, ...] = ()
    frozen_at: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class PaneTools:
    """One pane: what it loaded, what the config now names, and the difference."""

    loaded: Loaded
    configured: list[Server] = field(default_factory=list)
    missing: tuple[str, ...] = ()
    extra: tuple[str, ...] = ()

    @property
    def stale(self) -> bool:
        return bool(self.missing or self.extra)

    def sources_of(self, names: tuple[str, ...]) -> str:
        wanted = set(names)
        files: list[str] = []
        for server in self.configured:
            if server.name in wanted and server.source not in files:
                files.append(server.source)
        return ", ".join(files)


def configured(home: str | Path = PI_HOME, roots: Sequence[str] | None = None) -> list[Server]:
    """Every MCP server the config names for a folder, project entries last.

    A project file that repeats a global name replaces it, because that is what the
    session would get: the project's definition is the one that runs.
    """
    found: dict[str, Server] = {}
    base = Path(home)
    for name in GLOBAL_CONFIG_FILES:
        for server_name in _servers_in(base / name):
            found[server_name] = Server(server_name, _label(base / name))
    for root in roots or ():
        for relative in PROJECT_CONFIG_FILES:
            path = Path(root) / relative
            for server_name in _servers_in(path):
                found[server_name] = Server(server_name, _label(path))
    return sorted(found.values(), key=lambda server: server.name)


def _servers_in(path: Path) -> list[str]:
    """The `mcpServers` names in one file. A missing or broken file names none."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return []
    if not isinstance(payload, dict):
        return []
    servers = payload.get("mcpServers")
    if not isinstance(servers, dict):
        return []
    return [str(name) for name in servers]


def _label(path: Path) -> str:
    """A file as a person reads it: `~/...` under the home, else the path."""
    try:
        return "~/" + str(Path(path).relative_to(Path.home())).replace("\\", "/")
    except ValueError:
        return str(path)


def loaded(session_path: str | Path | None) -> Loaded:
    """What one session was handed, from the newest system prompt it recorded.

    A session records a system prompt each time its prompt is rebuilt, so the newest
    one is the tool list the pane is working with now, not the one it started with.
    A session file that cannot be read is reported as unknown rather than as empty:
    "it has none" and "nobody looked" are different facts.
    """
    if not session_path:
        return Loaded(note="no session file to read")
    path = Path(session_path)
    if not path.is_file():
        return Loaded(note=f"its session file is missing ({path})")
    servers: set[str] = set()
    frozen_at: str | None = None
    seen = False
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                # The prompt is one long record per rebuild; parse only those, and keep
                # the last, which is what the pane is using now.
                if '"toolsAdded"' not in line and '"sections"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                message = record.get("message") if isinstance(record, dict) else None
                if not isinstance(message, dict) or message.get("role") != "system":
                    continue
                tools = message.get("toolsAdded")
                if not isinstance(tools, list):
                    continue
                seen = True
                servers = _servers_of(tools)
                frozen_at = str(record.get("timestamp") or "") or None
    except OSError as exc:
        return Loaded(note=f"its session file could not be read ({exc})")
    if not seen:
        return Loaded(
            frozen_at=frozen_at,
            note="its session file records no prompt with a tool list",
        )
    return Loaded(servers=tuple(sorted(servers)), frozen_at=frozen_at)


def _servers_of(tools: list[object]) -> set[str]:
    """Every MCP server named by one tool list: namespaced tools and the gateway."""
    servers: set[str] = set()
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "")
        match = _MCP_TOOL.match(name)
        if match:
            servers.add(match.group(1))
            continue
        if name == "mcp":
            description = str(tool.get("description") or "")
            listed = _GATEWAY_SERVERS.search(description)
            if listed:
                servers.update(
                    part.strip() for part in listed.group(1).split(",") if part.strip()
                )
    return servers


def compare(
    loaded_tools: Loaded,
    configured_servers: list[Server],
) -> PaneTools:
    """Line up one pane's servers with the config: what it lacks, what it kept.

    A session that could not be read is left out of the comparison rather than
    counted as empty: claiming a pane is behind the config when nobody could read its
    tools is the kind of guess this check exists to stop.
    """
    if loaded_tools.note and not loaded_tools.servers:
        return PaneTools(loaded=loaded_tools, configured=list(configured_servers))
    have = set(loaded_tools.servers)
    want = {server.name for server in configured_servers}
    return PaneTools(
        loaded=loaded_tools,
        configured=configured_servers,
        missing=tuple(sorted(want - have)),
        extra=tuple(sorted(have - want)),
    )
