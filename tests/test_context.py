"""Context cleanup: the safe boundary, the live signal, and the manual command."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from clowder import cli, gitcmd
from clowder.config import load_config
from clowder.errors import ConfigError
from tests.support import (
    clean_env,
    default_usage,
    make_mux_launcher,
    write_config,
    write_fake_state,
    write_session,
)


class ContextTestBase(unittest.TestCase):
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

        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.state = self.root / "state.json"
        self.context_dir = self.root / "context"
        self.launcher = make_mux_launcher(self.root / "bin")
        self.mux_state = self.root / "mux-state.json"
        self.config = write_config(
            self.root / "clowder.config.toml",
            workspace={"root": str(self.workspace)},
            mux={"bin": str(self.launcher)},
            sessions={"root": str(self.sessions)},
            state={"path": str(self.state)},
            front_door={"name": "topcat"},
        )

    def cli(self, *args: str, env: dict[str, object] | None = None):
        out, err = io.StringIO(), io.StringIO()
        with (
            clean_env(**(env or {})),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(["--config", str(self.config), *args])
        return code, out.getvalue(), err.getvalue()

    def make_session(
        self, name: str, tokens: int = 320_000, *, path: Path | None = None
    ) -> Path:
        session = path or (self.sessions / f"{name}.jsonl")
        write_session(
            session,
            str(self.repo),
            [{"text": "done", "usage": default_usage(total=tokens)}],
            session_id=f"{name}-session",
        )
        return session

    def seed(self, agents: list[dict[str, object]]) -> None:
        write_fake_state(self.mux_state, agents=agents)

    def env(self, **extra: object) -> dict[str, object]:
        return {
            "CLOWDER_FAKE_STATE": str(self.mux_state),
            "CLOWDER_FAKE_SESSION_DIR": str(self.sessions),
            "CLOWDER_CONTEXT_DIR": str(self.context_dir),
            **extra,
        }

    def seed_worker(self, name: str = "maker", *, tokens: int = 320_000, **extra):
        session = self.make_session(name, tokens)
        agent = {
            "name": name,
            "pane_id": "w9:p1",
            "cwd": str(self.repo),
            "status": extra.pop("status", "idle"),
            "session_file": str(session),
        }
        self.seed([agent])
        return session, agent

    def seed_front_door(self, name: str = "topcat", *, tokens: int = 320_000):
        session = self.make_session(name, tokens, path=self.root / "topcat.jsonl")
        agent = {
            "name": name,
            "pane_id": "w9:p9",
            "cwd": str(self.repo),
            "status": "idle",
            "session_file": str(session),
        }
        self.seed([agent])
        return session, agent

    def log_calls(self, log: Path) -> list[list[str]]:
        return [
            json.loads(line)
            for line in log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_context_defaults_are_off_limits_until_a_boundary_and_tunable(self) -> None:
        path = write_config(self.root / "clowder.config.toml")
        config = load_config(path)
        self.assertTrue(config.context_enabled)
        self.assertEqual(config.context_threshold_tokens, 250_000)
        self.assertEqual(config.front_door_context_threshold, 250_000)
        self.assertEqual(config.context_timeout_seconds, 120.0)

    def test_context_section_tunes_thresholds_timeout_and_front_door(self) -> None:
        path = write_config(
            self.root / "clowder.config.toml",
            context={
                "enabled": False,
                "threshold_tokens": 150000,
                "front_door_threshold_tokens": 300000,
                "timeout_seconds": 45,
            },
        )
        config = load_config(path)
        self.assertFalse(config.context_enabled)
        self.assertEqual(config.context_threshold_tokens, 150_000)
        self.assertEqual(config.front_door_context_threshold, 300_000)
        self.assertEqual(config.context_timeout_seconds, 45.0)

    def test_bad_context_values_are_refused(self) -> None:
        for body, piece in (
            ({"enabled": "yes"}, "context.enabled"),
            ({"threshold_tokens": -1}, "context.threshold_tokens"),
            ({"threshold_tokens": True}, "context.threshold_tokens"),
            ({"front_door_threshold_tokens": "big"}, "front_door_threshold_tokens"),
            ({"timeout_seconds": 0}, "timeout_seconds"),
            ({"unknown_key": 1}, "unknown context keys"),
        ):
            path = write_config(self.root / "bad.toml", context=body)
            with self.assertRaises(ConfigError) as caught:
                load_config(path)
            self.assertIn(piece, str(caught.exception))


class UsageTest(ContextTestBase):
    def test_session_jsonl_fallback_reads_the_last_assistant_usage(self) -> None:
        session = self.make_session("maker", 320_000)
        from clowder import context

        reading = context.read_context_usage(self.state, session)
        self.assertEqual(reading.tokens, 320_000)
        self.assertEqual(reading.source, "session-jsonl")

    def test_extension_sidecar_is_preferred_and_must_match_the_session(self) -> None:
        session = self.make_session("maker", 100_000)
        from clowder import context

        self.context_dir.mkdir(parents=True, exist_ok=True)
        sid = context.session_id(session)
        assert sid
        (self.context_dir / f"{sid}.usage.json").write_text(
            json.dumps(
                {
                    "session_file": str(session),
                    "session_id": sid,
                    "tokens": 400_000,
                    "context_window": 1_000_000,
                    "percent": 40,
                }
            ),
            encoding="utf-8",
        )
        reading = context.read_context_usage(self.state, session)
        self.assertEqual(reading.tokens, 400_000)
        self.assertEqual(reading.source, "extension")

        # A sidecar naming another session must not be trusted.
        (self.context_dir / f"{sid}.usage.json").write_text(
            json.dumps({"session_file": str(self.root / "other.jsonl"), "tokens": 999}),
            encoding="utf-8",
        )
        reading = context.read_context_usage(self.state, session)
        self.assertEqual(reading.tokens, 100_000)
        self.assertEqual(reading.source, "session-jsonl")

    def test_after_compaction_the_jsonl_fallback_estimates_from_summary_and_kept(self) -> None:
        session = self.make_session("maker", 320_000)
        from clowder import context

        with open(session, "a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "type": "compaction",
                        "id": "cmp",
                        "parentId": "turn0",
                        "timestamp": "2026-12-27T00:00:00.000Z",
                        "summary": "short summary",
                        "firstKeptEntryId": "sys",
                        "tokensBefore": 320_000,
                    }
                )
                + "\n"
            )
        reading = context.read_session_context(session)
        self.assertEqual(reading.source, "session-jsonl-estimated")
        self.assertIsNotNone(reading.tokens)
        assert reading.tokens is not None
        self.assertLess(reading.tokens, 320_000)


class BoundaryTest(ContextTestBase):
    def test_open_step_refuses_before_any_keys_are_sent(self) -> None:
        self.seed_worker(tokens=20_000)
        # A dispatched step on the agent is open.
        code, _, err = self.cli(
            "dispatch",
            "maker",
            "myrepo",
            "scout: wait",
            "--shape",
            "scout",
            "--worktree",
            str(self.repo),
            env=self.env(),
        )
        self.assertEqual(code, 0, err)

        log = self.root / "calls.jsonl"
        code, out, err = self.cli(
            "agent",
            "compact",
            "maker",
            "--timeout",
            "0.5",
            env=self.env(CLOWDER_FAKE_LOG=str(log)),
        )
        self.assertEqual(code, 1)
        self.assertIn("open step", out + err)
        calls = self.log_calls(log) if log.exists() else []
        self.assertFalse(any(call[:3] == ["agent", "send-keys", "maker"] for call in calls))

    def test_uncommitted_work_refuses(self) -> None:
        self.seed_worker()
        (self.repo / "scratch.txt").write_text("not committed\n", encoding="utf-8")
        code, out, err = self.cli(
            "agent", "compact", "maker", "--timeout", "0.5", env=self.env()
        )
        self.assertEqual(code, 1)
        self.assertIn("uncommitted work", out + err)

    def test_working_agent_refuses(self) -> None:
        self.seed_worker(status="working")
        code, out, err = self.cli(
            "agent", "compact", "maker", "--timeout", "0.5", env=self.env()
        )
        self.assertEqual(code, 1)
        self.assertIn("working", out + err)

    def test_front_door_may_have_a_dirty_worktree_when_idle(self) -> None:
        self.seed_front_door()
        (self.repo / "scratch.txt").write_text("owner work\n", encoding="utf-8")
        code, out, err = self.cli(
            "agent", "compact", "topcat", "--timeout", "2", "--json", env=self.env()
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["action"], "compacted")
        self.assertEqual(payload["tokens_before"], 320_000)
        self.assertLess(payload["tokens_after"], 320_000)


class CompactCommandTest(ContextTestBase):
    def test_compact_reports_before_and_after_and_writes_notice_and_roster(self) -> None:
        self.seed_worker()
        log = self.root / "calls.jsonl"
        code, out, err = self.cli(
            "agent",
            "compact",
            "maker",
            "--timeout",
            "2",
            "--json",
            env=self.env(CLOWDER_FAKE_LOG=str(log)),
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["action"], "compacted")
        self.assertGreaterEqual(payload["tokens_before"], 320_000)
        self.assertIsNotNone(payload["tokens_after"])
        self.assertLess(payload["tokens_after"], 320_000)

        calls = self.log_calls(log)
        key_calls = [call for call in calls if call[:3] == ["agent", "send-keys", "maker"]]
        self.assertEqual(key_calls[0][3:], ["/", "c", "o", "m", "p", "a", "c", "t", "enter"])

        notices = [
            json.loads(line)
            for line in (self.context_dir / "notices.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        self.assertEqual(notices[-1]["agent"], "maker")
        self.assertIn("context compacted", notices[-1]["text"])

        code, roster, err = self.cli("agents", env=self.env())
        self.assertEqual(code, 0, err)
        self.assertIn("CONTEXT", roster)
        self.assertIn("context compacted", roster)

        page = self.root / "board.html"
        code, _, err = self.cli("board", "--live", "--out", str(page), env=self.env())
        self.assertEqual(code, 0, err)
        html = page.read_text(encoding="utf-8")
        self.assertIn("context", html.lower())
        self.assertIn("context compacted", html)

    def test_compact_prefers_the_extension_reading_for_before(self) -> None:
        session, _ = self.seed_worker(tokens=100_000)
        from clowder import context

        self.context_dir.mkdir(parents=True, exist_ok=True)
        sid = context.session_id(session)
        assert sid
        (self.context_dir / f"{sid}.usage.json").write_text(
            json.dumps({"session_file": str(session), "tokens": 400_000}),
            encoding="utf-8",
        )
        code, out, err = self.cli(
            "agent", "compact", "maker", "--timeout", "2", "--json", env=self.env()
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertGreaterEqual(payload["tokens_before"], 400_000)

    def test_compact_fails_without_reset_when_no_reset_is_asked(self) -> None:
        session, _ = self.seed_worker()
        before = session.read_text(encoding="utf-8")
        log = self.root / "calls.jsonl"
        code, out, err = self.cli(
            "agent",
            "compact",
            "maker",
            "--timeout",
            "0.3",
            "--no-reset",
            env=self.env(CLOWDER_FAKE_COMPACT_FAIL="1", CLOWDER_FAKE_LOG=str(log)),
        )
        self.assertEqual(code, 1)
        self.assertIn("compaction failed", out + err)
        self.assertEqual(session.read_text(encoding="utf-8"), before)
        calls = self.log_calls(log)
        self.assertFalse(
            any(
                call[:3] == ["agent", "send-keys", "maker"]
                and call[3:] == ["/", "n", "e", "w", "enter"]
                for call in calls
            )
        )

    def test_compact_failure_falls_back_to_reset_and_restores_the_model(self) -> None:
        session, agent = self.seed_worker()
        # Give the session a distinctive model and thinking level.
        session.write_text(
            "".join(
                json.dumps(record) + "\n"
                for record in [
                    {
                        "type": "session",
                        "version": 3,
                        "id": "maker-session",
                        "cwd": str(self.repo),
                    },
                    {
                        "type": "model_change",
                        "provider": "old-provider",
                        "modelId": "old-model",
                    },
                    {"type": "thinking_level_change", "thinkingLevel": "high"},
                    {
                        "type": "message",
                        "id": "turn0",
                        "timestamp": "2026-12-27T00:00:02.000Z",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "done"}],
                            "stopReason": "stop",
                            "usage": default_usage(total=320_000),
                        },
                    },
                ]
            ),
            encoding="utf-8",
        )
        log = self.root / "calls.jsonl"
        code, out, err = self.cli(
            "agent",
            "compact",
            "maker",
            "--timeout",
            "2",
            "--json",
            env=self.env(
                CLOWDER_FAKE_COMPACT_FAIL="1",
                CLOWDER_FAKE_RESET_PROVIDER="reset-provider",
                CLOWDER_FAKE_RESET_MODEL="reset-model",
                CLOWDER_FAKE_RESET_THINKING="off",
                CLOWDER_FAKE_LOG=str(log),
            ),
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["reset"])
        self.assertEqual(payload["action"], "reset")
        self.assertTrue(payload["model_restored"])
        self.assertEqual(payload["model_before"], "old-provider/old-model (thinking high)")

        from clowder.sessions import read_model

        current = read_model(payload["session_after"])
        self.assertIsNotNone(current)
        assert current is not None
        self.assertEqual(current.provider, "old-provider")
        self.assertEqual(current.model, "old-model")
        self.assertEqual(current.thinking, "high")

        calls = self.log_calls(log)
        typed = []
        for call in calls:
            if call[:3] == ["agent", "send-keys", "maker"]:
                typed.append("".join(" " if key == "space" else key for key in call[3:]))
        self.assertTrue(any(t.startswith("/compact") for t in typed))
        self.assertTrue(any(t.startswith("/model") for t in typed))
        self.assertTrue(any(t.startswith("/thinking") for t in typed))

    def test_compact_refuses_unknown_agent(self) -> None:
        self.seed([])
        code, _, err = self.cli("agent", "compact", "ghost", env=self.env())
        self.assertEqual(code, 2)
        self.assertIn("no live agent named", err)


class WhoamiTest(ContextTestBase):
    def test_whoami_marks_the_front_door_and_worker_boundaries(self) -> None:
        self.seed_worker()
        code, out, err = self.cli(
            "agent", "whoami", "--pane", "w9:p1", "--json", env=self.env()
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["known"])
        self.assertEqual(payload["agent"], "maker")
        self.assertFalse(payload["front_door"])
        self.assertTrue(payload["enabled"])
        self.assertEqual(payload["threshold_tokens"], 250_000)
        self.assertTrue(payload["safe"])
        self.assertEqual(payload["context_dir"], str(self.context_dir))

        self.seed_front_door()
        code, out, err = self.cli(
            "agent", "whoami", "--pane", "w9:p9", "--json", env=self.env()
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["front_door"])
        self.assertEqual(payload["agent"], "topcat")

    def test_whoami_with_settled_ignores_a_stale_working_status(self) -> None:
        self.seed_worker(status="working")
        code, out, err = self.cli(
            "agent", "whoami", "--pane", "w9:p1", "--json", env=self.env()
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["safe"])

        code, out, err = self.cli(
            "agent", "whoami", "--pane", "w9:p1", "--settled", "--json", env=self.env()
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["safe"])

    def test_whoami_disabled_never_allows_compaction(self) -> None:
        self.seed_worker()
        config = write_config(
            self.root / "disabled.toml",
            workspace={"root": str(self.workspace)},
            mux={"bin": str(self.launcher)},
            sessions={"root": str(self.sessions)},
            state={"path": str(self.state)},
            front_door={"name": "topcat"},
            context={"enabled": False},
        )
        out, err = io.StringIO(), io.StringIO()
        with (
            clean_env(**self.env()),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(
                ["--config", str(config), "agent", "whoami", "--pane", "w9:p1", "--json"]
            )
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["enabled"])
        self.assertFalse(payload["safe"])


class DispatchBoundaryTest(ContextTestBase):
    def test_large_idle_worker_is_compacted_before_a_new_dispatch(self) -> None:
        self.seed_worker(tokens=320_000)
        log = self.root / "calls.jsonl"
        code, out, err = self.cli(
            "dispatch",
            "maker",
            "myrepo",
            "ship: next task",
            "--worktree",
            str(self.repo),
            env=self.env(CLOWDER_FAKE_LOG=str(log)),
        )
        self.assertEqual(code, 0, err)
        self.assertIn("compacted", err)
        calls = self.log_calls(log)
        keys_at = next(
            index
            for index, call in enumerate(calls)
            if call[:3] == ["agent", "send-keys", "maker"]
            and call[3:] == ["/", "c", "o", "m", "p", "a", "c", "t", "enter"]
        )
        prompt_at = next(
            index for index, call in enumerate(calls) if call[:2] == ["agent", "prompt"]
        )
        self.assertLess(keys_at, prompt_at)

    def test_small_idle_worker_is_not_compacted_before_dispatch(self) -> None:
        self.seed_worker(tokens=20_000)
        log = self.root / "calls.jsonl"
        code, out, err = self.cli(
            "dispatch",
            "maker",
            "myrepo",
            "ship: next task",
            "--worktree",
            str(self.repo),
            env=self.env(CLOWDER_FAKE_LOG=str(log)),
        )
        self.assertEqual(code, 0, err)
        calls = self.log_calls(log)
        self.assertFalse(any(call[:3] == ["agent", "send-keys", "maker"] for call in calls))


class ExtensionSourceTest(unittest.TestCase):
    def test_context_extension_uses_the_settled_signal_and_quiet_compaction(self) -> None:
        source = (
            Path(__file__).resolve().parent.parent / "extensions" / "context.ts"
        ).read_text(encoding="utf-8")
        self.assertIn('pi.on("agent_settled"', source)
        self.assertIn("getContextUsage", source)
        self.assertIn("ctx.compact", source)
        self.assertIn("hasPendingMessages", source)
        self.assertIn("agent", source)
        self.assertNotIn('pi.on("agent_end"', source)
        self.assertIn("session left untouched", source)


if __name__ == "__main__":
    unittest.main()
