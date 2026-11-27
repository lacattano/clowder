"""The toolset check: config against what a pane was actually handed.

The point of the module is a question a person asks out loud - "why has that pane got
no browser?" - so these tests pin the answer, not the plumbing: which file names a
server, which record in a session says what the pane got, and what the difference
reads like.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from clowder import toolset


def write(path: Path, servers: list[str] | None = None, *, raw: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if raw is not None:
        path.write_text(raw, encoding="utf-8")
        return
    path.write_text(
        json.dumps(
            {"mcpServers": {name: {"url": "https://example.invalid"} for name in servers or []}}
        ),
        encoding="utf-8",
    )


def prompt(tools: list[dict[str, str]], *, at: str = "2026-11-20T09:00:00Z") -> str:
    record = {
        "type": "message",
        "timestamp": at,
        "message": {"role": "system", "content": "", "toolsAdded": tools},
    }
    return json.dumps(record) + "\n"


def namespaced(*servers: str) -> list[dict[str, str]]:
    return [{"name": f"mcp__{server}", "description": ""} for server in servers]


class ConfiguredTest(unittest.TestCase):
    def test_the_global_and_adapter_files_are_both_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "pi"
            write(home / "mcp.json", ["cloudflare"])
            write(home / "mcp-adapter.json", ["creem"])
            self.assertEqual(
                [s.name for s in toolset.configured(home)], ["cloudflare", "creem"]
            )
            sources = {s.name: s.source for s in toolset.configured(home)}
            self.assertIn("mcp.json", sources["cloudflare"])
            self.assertIn("mcp-adapter.json", sources["creem"])

    def test_a_project_file_adds_servers_and_wins_on_a_shared_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "pi"
            repo = Path(tmp) / "repo"
            write(home / "mcp.json", ["cloudflare", "creem"])
            write(repo / ".mcp.json", ["playwright", "cloudflare"])
            configured = {s.name: s for s in toolset.configured(home, [str(repo)])}
            self.assertEqual(sorted(configured), ["cloudflare", "creem", "playwright"])
            self.assertIn(".mcp.json", configured["cloudflare"].source, "the project wins")

    def test_both_project_spellings_are_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "pi"
            repo = Path(tmp) / "repo"
            write(repo / ".pi" / "mcp.json", ["academic-mcp"])
            self.assertEqual(
                [s.name for s in toolset.configured(home, [str(repo)])], ["academic-mcp"]
            )

    def test_a_missing_or_broken_file_names_no_servers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "pi"
            write(home / "mcp.json", raw="{not json")
            self.assertEqual(toolset.configured(home), [])
            self.assertEqual(toolset.configured(Path(tmp) / "nothing"), [])


class LoadedTest(unittest.TestCase):
    def test_an_adapter_tool_names_its_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            path.write_text(prompt(namespaced("creem")), encoding="utf-8")
            loaded = toolset.loaded(path)
            self.assertEqual(loaded.servers, ("creem",))
            self.assertEqual(loaded.frozen_at, "2026-11-20T09:00:00Z")

    def test_a_namespaced_tool_one_level_down_names_its_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            path.write_text(
                prompt([{"name": "mcp__creem__create_checkout", "description": ""}]),
                encoding="utf-8",
            )
            self.assertEqual(toolset.loaded(path).servers, ("creem",))

    def test_the_gateway_description_names_the_servers_it_offers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            path.write_text(
                prompt(
                    [
                        {
                            "name": "mcp",
                            "description": (
                                "MCP gateway...\n\nServers: cloudflare, creem\n\nUsage:"
                            ),
                        }
                    ]
                ),
                encoding="utf-8",
            )
            self.assertEqual(toolset.loaded(path).servers, ("cloudflare", "creem"))

    def test_the_newest_prompt_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            path.write_text(
                prompt(namespaced("creem"), at="2026-11-01T09:00:00Z")
                + prompt(namespaced("creem", "cloudflare"), at="2026-11-27T18:00:00Z"),
                encoding="utf-8",
            )
            loaded = toolset.loaded(path)
            self.assertEqual(loaded.servers, ("cloudflare", "creem"))
            self.assertEqual(loaded.frozen_at, "2026-11-27T18:00:00Z", "the newest rebuild")

    def test_a_missing_file_is_unknown_not_empty(self) -> None:
        self.assertIn("no session file", toolset.loaded(None).note or "")
        self.assertIn("missing", toolset.loaded("C:/nowhere/s.jsonl").note or "")

    def test_a_session_with_no_tool_list_says_so(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            path.write_text(json.dumps({"type": "session", "id": "x"}) + "\n", encoding="utf-8")
            loaded = toolset.loaded(path)
            self.assertEqual(loaded.servers, ())
            self.assertIn("no prompt with a tool list", loaded.note or "")


class CompareTest(unittest.TestCase):
    def test_a_server_added_after_the_prompt_is_missing(self) -> None:
        configured = [toolset.Server("cloudflare", "~/.pi/agent/mcp.json")]
        tools = toolset.compare(toolset.Loaded(servers=("creem",)), configured)
        self.assertTrue(tools.stale)
        self.assertEqual(tools.missing, ("cloudflare",))
        self.assertIn("mcp.json", tools.sources_of(tools.missing))

    def test_a_server_the_config_dropped_is_extra(self) -> None:
        configured = [toolset.Server("creem", "~/.pi/agent/mcp-adapter.json")]
        tools = toolset.compare(toolset.Loaded(servers=("creem", "playwright")), configured)
        self.assertTrue(tools.stale)
        self.assertEqual(tools.extra, ("playwright",))

    def test_a_matching_pane_is_not_stale(self) -> None:
        configured = [toolset.Server("cloudflare", "x")]
        tools = toolset.compare(toolset.Loaded(servers=("cloudflare",)), configured)
        self.assertFalse(tools.stale)


if __name__ == "__main__":
    unittest.main()
