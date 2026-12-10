from __future__ import annotations

import unittest

from clowder.marker import DEFAULT_SENDER, REPORT_INSTRUCTION, apply_marker, marker_line


class MarkerLineTest(unittest.TestCase):
    def test_exact_shape(self) -> None:
        self.assertEqual(
            marker_line("t-0004", "ship", "clowder", "topcat"),
            "[clowder job t-0004 | ship | clowder | from topcat]",
        )

    def test_scout_shape_is_recorded_too(self) -> None:
        self.assertIn("| scout |", marker_line("t-0001", "scout", "myrepo", "topcat"))

    def test_default_sender_reads_as_a_sentence(self) -> None:
        self.assertEqual(DEFAULT_SENDER, "the front door")
        self.assertTrue(
            marker_line("t-0001", "ship", "r", DEFAULT_SENDER).endswith("from the front door]")
        )

    def test_marker_is_one_line(self) -> None:
        self.assertEqual(len(marker_line("t-0001", "ship", "r", "topcat").splitlines()), 1)


class ApplyMarkerTest(unittest.TestCase):
    def test_the_brief_is_unchanged_and_comes_last(self) -> None:
        brief = "ship: add the refund page\n\n1. shape\n2. test"
        text = apply_marker(brief, "t-0004", "ship", "clowder", "topcat")
        self.assertEqual(
            text.splitlines()[0], "[clowder job t-0004 | ship | clowder | from topcat]"
        )
        self.assertTrue(text.endswith(brief), "the brief is handed over unchanged")

    def test_the_tool_tells_the_worker_how_to_report(self) -> None:
        text = apply_marker("do the thing", "t-0001", "ship", "r", "topcat")
        # The short marker still carries the essential instruction: send, to whom,
        # resolved in the worker's own peer list, with the id, a headline and where
        # the answer is. Without this, decision 22's failure returns.
        self.assertIn("Send the report to topcat over the agent bus", text)
        self.assertIn("peer list", text)
        self.assertIn("job id", text)
        self.assertIn("one-line headline", text)
        self.assertIn("where the full answer is", text)
        self.assertIn("clowder inbox", text)
        # The bus mechanics moved to the crew skill, which the worker has in its
        # system prompt, so the marker points there instead of repeating them.
        self.assertIn("crew skill", text)
        self.assertNotIn("remote-pi", text)
        self.assertNotIn("only a human", text.lower())
        self.assertTrue(text.endswith("do the thing"))

    def test_the_marker_is_short(self) -> None:
        # The whole point of the move: the per-dispatch instruction is small. The old
        # marker was 128 words; the bound is 60 and it holds - the owner-facing line was
        # added on 2026-10-26 by tightening the rest, not by raising the bound.
        from clowder.marker import REPORT_INSTRUCTION

        self.assertLessEqual(len(REPORT_INSTRUCTION.split()), 60)
        self.assertIn("For the owner:", REPORT_INSTRUCTION)
        self.assertIn("clowder step report {task_id}", REPORT_INSTRUCTION)

    def test_the_message_names_no_bus_address(self) -> None:
        # The worker resolves the name in its own peer list; addresses move.
        text = apply_marker("do the thing", "t-0001", "ship", "r", "topcat")
        self.assertNotIn("@", text)

    def test_a_brief_that_looks_like_a_marker_is_not_altered(self) -> None:
        odd = "[clowder job t-9999 | scout | other | from someone else]\nthe real brief"
        text = apply_marker(odd, "t-0001", "ship", "r", "topcat")
        self.assertTrue(text.startswith("[clowder job t-0001 |"))
        self.assertTrue(text.endswith(odd), "the odd brief is still handed over intact")


class RoleSkillLineTest(unittest.TestCase):
    """The marker names the worker's own skill, so a cat need not see the map."""

    def text(self, role: str | None) -> str:
        return apply_marker("do the thing", "t-0001", "ship", "r", "topcat", role=role)

    def test_a_maker_is_told_the_maker_skill(self) -> None:
        self.assertIn("your role skill is /skill:maker", self.text("maker"))

    def test_a_researcher_is_told_the_researcher_skill(self) -> None:
        self.assertIn("your role skill is /skill:researcher", self.text("researcher"))

    def test_a_verifier_is_told_the_reviewing_changes_skill(self) -> None:
        # The role is `verifier`; the skill that holds its detail is named for the
        # job it does, and the old `reviewer` name is only a redirect.
        self.assertIn("your role skill is /skill:reviewing-changes", self.text("verifier"))

    def test_a_role_with_no_skill_adds_no_line(self) -> None:
        # The teacher: nothing dispatches to it yet, so there is no procedure to
        # load and no line to add.
        self.assertNotIn("/skill:", self.text("teacher"))
        self.assertEqual(self.text("teacher"), self.text(None))

    def test_the_role_line_leaves_the_existing_marker_unchanged(self) -> None:
        plain = self.text(None)
        with_role = self.text("maker")
        line = "your role skill is /skill:maker\n"
        self.assertEqual(with_role.replace(line, "", 1), plain)
        self.assertIn(REPORT_INSTRUCTION.format(sender="topcat", task_id="t-0001"), with_role)
        self.assertEqual(
            with_role.splitlines()[0], marker_line("t-0001", "ship", "r", "topcat")
        )


if __name__ == "__main__":
    unittest.main()
