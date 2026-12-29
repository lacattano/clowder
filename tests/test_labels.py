"""Repair herdr pane labels from the state agent mapping."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from clowder import cli
from clowder.state import StateStore
from tests.support import (
    clean_env,
    make_mux_launcher,
    write_config,
    write_fake_state,
)


class LabelRepairTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "ws" / "myrepo"
        self.repo.mkdir(parents=True)
        self.other = self.root / "ws" / "other"
        self.other.mkdir(parents=True)
        self.state = self.root / "state.json"
        self.mux_state = self.root / "mux-state.json"
        self.log = self.root / "calls.jsonl"
        self.launcher = make_mux_launcher(self.root / "bin")
        self.config = write_config(
            self.root / "clowder.config.toml",
            workspace={"root": str(self.root / "ws")},
            mux={"bin": str(self.launcher)},
            sessions={"root": str(self.root / "sessions")},
            state={"path": str(self.state)},
            front_door={"name": "topcat"},
        )

    def cli(self, *args: str):
        out, err = io.StringIO(), io.StringIO()
        env = {
            "CLOWDER_FAKE_STATE": str(self.mux_state),
            "CLOWDER_FAKE_LOG": str(self.log),
            "CLOWDER_FAKE_SESSION_DIR": str(self.root / "sessions"),
        }
        with (
            clean_env(**env),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(["--config", str(self.config), *args])
        return code, out.getvalue(), err.getvalue()

    def record(
        self, name: str, pane_id: str | None, cwd: str | None, *, ready: bool = True
    ) -> None:
        store = StateStore(self.state)
        rec: dict[str, object] = {
            "name": name,
            "pane_id": pane_id,
            "cwd": cwd,
            "session_file": str(self.root / "sessions" / f"{name}.jsonl"),
            "role": "maker",
            "skill": None,
            "ready": ready,
            "ready_mode": "session",
            "ready_reason": "test",
            "ack": None,
            "at": "2026-12-27T00:00:00Z",
        }
        store.set_agent_record(name, rec)
        store.save()

    def seed_mux(
        self,
        agents: list[dict[str, object]],
        panes: dict[str, object] | None = None,
    ) -> None:
        write_fake_state(self.mux_state, agents=agents, panes=panes)

    def fake_agents(self) -> list[dict[str, object]]:
        return list(json.loads(self.mux_state.read_text(encoding="utf-8"))["agents"])

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_missing_label_is_repaired_from_the_pane_mapping(self) -> None:
        session = str(self.root / "sessions" / "tancat-maker-2.jsonl")
        self.seed_mux(
            [],
            panes={
                "w9:pH": {
                    "cwd": str(self.repo),
                    "status": "idle",
                    "agent": "pi",
                    "session_file": session,
                }
            },
        )
        self.record("tancat-maker-2", "w9:pH", str(self.repo))

        code, out, err = self.cli("agents", "--repair", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        repaired = payload["label_repair"]["repaired"]
        self.assertEqual(len(repaired), 1)
        self.assertEqual(repaired[0]["pane_id"], "w9:pH")
        self.assertEqual(repaired[0]["name"], "tancat-maker-2")
        self.assertIsNone(repaired[0]["previous"])
        self.assertEqual(payload["label_repair"]["left"], [])

        agents = self.fake_agents()
        self.assertEqual(
            [(a["name"], a["pane_id"]) for a in agents], [("tancat-maker-2", "w9:pH")]
        )
        self.assertEqual(agents[0]["session_file"], session)
        self.assertTrue(
            any(
                c[:3] == ["agent", "rename", "w9:pH"] and c[3:] == ["tancat-maker-2"]
                for c in self.calls()
            )
        )

    def test_wrong_label_is_renamed_to_the_state_name(self) -> None:
        self.seed_mux(
            [
                {
                    "name": "stale-name",
                    "pane_id": "w9:p1",
                    "cwd": str(self.repo),
                    "status": "idle",
                    "session_file": str(self.root / "sessions" / "maker.jsonl"),
                }
            ]
        )
        self.record("maker", "w9:p1", str(self.repo))

        code, out, err = self.cli("agents", "--repair")
        self.assertEqual(code, 0, err)
        self.assertIn("repaired label: w9:p1 -> maker (was stale-name)", out)
        agents = self.fake_agents()
        self.assertEqual(agents[0]["name"], "maker")

    def test_duplicate_live_name_is_never_overwritten(self) -> None:
        self.seed_mux(
            [
                {
                    "name": "maker",
                    "pane_id": "w9:p9",
                    "cwd": str(self.other),
                    "status": "idle",
                    "session_file": str(self.root / "sessions" / "other.jsonl"),
                }
            ],
            panes={
                "w9:pH": {
                    "cwd": str(self.repo),
                    "status": "idle",
                    "agent": "pi",
                    "session_file": str(self.root / "sessions" / "maker.jsonl"),
                }
            },
        )
        self.record("maker", "w9:pH", str(self.repo))

        code, out, err = self.cli("agents", "--repair", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["label_repair"]["repaired"], [])
        left = payload["label_repair"]["left"]
        self.assertEqual(len(left), 1)
        self.assertEqual(left[0]["pane_id"], "w9:pH")
        self.assertIn("already used", left[0]["reason"])
        self.assertIn("w9:p9", left[0]["reason"])

        agents = self.fake_agents()
        self.assertEqual([(a["name"], a["pane_id"]) for a in agents], [("maker", "w9:p9")])
        self.assertFalse(any(c[:2] == ["agent", "rename"] for c in self.calls()))

    def test_detached_pane_with_no_agent_is_left_alone(self) -> None:
        self.seed_mux(
            [],
            panes={
                "w9:pD": {
                    "cwd": str(self.repo),
                    "status": "idle",
                }
            },
        )
        self.record("maker", "w9:pD", str(self.repo))

        code, out, err = self.cli("agents", "--repair", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["label_repair"]["repaired"], [])
        left = payload["label_repair"]["left"]
        self.assertEqual(len(left), 1)
        self.assertEqual(left[0]["pane_id"], "w9:pD")
        self.assertIn("no agent is detected", left[0]["reason"])
        self.assertFalse(any(c[:2] == ["agent", "rename"] for c in self.calls()))

    def test_folder_is_the_tie_break_when_the_pane_id_is_gone(self) -> None:
        self.seed_mux(
            [],
            panes={
                "w9:pN": {
                    "cwd": str(self.repo),
                    "status": "idle",
                    "agent": "pi",
                    "session_file": str(self.root / "sessions" / "maker.jsonl"),
                }
            },
        )
        self.record("maker", "w9:OLD", str(self.repo))

        code, out, err = self.cli("agents", "--repair", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        repaired = payload["label_repair"]["repaired"]
        self.assertEqual(len(repaired), 1)
        self.assertEqual(repaired[0]["pane_id"], "w9:pN")
        self.assertEqual(repaired[0]["name"], "maker")

    def test_agents_without_repair_is_still_read_only(self) -> None:
        self.seed_mux(
            [],
            panes={
                "w9:pH": {
                    "cwd": str(self.repo),
                    "status": "idle",
                    "agent": "pi",
                    "session_file": str(self.root / "sessions" / "maker.jsonl"),
                }
            },
        )
        self.record("maker", "w9:pH", str(self.repo))

        code, out, err = self.cli("agents", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertIsNone(payload["label_repair"])
        self.assertFalse(any(c[:2] == ["agent", "rename"] for c in self.calls()))

    def test_ensure_repairs_a_missing_label_before_choosing_an_agent(self) -> None:
        session = str(self.root / "sessions" / "myrepo-maker.jsonl")
        Path(session).parent.mkdir(parents=True, exist_ok=True)
        Path(session).write_text("", encoding="utf-8")
        self.seed_mux(
            [],
            panes={
                "w9:pH": {
                    "cwd": str(self.repo),
                    "status": "idle",
                    "agent": "pi",
                    "session_file": session,
                }
            },
        )
        self.record("myrepo-maker", "w9:pH", str(self.repo))

        code, out, err = self.cli("ensure", "myrepo", "--role", "maker")
        self.assertEqual(code, 0, err)
        self.assertIn("already live", out)
        self.assertIn("repaired label: w9:pH -> myrepo-maker", err)
        self.assertEqual(
            [(a["name"], a["pane_id"]) for a in self.fake_agents()],
            [("myrepo-maker", "w9:pH")],
        )

    def test_start_repairs_labels_automatically_and_reports_them(self) -> None:
        self.seed_mux(
            [],
            panes={
                "w9:pH": {
                    "cwd": str(self.repo),
                    "status": "idle",
                    "agent": "pi",
                    "session_file": str(self.root / "sessions" / "maker.jsonl"),
                }
            },
        )
        self.record("maker", "w9:pH", str(self.repo))

        code, out, err = self.cli("start", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["label_repair"]["repaired"][0]["name"], "maker")
        self.assertEqual(self.fake_agents()[0]["name"], "maker")


if __name__ == "__main__":
    unittest.main()
