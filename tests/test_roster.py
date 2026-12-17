from __future__ import annotations

import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from clowder import roster
from clowder.mux import AgentInfo, PaneInfo
from clowder.state import DISPATCHED, OPEN, Job, StateStore, Task
from clowder.timeutil import to_iso


class MergeRosterTest(unittest.TestCase):
    def test_a_pane_the_agent_list_lacks_is_kept_without_a_guessed_name(self) -> None:
        agents = [
            AgentInfo(
                name="maker",
                pane_id="w1:p1",
                cwd="C:/code/myrepo",
                status="working",
            )
        ]
        panes = [
            PaneInfo(pane_id="w1:p1", cwd="C:/code/myrepo", status="working"),
            PaneInfo(
                pane_id="w1:pH",
                cwd="C:/code/myrepo/.worktrees/tancat-maker-2",
                status="working",
                agent_kind="pi",
                terminal_title="some title",
            ),
        ]
        entries = roster.merge_roster(agents, panes)
        self.assertEqual([entry.name for entry in entries], ["maker", None])
        orphan = entries[1]
        self.assertFalse(orphan.labeled)
        self.assertEqual(orphan.pane_id, "w1:pH")
        self.assertEqual(orphan.cwd, "C:/code/myrepo/.worktrees/tancat-maker-2")
        self.assertIn("no agent label", orphan.status_label)
        self.assertIn("working", orphan.status_label)
        self.assertEqual(orphan.label, roster.NO_LABEL)

    def test_a_nameless_agent_record_is_shown_through_its_pane(self) -> None:
        panes = [PaneInfo(pane_id="wB:p1", cwd="C:/code/clowder", status="idle")]
        entries = roster.merge_roster([], panes)
        self.assertEqual(len(entries), 1)
        self.assertIsNone(entries[0].name)
        self.assertIn("no agent label", entries[0].status_label)

    def test_re_register_help_names_a_command_and_never_guesses(self) -> None:
        entry = roster.RosterEntry(name=None, pane_id="w1:pH", cwd="C:/code/myrepo")
        help_line = roster.re_register_help(entry) or ""
        self.assertIn("herdr agent rename w1:pH <name>", help_line)
        self.assertIn("herdr agent start <name> --kind pi --pane w1:pH", help_line)
        self.assertIn("not guessed", help_line)
        self.assertNotIn("myrepo", help_line, "the folder is not turned into a name")
        labeled = roster.RosterEntry(name="maker", pane_id="w1:p1")
        self.assertIsNone(roster.re_register_help(labeled))


class PaneProblemTest(unittest.TestCase):
    def test_a_connection_error_is_detected(self) -> None:
        self.assertEqual(
            roster.pane_problem("Working...\nError: Connection error"), "connection error"
        )
        self.assertEqual(
            roster.pane_problem("stream output\nconnection lost while reading"),
            "connection error",
        )
        self.assertEqual(
            roster.pane_problem("last line\nError: something broke"), "error prompt"
        )

    def test_a_remote_pi_disconnect_is_detected(self) -> None:
        self.assertEqual(
            roster.pane_problem("[remote-pi] Local mesh: offline"),
            "remote-pi disconnected",
        )

    def test_an_opencode_go_disconnect_is_detected(self) -> None:
        self.assertEqual(
            roster.pane_problem("opencode-go provider disconnected, retrying"),
            "provider disconnected",
        )

    def test_the_healthy_footer_is_not_an_error(self) -> None:
        footer = (
            "~\\code\\myrepo relay local (8)\n"
            "12k 3k R1k CH10% $0.01 (auto) (opencode-go) deepseek-v4.1-flash"
        )
        self.assertIsNone(roster.pane_problem(footer))

    def test_an_old_error_above_the_visible_tail_is_ignored(self) -> None:
        text = "Error: connection lost\n" + "\n".join(f"line {i}" for i in range(40))
        self.assertIsNone(roster.pane_problem(text))

    def test_plain_error_words_in_normal_output_are_ignored(self) -> None:
        self.assertIsNone(roster.pane_problem("3 tests failed with error code 1"))
        self.assertIsNone(roster.pane_problem(""))


class HealthTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = StateStore(Path(self.tmp.name) / "state.json")

    def task(self, agent: str = "maker", **extra: object) -> Task:
        return Task(
            id="t-0001",
            question="q",
            brief="b",
            shape="ship",
            agent=agent,
            repo="myrepo",
            repo_path=str(Path(self.tmp.name) / "myrepo"),
            **extra,  # type: ignore[arg-type]
        )

    def test_working_and_quiet_past_the_threshold_is_flagged(self) -> None:
        old = to_iso(datetime.now(UTC) - timedelta(minutes=25))
        self.store.add(self.task(status=DISPATCHED, dispatched_at=old, created_at=old))
        entry = roster.RosterEntry(name="maker", pane_id="w1:p1", status="working")
        flags = roster.flags_for(entry, self.store, quiet_seconds=20 * 60)
        self.assertEqual(flags, ["working, quiet for 25m - check the pane"])

    def test_quiet_under_the_threshold_is_not_flagged(self) -> None:
        recent = to_iso(datetime.now(UTC) - timedelta(minutes=5))
        self.store.add(self.task(dispatched_at=recent, created_at=recent))
        entry = roster.RosterEntry(name="maker", pane_id="w1:p1", status="working")
        self.assertEqual(roster.flags_for(entry, self.store, quiet_seconds=20 * 60), [])

    def test_zero_switches_the_quiet_check_off(self) -> None:
        old = to_iso(datetime.now(UTC) - timedelta(hours=5))
        self.store.add(self.task(dispatched_at=old, created_at=old))
        entry = roster.RosterEntry(name="maker", pane_id="w1:p1", status="working")
        self.assertEqual(roster.flags_for(entry, self.store, quiet_seconds=0), [])

    def test_an_idle_agent_is_not_called_quiet(self) -> None:
        old = to_iso(datetime.now(UTC) - timedelta(hours=5))
        self.store.add(self.task(dispatched_at=old, created_at=old))
        entry = roster.RosterEntry(name="maker", pane_id="w1:p1", status="idle")
        self.assertEqual(roster.flags_for(entry, self.store, quiet_seconds=60), [])

    def test_a_lost_connection_is_flagged_whatever_the_status(self) -> None:
        entry = roster.RosterEntry(name="maker", pane_id="w1:p1", status="idle")
        flags = roster.flags_for(
            entry,
            self.store,
            quiet_seconds=20 * 60,
            pane_text="Error: connection lost",
        )
        self.assertEqual(
            flags,
            ["pane shows a lost connection (connection error) - check the pane"],
        )

    def test_a_job_handover_counts_as_activity(self) -> None:
        old = to_iso(datetime.now(UTC) - timedelta(hours=2))
        recent = to_iso(datetime.now(UTC) - timedelta(minutes=1))
        self.store.add(self.task(dispatched_at=old, created_at=old))
        self.store.add_job(
            Job(
                id="j-0001",
                label="refund",
                repo="myrepo",
                repo_path=str(Path(self.tmp.name) / "myrepo"),
                worktree=str(Path(self.tmp.name) / "myrepo"),
                branch="task/refund",
                base="main",
                agent="maker",
                status=OPEN,
                created_at=old,
                handed_over_at=recent,
            )
        )
        latest = roster.last_activity(self.store, "maker")
        assert latest is not None
        self.assertLess(time.time() - latest, 120)

    def test_is_idle_needs_no_open_step(self) -> None:
        entry = roster.RosterEntry(name="maker", pane_id="w1:p1", status="idle")
        self.assertTrue(roster.is_idle(entry, self.store))
        self.store.add(self.task())
        self.assertFalse(roster.is_idle(entry, self.store))
        working = roster.RosterEntry(name="maker", pane_id="w1:p1", status="working")
        self.assertFalse(roster.is_idle(working, self.store))
        unlabeled = roster.RosterEntry(name=None, pane_id="w1:pH", status="idle")
        self.assertFalse(roster.is_idle(unlabeled, self.store))

    def test_is_idle_accepts_done_and_refuses_working_or_blocked(self) -> None:
        # herdr reports a finished agent as `done`, not `idle`; both are free.
        done = roster.RosterEntry(name="maker", pane_id="w1:p1", status="done")
        self.assertTrue(roster.is_idle(done, self.store))
        self.store.add(self.task())
        self.assertFalse(roster.is_idle(done, self.store), "an open step is not free")
        for status in ("working", "blocked", "unknown", ""):
            entry = roster.RosterEntry(name="maker", pane_id="w1:p1", status=status)
            self.assertFalse(roster.is_idle(entry, self.store), status)


if __name__ == "__main__":
    unittest.main()
