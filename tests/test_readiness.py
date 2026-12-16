"""The ready handshake: a new agent is dispatched to only after it answers."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from clowder import gitcmd
from clowder.cli import NEEDS_HUMAN, main
from tests.support import clean_env, make_mux_launcher, write_config, write_fake_state


class ReadyHandshakeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "ws"
        self.repo = self.workspace / "myrepo"
        self.repo.mkdir(parents=True)
        gitcmd.run_git(self.repo, "init", "-b", "main")
        gitcmd.run_git(self.repo, "config", "user.email", "test@example.com")
        gitcmd.run_git(self.repo, "config", "user.name", "Test")
        (self.repo / "readme.md").write_text("hello\n", encoding="utf-8")
        gitcmd.run_git(self.repo, "add", "readme.md")
        gitcmd.run_git(self.repo, "commit", "-m", "first")
        self.launcher = make_mux_launcher(self.root / "bin")
        self.state = self.root / "state.json"
        self.mux_state = self.root / "mux-state.json"
        write_fake_state(self.mux_state, agents=[], panes={})
        self.sessions = self.root / "sessions"
        self.log = self.root / "calls.jsonl"

    def config(self, *, bus: bool = False) -> Path:
        sections: dict[str, object] = {
            "workspace": {"root": str(self.workspace)},
            "mux": {"bin": str(self.launcher)},
            "state": {"path": str(self.state)},
        }
        if bus:
            sections["bus"] = {
                "send_argv": [str(self.launcher), "bus", "send", "{agent}", "{brief}"],
                "peers_argv": [str(self.launcher), "bus", "peers"],
                "read_argv": [str(self.launcher), "bus", "read", "{agent}"],
            }
        return write_config(self.root / "clowder.config.toml", **sections)

    def env(self, **extra: object) -> dict[str, object]:
        base: dict[str, object] = {
            "CLOWDER_FAKE_STATE": str(self.mux_state),
            "CLOWDER_FAKE_SESSION_DIR": str(self.sessions),
            "CLOWDER_FAKE_LOG": str(self.log),
        }
        base.update(extra)
        return base

    def cli(self, config: Path, *args: str, env: dict[str, object] | None = None):
        out, err = io.StringIO(), io.StringIO()
        with (
            clean_env(**(env or {})),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main(["--config", str(config), *args])
        return code, out.getvalue(), err.getvalue()

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def tasks(self) -> dict[str, object]:
        if not self.state.exists():
            return {}
        return json.loads(self.state.read_text(encoding="utf-8")).get("tasks", {})

    def agent_record(self, name: str) -> dict[str, object]:
        payload = json.loads(self.state.read_text(encoding="utf-8"))
        return payload.get("agents", {}).get(name, {})

    # -- the bus handshake -------------------------------------------------

    def test_an_agent_that_acks_is_ready_and_can_be_dispatched_to(self) -> None:
        config = self.config(bus=True)
        env = self.env(CLOWDER_FAKE_BUS="joined")
        code, out, err = self.cli(
            config, "ensure", "myrepo", "--role", "maker", "--timeout", "3", env=env
        )
        self.assertEqual(code, 0, err)
        self.assertIn(
            "agent myrepo-maker is ready (session up, role skill loaded, on the bus)", out
        )
        prompts = [c for c in self.calls() if c[:2] == ["agent", "prompt"]]
        self.assertTrue(prompts, "the role skill line was the first prompt")
        self.assertIn("/skill:maker", prompts[0][3])
        self.assertIn("ready myrepo-maker", prompts[0][3])
        record = self.agent_record("myrepo-maker")
        self.assertIs(record["ready"], True)
        self.assertEqual(record["ready_mode"], "bus")
        self.assertEqual(record["skill"], "maker")

        worktree = str(self.repo / ".worktrees" / "myrepo-maker")
        self.log.unlink()
        code, out, err = self.cli(
            config,
            "dispatch",
            "myrepo-maker",
            "myrepo",
            "ship: add the refund page",
            "--worktree",
            worktree,
            env=env,
        )
        self.assertEqual(code, 0, err)
        self.assertIn("sent to myrepo-maker", out)
        self.assertFalse(
            [c for c in self.calls() if c[:2] == ["agent", "prompt"]],
            "bus dispatch does not touch the prompt path",
        )

    def test_one_that_never_acks_times_out_and_stays_not_ready(self) -> None:
        config = self.config(bus=True)
        env = self.env(CLOWDER_FAKE_BUS="joined", CLOWDER_FAKE_NO_ACK="1")
        code, out, err = self.cli(
            config, "ensure", "myrepo", "--role", "maker", "--timeout", "0.3", env=env
        )
        self.assertEqual(code, NEEDS_HUMAN)
        message = out + err
        self.assertIn("agent myrepo-maker is not ready yet", message)
        self.assertIn("no acknowledgement", message)
        record = self.agent_record("myrepo-maker")
        self.assertIs(record["ready"], False)
        self.assertEqual(record["ready_mode"], "bus")

        before = len(self.tasks())
        self.log.unlink(missing_ok=True)
        code, _, err = self.cli(
            config,
            "dispatch",
            "myrepo-maker",
            "myrepo",
            "ship: add the refund page",
            "--worktree",
            str(self.repo / ".worktrees" / "myrepo-maker"),
            env=env,
        )
        self.assertEqual(code, 2)
        self.assertIn("agent myrepo-maker is not ready yet (no session / not on the bus)", err)
        self.assertIn("no acknowledgement", err)
        self.assertEqual(len(self.tasks()), before)
        self.assertFalse([c for c in self.calls() if c[:2] == ["bus", "send"]])

        code, _, err = self.cli(
            config,
            "dispatch",
            "myrepo-maker",
            "myrepo",
            "ship: add the refund page",
            "--worktree",
            str(self.repo / ".worktrees" / "myrepo-maker"),
            "--force",
            env=env,
        )
        self.assertEqual(code, 2, "--force is not a path around readiness")
        self.assertIn("agent myrepo-maker is not ready yet (no session / not on the bus)", err)

    def test_ensure_retries_an_unready_agent_and_records_ready(self) -> None:
        config = self.config(bus=True)
        joined = self.env(CLOWDER_FAKE_BUS="joined")
        code, _, _ = self.cli(
            config,
            "ensure",
            "myrepo",
            "--role",
            "maker",
            "--timeout",
            "0.2",
            env={**joined, "CLOWDER_FAKE_NO_ACK": "1"},
        )
        self.assertEqual(code, NEEDS_HUMAN)
        self.assertIs(self.agent_record("myrepo-maker")["ready"], False)

        code, out, err = self.cli(
            config, "ensure", "myrepo", "--role", "maker", "--timeout", "2", env=joined
        )
        self.assertEqual(code, 0, err)
        self.assertIn("agent myrepo-maker is ready", out)
        self.assertIn("already live", out)
        self.assertIs(self.agent_record("myrepo-maker")["ready"], True)

    # -- the no-bus fallback ----------------------------------------------

    def test_without_a_bus_the_session_file_and_readable_box_make_it_ready(self) -> None:
        config = self.config(bus=False)
        env = self.env()
        code, out, err = self.cli(
            config, "ensure", "myrepo", "--role", "researcher", "--timeout", "3", env=env
        )
        self.assertEqual(code, 0, err)
        self.assertIn("agent myrepo-researcher is ready", out)
        self.assertIn("session up", out)
        prompts = [c for c in self.calls() if c[:2] == ["agent", "prompt"]]
        self.assertIn("/skill:researcher", prompts[0][3])
        self.assertTrue((self.sessions / "myrepo-researcher.jsonl").is_file())
        record = self.agent_record("myrepo-researcher")
        self.assertIs(record["ready"], True)
        self.assertEqual(record["ready_mode"], "session")

    def test_without_a_session_file_the_fallback_times_out_not_ready(self) -> None:
        config = self.config(bus=False)
        env = self.env(CLOWDER_FAKE_NO_SESSION="1")
        code, out, err = self.cli(
            config, "ensure", "myrepo", "--role", "maker", "--timeout", "0.3", env=env
        )
        self.assertEqual(code, NEEDS_HUMAN)
        message = out + err
        self.assertIn("agent myrepo-maker is not ready yet", message)
        self.assertIn("session file", message)
        self.assertIs(self.agent_record("myrepo-maker")["ready"], False)

    def test_unreadable_input_box_stops_the_fallback(self) -> None:
        config = self.config(bus=False)
        env = self.env(CLOWDER_FAKE_INPUT_FAIL="1")
        code, out, err = self.cli(
            config, "ensure", "myrepo", "--role", "maker", "--timeout", "0.3", env=env
        )
        self.assertEqual(code, NEEDS_HUMAN)
        self.assertIn("input box could not be read", out + err)
        self.assertIs(self.agent_record("myrepo-maker")["ready"], False)

    # -- forced dispatch still submits ------------------------------------

    def test_forced_dispatch_to_an_unreadable_box_still_submits_the_brief(self) -> None:
        config = self.config(bus=False)
        session = self.root / "sessions" / "stateless.jsonl"
        session.parent.mkdir(parents=True, exist_ok=True)
        session.write_text("", encoding="utf-8")
        env = self.env(
            CLOWDER_FAKE_INPUT_FAIL="1",
            CLOWDER_FAKE_CWD=str(self.repo),
            CLOWDER_FAKE_SESSION=str(session),
        )
        code, out, err = self.cli(
            config,
            "dispatch",
            "maker",
            "myrepo",
            "scout: look at the page",
            "--shape",
            "scout",
            "--force",
            env=env,
        )
        self.assertEqual(code, 0, err)
        self.assertIn("sent to maker", out)
        prompts = [c for c in self.calls() if c[:2] == ["agent", "prompt"]]
        self.assertEqual(len(prompts), 1)
        task = next(iter(self.tasks().values()))
        self.assertEqual(task["status"], "dispatched")
        self.assertIn("look at the page", task["mux_argv"][-1])
        self.assertEqual(task["mux_argv"][:2], [str(self.launcher), "agent"])

    def test_dispatch_refuses_an_agent_with_no_session_without_input_box_warning(self) -> None:
        config = self.config(bus=False)
        env = self.env(CLOWDER_FAKE_NO_SESSION="1", CLOWDER_FAKE_INPUT_FAIL="1")
        code, _, _ = self.cli(
            config, "ensure", "myrepo", "--role", "maker", "--timeout", "0.2", env=env
        )
        self.assertEqual(code, NEEDS_HUMAN)
        self.assertIs(self.agent_record("myrepo-maker")["ready"], False)
        code, _, err = self.cli(
            config,
            "dispatch",
            "myrepo-maker",
            "myrepo",
            "ship: look at the page",
            "--worktree",
            str(self.repo / ".worktrees" / "myrepo-maker"),
            env=env,
        )
        self.assertEqual(code, 2)
        self.assertIn("agent myrepo-maker is not ready yet (no session / not on the bus)", err)
        self.assertNotIn("cannot read", err)


if __name__ == "__main__":
    unittest.main()
