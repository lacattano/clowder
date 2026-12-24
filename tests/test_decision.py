"""Decision records: the schema, the commands, and the waiting list."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from clowder import cli
from clowder.board import BoardData, render_board
from clowder.owner import DECISION, waiting_on_owner
from clowder.state import Decision, Job, StateStore
from tests.support import write_config


class DecisionCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state.json"
        self.config = write_config(
            Path(self.root) / "clowder.config.toml",
            workspace={"root": str(self.root)},
            state={"path": str(self.state)},
        )
        store = StateStore(self.state)
        store.add_job(
            Job(
                id="j-0001",
                label="refund",
                repo="myrepo",
                repo_path=str(self.root / "myrepo"),
                worktree=str(self.root / "myrepo" / ".worktrees" / "maker"),
                branch="task/refund",
                base="main",
                agent="maker",
                created_at="2026-10-26T08:00:00Z",
            )
        )
        store.save()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--config", str(self.config), *args])
        return code, out.getvalue(), err.getvalue()

    def add_decision(self, *extra: str) -> tuple[int, str, str]:
        return self.run_cli(
            "decision",
            "add",
            "--question",
            "14 days or 30?",
            "--option",
            "A: 14 days, costs less",
            "--option",
            "B: 30 days, costs more",
            "--recommend",
            "A",
            "--source",
            "report t-0100",
            *extra,
        )

    def test_add_list_and_answer_round_trip(self) -> None:
        code, out, err = self.add_decision("--job", "j-0001")
        self.assertEqual(code, 0, err)
        self.assertIn("dec-0001", out)
        payload = json.loads(self.state.read_text(encoding="utf-8"))
        record = payload["decisions"]["dec-0001"]
        self.assertEqual(record["question"], "14 days or 30?")
        self.assertEqual(
            record["options"],
            [
                {"label": "A", "effect": "14 days, costs less"},
                {"label": "B", "effect": "30 days, costs more"},
            ],
        )
        self.assertEqual(record["recommendation"], "A")
        self.assertEqual(record["source"], "report t-0100")
        self.assertEqual(record["job"], "j-0001")
        self.assertEqual(record["status"], "open")
        self.assertTrue(record["created_at"])

        code, out, err = self.run_cli("decision", "list", "--open")
        self.assertEqual(code, 0, err)
        self.assertIn("dec-0001 [open] 14 days or 30?", out)
        self.assertIn("- A: 14 days, costs less", out)
        self.assertIn("- B: 30 days, costs more", out)
        self.assertIn("recommendation: A", out)
        self.assertIn("source: report t-0100", out)

        code, out, err = self.run_cli(
            "decision", "answer", "dec-0001", "--word", "14 days", "--by", "topcat"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("answered", out)
        record = json.loads(self.state.read_text(encoding="utf-8"))["decisions"]["dec-0001"]
        self.assertEqual(record["status"], "answered")
        self.assertEqual(record["answer"], "14 days")
        self.assertEqual(record["answered_by"], "topcat")
        self.assertTrue(record["answered_at"])

        code, out, err = self.run_cli("decision", "list", "--open")
        self.assertEqual(code, 0, err)
        self.assertIn("No open Decision is waiting on the owner.", out)

        code, _, err = self.run_cli("decision", "answer", "dec-0001", "--word", "30 days")
        self.assertEqual(code, 1)
        self.assertIn("already answered", err)

    def test_add_refuses_malformed_questions_and_options(self) -> None:
        base = (
            "decision",
            "add",
            "--question",
            "which window?",
        )
        code, _, err = self.run_cli(*base, "--option", "A: only one")
        self.assertEqual(code, 1)
        self.assertIn("2 to 4 --option", err)

        code, _, err = self.run_cli(*base, "--option", "A no colon", "--option", "B: effect")
        self.assertEqual(code, 1)
        self.assertIn("LABEL: EFFECT", err)

        code, _, err = self.run_cli(*base, "--option", "A: ", "--option", "B: effect")
        self.assertEqual(code, 1)
        self.assertIn("both non-empty", err)

        code, _, err = self.run_cli(
            "decision",
            "add",
            "--question",
            "two\nlines",
            "--option",
            "A: one",
            "--option",
            "B: two",
        )
        self.assertEqual(code, 1)
        self.assertIn("one line", err)

        code, _, err = self.run_cli(
            "decision",
            "add",
            "--question",
            "x" * 121,
            "--option",
            "A: one",
            "--option",
            "B: two",
        )
        self.assertEqual(code, 1)
        self.assertIn("at most 120", err)

        code, _, err = self.add_decision("--job", "j-9999")
        self.assertEqual(code, 1)
        self.assertIn("no job", err)

    def test_list_json_carries_the_structured_record(self) -> None:
        self.assertEqual(self.add_decision()[0], 0)
        code, out, _ = self.run_cli("decision", "list", "--json")
        self.assertEqual(code, 0)
        items = json.loads(out)
        self.assertEqual(items[0]["id"], "dec-0001")
        self.assertEqual(items[0]["options"][0]["label"], "A")

    def test_state_without_decisions_still_loads(self) -> None:
        # The schema version did not move: an older state file has no decisions key.
        payload = json.loads(self.state.read_text(encoding="utf-8"))
        payload.pop("decisions", None)
        payload.pop("decision_seq", None)
        self.state.write_text(json.dumps(payload), encoding="utf-8")
        store = StateStore(self.state)
        self.assertEqual(store.all_decisions(), [])
        self.assertEqual(store.next_decision_id(), "dec-0001")


class DecisionWaitingTest(unittest.TestCase):
    def test_a_decision_record_waits_on_the_owner_until_answered(self) -> None:
        change = Job(
            id="j-0001",
            label="refund",
            repo="myrepo",
            repo_path="C:/code/myrepo",
            worktree="C:/code/myrepo/.worktrees/maker",
            branch="task/refund",
            base="main",
            agent="maker",
            pr="118",
        )
        decision = Decision(
            id="dec-0001",
            question="14 days or 30?",
            options=[{"label": "A", "effect": "14 days"}, {"label": "B", "effect": "30 days"}],
            recommendation="A",
            source="report t-0100",
            job="j-0001",
            created_at="2026-10-26T08:00:00Z",
        )
        his, _ = waiting_on_owner([], [change], decisions=[decision])
        self.assertEqual(len(his), 1)
        self.assertEqual(his[0].kind, DECISION)
        self.assertEqual(his[0].name, "PR 118")
        self.assertEqual(his[0].heading, "14 days or 30?")
        self.assertIn("- A: 14 days", his[0].detail or "")

        answered = Decision(**{**decision.__dict__, "status": "answered", "answer": "14 days"})
        his, _ = waiting_on_owner([], [change], decisions=[answered])
        self.assertEqual(his, [])

    def test_board_shows_the_decision_in_the_owner_band(self) -> None:
        decision = Decision(
            id="dec-0001",
            question="14 days or 30?",
            options=[{"label": "A", "effect": "14 days"}, {"label": "B", "effect": "30 days"}],
            recommendation="A",
            source="report t-0100",
            created_at="2026-10-26T08:00:00Z",
        )
        html = render_board(BoardData(decisions=[decision], generated_at="2026-10-26 09:00"))
        section = html.split("<section id='needs'", 1)[1].split("</section>", 1)[0]
        self.assertIn("14 days or 30?", section)
        self.assertIn("reply with your answer", section)
        self.assertIn('data-owner-row="decision:dec-0001"', section)
        self.assertIn("Source: report t-0100", section)

        answered = Decision(**{**decision.__dict__, "status": "answered", "answer": "14 days"})
        empty = render_board(BoardData(decisions=[answered], generated_at="2026-10-26 09:00"))
        self.assertIn("Nothing is recorded as waiting on you.", empty)


if __name__ == "__main__":
    unittest.main()
