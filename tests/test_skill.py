"""Guards for the shipped skill and package manifest.

The skill is a product surface with a format contract, and it drifts from the CLI
the moment someone adds a command. These tests fail on the drift.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from clowder.board import CHANGED_HEADING
from clowder.cli import build_parser
from clowder.marker import ROLE_SKILLS, marker_line

REPO = Path(__file__).resolve().parent.parent
SKILL = REPO / "skills" / "dispatching-work" / "SKILL.md"
REVIEWING = REPO / "skills" / "reviewing-changes" / "SKILL.md"
RESEARCHER = REPO / "skills" / "researcher" / "SKILL.md"
MAKER = REPO / "skills" / "maker" / "SKILL.md"
CREW = REPO / "skills" / "crew" / "SKILL.md"
UI_COPY = REPO / "skills" / "reviewing-ui-copy" / "SKILL.md"
NAME_RULE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

TEXT_SUFFIXES = {".md", ".py", ".toml", ".json", ".cfg", ".txt"}
TEXT_NAMES = {".gitignore", ".python-version"}


def read_skill() -> str:
    return SKILL.read_text(encoding="utf-8")


def frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise AssertionError("SKILL.md must open with frontmatter")
    fields: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        if ":" in line:
            key, _, value = line.partition(":")
            fields[key.strip()] = value.strip()
    raise AssertionError("frontmatter is never closed")


class SkillTest(unittest.TestCase):
    def test_frontmatter_meets_the_spec(self) -> None:
        fields = frontmatter(read_skill())
        name = fields.get("name", "")
        self.assertEqual(name, SKILL.parent.name, "the name must match its directory")
        self.assertRegex(name, NAME_RULE)
        self.assertLessEqual(len(name), 64)
        description = fields.get("description", "")
        self.assertTrue(description, "a skill without a description is not loaded")
        self.assertLessEqual(len(description), 1024)
        self.assertIn("Use when", description, "say when to reach for it")

    def test_the_old_skill_names_still_resolve_by_redirect(self) -> None:
        # Pi has no alias field: a command name is the frontmatter `name`, so an
        # old name needs its own file. These are hidden redirects, not copies.
        for old, new in (("front-door", "dispatching-work"), ("reviewer", "reviewing-changes")):
            alias = REPO / "skills" / old / "SKILL.md"
            self.assertTrue(alias.is_file(), f"{old} is gone")
            fields = frontmatter(alias.read_text(encoding="utf-8"))
            self.assertEqual(fields.get("name"), old, "Pi registers the old command name")
            self.assertEqual(fields.get("disable-model-invocation"), "true")
            text = " ".join(alias.read_text(encoding="utf-8").split())
            self.assertIn(f"../{new}/SKILL.md", text, f"{old} does not point at {new}")
            new_fields = frontmatter(
                (REPO / "skills" / new / "SKILL.md").read_text(encoding="utf-8")
            )
            self.assertEqual(new_fields.get("name"), new)

    def test_every_cli_command_is_documented(self) -> None:
        parser = build_parser()
        commands: list[str] = []
        for action in parser._subparsers._group_actions:  # type: ignore[attr-defined]
            commands.extend(action.choices)  # type: ignore[attr-defined]
        self.assertGreater(len(commands), 3)
        text = read_skill()
        for command in commands:
            self.assertIn(f"clowder {command}", text, f"{command} is missing from the skill")

    def test_the_board_bullet_names_the_section_the_page_shows(self) -> None:
        # The bullet said "Changed since you last looked"; the page says what it
        # says. One name, used by both.
        text = read_skill()
        self.assertIn(CHANGED_HEADING, text)
        self.assertNotIn("Changed since you last looked", text)

    def test_the_marker_in_the_skill_is_the_marker_in_the_code(self) -> None:
        expected = marker_line("t-0004", "ship", "myrepo", "topcat")
        self.assertIn(expected, read_skill())

    def test_the_skill_names_the_one_defects_record_and_the_generated_handover(self) -> None:
        text = " ".join(read_skill().split())
        self.assertIn("clowder handover write", text)
        self.assertIn("handover-notes.md", text)
        self.assertIn("capped at ten lines", text)
        self.assertIn("clowder defects add", text)
        self.assertIn("clowder defects list --repeated", text)
        self.assertIn("Bumping the count is not enough", text)

    def test_the_skill_records_how_the_front_door_resets_a_context(self) -> None:
        text = " ".join(read_skill().split())
        self.assertIn('herdr agent send-keys NAME "/" n e w enter', text)
        self.assertIn("MSYS_NO_PATHCONV=1 herdr agent send-keys NAME", text)
        self.assertIn("herdr agent get NAME", text)
        self.assertIn("message, not as a command", text)
        self.assertIn("open job", text)
        self.assertIn("state stay on disk", text)

    def test_no_file_keeps_the_human_only_claim(self) -> None:
        # The front door can refresh a pane or join it from its side, so the
        # claim that only a human can do it is gone from every file.
        offenders = []
        for path in (SKILL, REPO / "DESIGN.md", REPO / "clowder" / "marker.py"):
            text = " ".join(path.read_text(encoding="utf-8").split())
            if "only a human" in text.lower():
                offenders.append(path.name)
        self.assertEqual(offenders, [])

    def test_the_report_shape_is_documented(self) -> None:
        text = read_skill()
        self.assertIn("Re: <the question it answers>", text)
        self.assertIn("Open decision:", text)
        self.assertIn("exactly one", text.lower())

    def test_the_three_writing_rules_are_documented(self) -> None:
        # One home: the rules bind every role, so they are in the crew skill, and the
        # front door's skill points at them (job j-0415).
        crew = " ".join(CREW.read_text(encoding="utf-8").split())
        self.assertIn("Write for the owner, not for the crew", crew)
        self.assertIn("Names, not handles", crew)
        # The scope the naming rule would otherwise lose: handles are for the tool and the
        # briefs, and this rule is about what he reads. It was dropped in one dedupe and had to
        # be put back (job j-0415), so it is guarded here.
        self.assertIn("Handles stay in the tool and in every brief you dispatch", crew)
        self.assertIn("not about dropping ids", crew)
        self.assertIn("Never ask him to choose between two handles", crew)
        self.assertIn("A question must stand on its own", crew)
        self.assertIn("what changes for him, and what it costs", crew)
        self.assertIn("Say where it happens", crew)
        self.assertIn("If it is not his, do not put it in front of him", crew)
        # Both examples, so the rule cannot drift into an abstraction.
        self.assertIn("shall I start q-0001 or clear the queue first?", crew)
        good = (
            "In a repo of ours, a bug stops a second agent being created in a repo that "
            "already has one. The fix is small. Do that first, or clear your other clowder "
            "items first?"
        )
        self.assertIn(good, crew)
        # The front door's skill must point there rather than carry a second copy.
        front = " ".join(read_skill().split())
        self.assertIn("The rules for what he reads are in `/skill:crew`", front)
        self.assertNotIn("Names, not handles", front, "a second copy came back")

    def test_the_change_summary_has_his_three_headings(self) -> None:
        # The owner, 2026-12-14, in his words: "here was the aim", "here was the plan",
        # "this is what we did different". The shape lives with the writing rules, and the walk
        # opens with it (job j-0419).
        crew = " ".join(CREW.read_text(encoding="utf-8").split())
        self.assertIn("### The change summary he reads", crew)
        for heading in (
            "Here was the aim",
            "Here was the plan",
            "This is what we did different",
        ):
            self.assertIn(heading, crew, f"a heading is missing: {heading}")
        self.assertIn("three to six lines", crew)
        self.assertIn('required even when the answer is "nothing"', crew)
        self.assertIn("what the change was for, in a user's terms", crew)
        self.assertIn("what was intended when the work started", crew)

        # The reviewer's walk opens with it, and names the third part as required.
        reviewing = " ".join(REVIEWING.read_text(encoding="utf-8").split())
        self.assertIn("It opens with the change summary in his three headings", reviewing)
        self.assertIn('third heading is required even when it says "nothing"', reviewing)

    def test_the_skill_forbids_doing_the_work(self) -> None:
        text = read_skill().lower()
        for rule in ("you do not build", "comes first", "heavy run"):
            self.assertIn(rule, text, f"a core rule is missing: {rule}")

    def test_the_front_door_does_not_fix_the_machine_either(self) -> None:
        # The owner, 2026-12-12: the front door diagnosed and half-fixed a webcam fault
        # over two sessions, because the rule stopped at the repository. The machine is
        # his problem too, and the route is one worker whose name he is given.
        text = " ".join(read_skill().split())
        self.assertIn(
            "You do not build, edit a repo, fix the machine the crew runs on - a driver, a "
            "device, a desktop setting, anything whose answer is a click or a restart - or "
            "answer a research question yourself.",
            text,
        )
        self.assertIn(
            "When the owner's problem is the machine, dispatch one worker, give him that "
            "worker's name, and stay out: he talks to that worker directly, and it reports "
            "to you when the thing is settled.",
            text,
        )
        # One home: the widening is the front door's, and it is not copied into the crew
        # skill or a role skill.
        crew = " ".join(CREW.read_text(encoding="utf-8").split()).lower()
        for elsewhere in (crew, " ".join(MAKER.read_text(encoding="utf-8").split()).lower()):
            self.assertNotIn("fix the machine", elsewhere)

    def test_the_skill_opens_with_one_start_command(self) -> None:
        # The reading order is one command, not a list of files a fresh session has
        # to remember, and the skill says what that command's output means.
        skill = read_skill()
        self.assertIn("## Starting after a refresh", skill)
        section = skill.split("## Starting after a refresh", 1)[1].split(chr(10) + "## ", 1)[0]
        text = " ".join(section.split())
        self.assertIn("clowder start", text)
        self.assertNotIn("The Open section of `DESIGN.md`", text, "the file list is gone")
        for phrase in (
            "the handover file and its age",
            "STALE",
            "what waits on the owner",
            "the steps in flight",
            "the queue count",
            "the defects seen twice with no job",
        ):
            self.assertIn(
                phrase.lower(), text.lower(), "start output is not explained: " + phrase
            )
        self.assertIn("no state in your head", text)

    def test_a_question_is_not_asked_until_it_is_on_the_board(self) -> None:
        # The owner, 2026-12-15: decisions put to him in chat did not reach the board,
        # so he missed them. Asking and recording are one act (job t-1894).
        text = " ".join(read_skill().split())
        self.assertIn("A question is not asked until it is on the board", text)
        self.assertIn(
            "Every decision put to the owner in chat is recorded in the same turn as a "
            "Decision",
            text,
        )
        self.assertIn("`clowder decision add --question TEXT", text)
        self.assertIn("2 to 4 options, each with its one-line cost", text)
        self.assertIn("A question is not asked until it exists as a Decision record", text)
        self.assertIn("the chat message names it", text)
        self.assertIn(
            "If it belongs to no open task, record it against the task it arose", text
        )
        self.assertIn("`owner --item` stays for notes.", text)
        skill = read_skill()
        start = skill.split("## Starting after a refresh", 1)[1].split(chr(10) + "## ", 1)[0]
        self.assertIn(
            "The board is the only list of what waits on him - if it is not there, he "
            "cannot answer it.",
            " ".join(start.split()),
        )

    def test_the_shipped_skills_point_at_the_crew_skill(self) -> None:
        # The generic rules ship as a skill. A shipped skill must never point at a
        # local file: on a fresh install there is no such file, so the pointer
        # points at nothing. This replaces the test that locked that pointer in.
        for path in (SKILL, REVIEWING, RESEARCHER, MAKER, UI_COPY):
            text = " ".join(path.read_text(encoding="utf-8").split())
            self.assertIn(
                "/skill:crew", text, f"{path.parent.name} does not name the crew skill"
            )
            self.assertNotIn(
                "code/AGENTS.md", text, f"{path.parent.name} points at a local file"
            )

    def test_the_skill_sends_the_walk_to_the_reviewing_changes_skill(self) -> None:
        text = " ".join(read_skill().split())
        self.assertIn("Walking the owner through a change", text)
        self.assertIn(
            "skills/reviewing-changes/SKILL.md", text, "the pointer names the new skill"
        )
        self.assertIn("passed, or what to change", text)
        # The owner's scope rule, 2026-09-28: a verifier serves its own repo, and a repo with no
        # acceptance process gets none. Delete the bullet and this fails (job j-0274).
        self.assertIn(
            "**A verifier checks only the repo its pane was opened in.** Do not offer one for "
            "a repo with no acceptance process; clowder has none at this stage.",
            text,
        )

    def test_the_reviewer_finishes_the_chain_and_the_walk_is_an_offer(self) -> None:
        # The owner, 2026-12-13: "why would it go back to the maker to do the push - the maker
        # by that point is on different work. So it should be the verifier that is finishing
        # the chain... I should have the option to review the work, but I shouldn't have to."
        reviewer = " ".join(REVIEWING.read_text(encoding="utf-8").split())
        for step in (
            "## Finishing the chain",
            "Sync the branch with the base",
            "Push with `clowder job publish <job-id>` and open the pull request",
            "Watch every check to the end",
            "Report the result to the front door",
            "The front door records the owner's pass",
            "You do not record either",
            "you merge",
            "If the tool refuses, report the refusal",
        ):
            self.assertIn(step, reviewer, f"the finishing chain is missing: {step}")
        self.assertNotIn("A check still running is not a pass", reviewer)
        self.assertNotIn("never work around it", reviewer)
        self.assertIn(
            "A change that does not hold goes back to its maker with what to fix", reviewer
        )

        # The maker hands over and stops; the push is no longer its step.
        maker = " ".join(MAKER.read_text(encoding="utf-8").split())
        self.assertIn("You hand over and stop: the reviewer finishes the chain.", maker)
        self.assertNotIn("That waits for the owner's recorded pass", maker)

        # The front door records the words and the outcome; the reviewer pushes and merges.
        front = " ".join(read_skill().split())
        self.assertIn(
            "The reviewer pushes, opens the pull request, watches the checks and merges", front
        )
        self.assertIn("you record both from his one answer, and what the merge did", front)

        # The gate says the pass is his go and carries his merge word - settled by the owner on
        # 2026-12-14 - and that the push belongs to the reviewer's check.
        crew = " ".join(CREW.read_text(encoding="utf-8").split())
        self.assertIn("A pass is his go-ahead to merge, and it carries his merge word", crew)
        self.assertIn(
            "A verifier pass is not approval. The owner's recorded pass is what allows "
            "the merge",
            crew,
        )
        # A red CI after a pass still needs a fresh pass; that is how he works.
        self.assertIn("A red CI needs a fresh pass after the fix", crew)

    def test_the_merge_word_is_settled_and_no_skill_calls_it_provisional(self) -> None:
        # The owner, 2026-12-14: a pass carries the merge. "for now" was the wording of an open
        # question, so it cannot come back into any skill (job j-0419).
        for path in (CREW, SKILL, REVIEWING, MAKER, RESEARCHER):
            text = " ".join(path.read_text(encoding="utf-8").split())
            self.assertNotIn("for now", text, f"provisional wording is back in {path.name}")
        reviewing = " ".join(REVIEWING.read_text(encoding="utf-8").split())
        self.assertIn("his merge word with it", reviewing)

    def test_the_crew_skill_carries_the_gate_and_the_safety_rules(self) -> None:
        # A fresh install has no local rules file, so the gate chain and the safety
        # rules have to be in the shipped skill.
        crew = (REPO / "skills" / "crew" / "SKILL.md").read_text(encoding="utf-8")
        fields = frontmatter(crew)
        self.assertEqual(fields.get("name"), "crew")
        self.assertIn("Use when", fields.get("description", ""))

        text = " ".join(crew.split())
        for step in (
            "The maker commits on its job's branch",
            "hands the branch to the reviewer, and stops",
            "the walk is offered, never required",
            "passed, or what to change",
            "the reviewer finishes the chain",
            "syncs the branch with the base",
            "watches every check to its end",
            "Nothing is merged without that recorded pass",
            "Nothing is deleted",
            "only with his approval",
        ):
            self.assertIn(step, text, f"the gate chain is missing a step: {step}")
        self.assertIn("CI is not acceptance", text)
        # The walk is short by default now, and the teaching parts are offered.
        self.assertIn("short by default", text)
        self.assertIn("offers the deeper walk once", text)
        self.assertIn("gives a part only if he asks", text)
        self.assertIn("These are the deeper walk", text)
        for question in (
            "what changes for me, or for the person using it",
            "the worst thing this could break, and what would catch it",
            "what did it prove - and what did it not prove",
            "least sure about",
        ):
            self.assertIn(question, text, f"a walkthrough question is missing: {question}")
        for rule in (
            "Declare what a run costs, and let the box answer",
            "a model leg takes the box alone",
            "A verifier must not start a costly run",
            "You cannot spawn agents",
            "Do not close panes",
            "leave the ones you did create",
            "A verifier pass is not approval",
        ):
            self.assertIn(rule, text, f"a safety rule is missing: {rule}")
        self.assertIn("Never claim a test or check passed", text, "a reporting rule is missing")
        self.assertIn("Never weaken, skip or delete a check to get a pass", text)
        self.assertIn("report what failed and what is still unproven", text)
        self.assertIn("A refusal is an answer, not a step to route around", text)
        self.assertIn("Report the refusal and stop", text)
        for rule in (
            "Names, not handles",
            "A question must stand on its own",
            "Say where it happens",
        ):
            self.assertIn(rule, text, f"a write-for-the-owner rule is missing: {rule}")
        self.assertIn("is one line of work", text, "the glossary is missing")

    def test_the_crew_skill_carries_the_five_explaining_rules(self) -> None:
        # The TanCat licensing round, 2026-11-26: five failed explanations before one
        # worked, and the owner said the process was the thing worth keeping. Each
        # rule is one searchable line in the section a front door and a worker both
        # read, so a plain text search finds it (job j-0330).
        crew = CREW.read_text(encoding="utf-8")
        text = " ".join(crew.split())
        self.assertIn("Explaining a forced constraint", text, "the five rules have no home")
        self.assertNotIn("Six rules", text, "the section holds five rules now")
        for rule in (
            "State the constraint in what it can do to him",
            "Verify the forcing fact, then quote it once",
            "One concrete model at a time",
            "drop it in plain words and say what it got wrong "
            "- never patch it with a second one",
            "Cost first for the recommendation, reason first for the decision",
            "twice means the kind of answer is wrong, not its length",
            "A judgement carries its arithmetic",
        ):
            self.assertIn(rule, text, f"an explaining rule is missing: {rule}")
        # The promise nobody can keep (an analogy never breaks) was the owner's
        # correction on 2026-12-01, and it cannot come back.
        self.assertNotIn("never one that later proves wrong", text)

    def test_the_source_rule_is_core_and_the_procedure_is_the_researcher_s(self) -> None:
        # The owner's split, 2026-12-01: the principle binds every role and sits with
        # the other report rules; the procedure is the researcher's, and it is held in
        # exactly one file (job j-0330).
        crew = " ".join(CREW.read_text(encoding="utf-8").split())
        self.assertIn(
            "**A claim about someone else's product carries its source.** If you say it is not "
            "documented, name the index and the pages you read.",
            crew,
        )
        for procedure in ("llms.txt", "sitemap", "OpenAPI", "second-hand"):
            self.assertNotIn(
                procedure, crew, f"the procedure leaked into the crew skill: {procedure}"
            )

        self.assertTrue(RESEARCHER.is_file(), "there is no researcher skill")
        researcher = RESEARCHER.read_text(encoding="utf-8")
        fields = frontmatter(researcher)
        self.assertEqual(fields.get("name"), RESEARCHER.parent.name, "the name is its folder")
        self.assertRegex(fields.get("name", ""), NAME_RULE)
        self.assertIn("Use when", fields.get("description", ""), "say when to reach for it")
        self.assertIn("/skill:crew", researcher, "the researcher points at the core rules")

        text = " ".join(researcher.split())
        for step in (
            "The vendor's own machine-readable index",
            "OpenAPI spec",
            "Then the sitemap's pages that could carry the answer",
            "The URL and the date you read it",
            "What the page failed to load",
            "second-hand source",
        ):
            self.assertIn(step, text, f"a reading step is missing: {step}")

        # Discovered the same way as every other skill: a folder under ./skills,
        # which the package manifest hands to Pi.
        manifest = json.loads((REPO / "package.json").read_text(encoding="utf-8"))
        self.assertIn("./skills", manifest["pi"]["skills"])
        self.assertEqual(RESEARCHER.parent.parent, REPO / "skills")

        # Exactly one place: no other shipped skill carries the procedure.
        carriers = [
            path.parent.name
            for path in sorted((REPO / "skills").glob("*/SKILL.md"))
            if "llms.txt" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(carriers, ["researcher"], "the procedure lives in one skill")

    def test_the_crew_skill_maps_every_role_to_the_skill_that_holds_it(self) -> None:
        # A cat sees only one line of each skill until something tells it to load
        # the body. The map says which skill holds each role's detail, and the file
        # it names must exist with that frontmatter name (job t-1690).
        crew = CREW.read_text(encoding="utf-8")
        start = crew.index("## The roles")
        end = crew.index("## Dispatch: ship or scout")
        section = crew[start:end]
        low = section.lower()
        for role in ("front door", "maker", "verifier", "researcher", "teacher"):
            self.assertIn(role, low, f"the map does not name the {role}")
        # The teacher is the one role with no skill, and the map says so rather
        # than leaving a reader to guess.
        self.assertIn("no skill", low, "the teacher's missing skill is not said plainly")
        self.assertNotIn("teacher", ROLE_SKILLS, "nothing dispatches to the teacher yet")
        for role, skill in ROLE_SKILLS.items():
            self.assertIn(role, low, f"the map does not name the {role}")
            self.assertIn(f"/skill:{skill}", section, f"the {role}'s skill is not named")
            path = REPO / "skills" / skill / "SKILL.md"
            self.assertTrue(path.is_file(), f"the {role} maps to a skill that is not shipped")
            fields = frontmatter(path.read_text(encoding="utf-8"))
            self.assertEqual(
                fields.get("name"), skill, f"the {skill} skill's name is its folder"
            )

    def test_the_map_names_the_roles_and_points_instead_of_repeating_rules(self) -> None:
        # The review of task/role-skills found the map repeating two sentences of the
        # crew skill, nearly word for word: the front door's job, and the reviewer's
        # refusal to record the pass or the merge word. A map that repeats a rule is
        # the newest place it drifts, so each paragraph names the role and points at
        # the section that holds its rules (job t-1700).
        crew = CREW.read_text(encoding="utf-8")
        section = crew[crew.index("## The roles") : crew.index("## Dispatch: ship or scout")]
        text = " ".join(section.split())
        self.assertIn('Its job is in "The model" above', text, "the front door points nowhere")
        self.assertIn('"The reviewer" below holds the rules for the seat', text)
        for copied in (
            "brings answers back",
            "never builds",
            "records neither the pass nor the merge word",
            "runs the senior check",
        ):
            self.assertNotIn(copied, text, f"the map restates a rule: {copied}")
        # One home for each, and it is still there.
        self.assertEqual(text.count("brings answers back"), 0)
        self.assertIn("brings answers back", crew, "the front door's job lost its home")
        self.assertIn("It never records the pass or the merge word.", crew)

    def test_the_maker_skill_does_not_restate_the_rules_it_points_at(self) -> None:
        # The conflict rule belongs to the crew skill; the maker says only what it
        # does about a conflict. The pass and merge word belong to the gate. A copy
        # here disagrees with the original the moment either is edited (job t-1700).
        text = " ".join(MAKER.read_text(encoding="utf-8").split())
        self.assertNotIn("take one side", text, "the conflict rule is restated")
        self.assertNotIn("half-merged", text, "the conflict rule is restated")
        self.assertIn('"Branches are append-only"', text, "the conflict rule is not pointed at")
        self.assertNotIn("refuse a worker's name", text, "the refusal is restated")
        self.assertIn("is the owner gate in `/skill:crew`", text, "the gate is not pointed at")
        # What a maker does about a conflict is its own sentence, not the rule.
        self.assertIn("A conflict is yours to settle on your branch", text)
        self.assertNotIn("A refusal is an answer", text, "the refusal rule is restated")
        self.assertIn("report the refusal", text)

    def test_the_shipped_skills_pass_the_restatement_check(self) -> None:
        # The scan reports; --check fails. A rule copied into a second skill, or a word from
        # another level, now fails the build instead of waiting to be noticed (job j-0419).
        result = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "restatement_scan.py"), "--check"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_the_restatement_check_fails_a_planted_tone_sentence(self) -> None:
        # The reviewer's proof: a tone sentence planted in a copy of crew passed the old scan.
        # This is the same plant, and --check must fail on it, naming the phrase and the file.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            crew = root / "crew"
            crew.mkdir()
            text = CREW.read_text(encoding="utf-8")
            (crew / "SKILL.md").write_text(
                text + "\nKeep every answer under 150 words and use no emoji.\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "scripts" / "restatement_scan.py"),
                    "--check",
                    "--skills",
                    str(root),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
        self.assertEqual(result.returncode, 1, "the planted tone sentence passed the check")
        self.assertIn("150 words", result.stdout)
        self.assertIn("crew", result.stdout)

    def test_the_restatement_check_fails_a_rule_copied_into_a_second_skill(self) -> None:
        # The other gap --check closes: one sentence in two files, naming both.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("crew", "maker"):
                (root / name).mkdir()
            sentence = (
                "A verifier never records the owner's pass or the merge word, because those "
                "are his alone to give and to change."
            )
            for name in ("crew", "maker"):
                (root / name / "SKILL.md").write_text(sentence + "\n", encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "scripts" / "restatement_scan.py"),
                    "--check",
                    "--skills",
                    str(root),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
        self.assertEqual(result.returncode, 1, "a copied rule passed the check")
        self.assertIn("crew, maker", result.stdout)

    def test_the_restatement_scan_finds_no_rule_doubled_in_one_file(self) -> None:
        # The scan the review used, kept runnable: a paragraph read whole, so a hard
        # wrap cannot hide a copy, and runs of eight words compared across the
        # shipped skills and inside each one (job t-1700).
        result = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "restatement_scan.py")],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("twice in one file:", result.stdout)
        self.assertNotIn("  crew:", result.stdout, "a rule is doubled inside the crew skill")
        self.assertNotIn("  maker:", result.stdout, "a rule is doubled inside the maker skill")

    def test_the_maker_skill_holds_the_ship_procedure(self) -> None:
        maker = MAKER.read_text(encoding="utf-8")
        fields = frontmatter(maker)
        self.assertEqual(fields.get("name"), MAKER.parent.name, "the name is its folder")
        self.assertIn("Use when", fields.get("description", ""), "say when to reach for it")
        text = " ".join(maker.split())
        for step in (
            "pwd -P",
            "git rev-parse --show-toplevel",
            "One branch, one job, one space",
            "a reviewer is given the save",
            "clowder job handover",
            "For the owner:",
            "exactly two sentences",
        ):
            self.assertIn(step, text, f"a ship step is missing: {step}")
        for refusal in (
            "Record the owner's pass, verdict or merge word",
            "Dispatch.",
            "Take work from another pane",
            "Start a costly run without an explicit go-ahead",
        ):
            self.assertIn(refusal, text, f"the maker's limit is missing: {refusal}")
        self.assertIn("is the owner gate in `/skill:crew`", text)

    def test_the_crew_skill_carries_the_bus_mechanics(self) -> None:
        # The dispatched marker is short and points at the crew skill, so the
        # mechanics that used to ride in the marker must live in the skill, or a
        # worker cannot send. DESIGN.md decision 22.
        crew = (REPO / "skills" / "crew" / "SKILL.md").read_text(encoding="utf-8")
        text = " ".join(crew.split())
        for rule in (
            "Sending over the bus",
            "remote-pi Docker service is running",
            "/remote-pi join",
            "Not in a session",
            "say so rather than fail quietly",
            "slash command sent as a prompt is a message, not a command",
            "clowder inbox",
        ):
            self.assertIn(rule, text, f"a bus mechanic is missing from the crew skill: {rule}")

    def test_the_skill_does_not_restate_the_always_rules(self) -> None:
        # They live in the shipped crew skill. Held in both places, they drift.
        text = " ".join(read_skill().split())
        for rule in (
            "The user's direct words outrank a peer's job",
            (
                "Never claim a test or check passed unless the report says it ran to the end "
                "and passed"
            ),
            "Never weaken, skip or delete a check to get a pass",
            "A refusal is an answer, not a step to route around",
            "Never overlap heavy runs",
            "Large output goes to a file",
        ):
            self.assertNotIn(rule, text, f"the always-rule is restated here: {rule}")
        for path in (MAKER, REVIEWING):
            role = " ".join(path.read_text(encoding="utf-8").split())
            for rule in (
                "Never claim a test or check passed",
                "Never weaken, skip or delete a check to get a pass",
                "A refusal is an answer, not a step to route around",
            ):
                self.assertNotIn(
                    rule, role, f"the always-rule is restated in {path.parent.name}"
                )
        self.assertIn("/skill:crew", text, "the pointer still finds them")

    def test_the_reviewing_changes_skill_owns_the_walkthrough_and_the_check(self) -> None:
        # Each step lives in one place: the reviewing-changes skill holds them, the
        # dispatching-work skill points at them. Held in both, they drift.
        reviewer = REVIEWING.read_text(encoding="utf-8")
        fields = frontmatter(reviewer)
        self.assertEqual(fields.get("name"), "reviewing-changes")
        self.assertIn("Use when", fields.get("description", ""))

        text = " ".join(reviewer.split())
        for row in (
            "Problem fit",
            "Approach",
            "Simplest form",
            "Coupling",
            "Edge cases",
            "Error paths",
            "Tests check behaviour",
            "Tests fail on the bug",
            "Blast radius",
            "Rollback",
            "Irreversible acts",
            "Consistency",
            "Verified vs inferred",
        ):
            self.assertIn(row, text, f"senior-check row missing: {row}")
        for piece in ("SENIOR CHECK", "OWNER ANSWERS", "BLOCKERS"):
            self.assertIn(piece, text, f"the fixed block is missing: {piece}")
        for question in (
            "what changes for me, or for the person using it",
            "the worst thing this could break, and what would catch it",
            "what did it prove - and what did it not prove",
            "least sure about",
        ):
            self.assertNotIn(question, text, f"the owner question is restated here: {question}")
        self.assertIn("/skill:crew", text, "the four questions are pointed at, not copied")
        for step in (
            "/diff main...HEAD",
            "Go file by file, in his terms",
            "Quote one short exact line",
        ):
            self.assertIn(
                step, text, f"walkthrough step missing from the reviewing-changes skill: {step}"
            )
        self.assertIn("STOPS there", text, "an irreversible act stops the walkthrough")

        front = " ".join(read_skill().split())
        for step in (
            "/diff main...HEAD",
            "Go file by file, in his terms",
            "Quote one short exact line",
        ):
            self.assertNotIn(
                step,
                front,
                f"the walkthrough step is still in the dispatching-work skill: {step}",
            )

    def test_the_ui_copy_review_skill_loads_and_reviewing_changes_requires_it(self) -> None:
        # 2026-12-29: a settings page passed code review and merged with raw paths,
        # meaningless sentences and dev jargon. Code review is not a screen read: the
        # reviewer loads a separate skill, and reviewing-changes gates every UI-copy
        # change on it. The skill follows writing-for-agents: one trigger branch in
        # the description, positive targets plus the AppTest guardrail, no restated
        # trigger list in the body, and a done condition for each section.
        self.assertTrue(UI_COPY.is_file(), "there is no reviewing-ui-copy skill")
        source = UI_COPY.read_text(encoding="utf-8")
        fields = frontmatter(source)
        self.assertEqual(fields.get("name"), UI_COPY.parent.name, "the name is its folder")
        self.assertEqual(fields.get("name"), "reviewing-ui-copy")
        description = fields.get("description", "")
        self.assertTrue(
            description.startswith("Screen read."), "front-load the leading trigger word"
        )
        self.assertIn("what a user reads or sees", description)
        self.assertIn("Use when", description, "say when to reach for it")
        self.assertLessEqual(len(description), 240, "the description stays under two lines")
        body = source.split("---", 2)[2]
        for old_trigger in ("user-visible text", "CLI menu copy", "public docs screenshots"):
            self.assertNotIn(old_trigger, body, "the body repeats the trigger list")

        text = " ".join(body.split())
        for piece in (
            "/skill:crew",
            "separate reviewer does the screen read",
            "maker never clears their own copy",
            "judges only the product a person sees on screen",
            "Code, tests, AppTest assertions and docs screenshots are NOT a UI review",
            "default desktop width",
            "fresh/temp data",
            "never the owner's home",
            "Free and Pro",
            "section/expander/tab",
            "empty/zero/error",
            "every visible line verbatim",
            "headings",
            "descriptors",
            "captions",
            "labels",
            "buttons",
            "placeholders",
            "status",
            "errors",
            "tooltips/help",
            "empty states",
            "docs/landing copy",
            "Plain meaning",
            "filler",
            "meaningless",
            "Terms.",
            "first use",
            "state/artefact/run/results-database",
            "environment-variable/air-gapped/CLI jargon",
            "Raw paths/env vars",
            "Advanced area",
            "Group info by user task",
            "No repetition",
            "no two labels",
            "subheading/explanation template",
            "What this changes:",
            "empty/accordion",
            "Truth.",
            "bundled examples",
            "no Pro fields on Free",
            "Readability",
            "clipping/overflow",
            "what this is",
            "Docs screenshots/landing are UI too",
            "generic data only",
            "Fresh-eyes test",
            "Read only the rendered screen",
            "Without reading code or specs",
            "state what each block means",
            "what the page is for",
            "I do not know",
            "why is this here",
            "t-XXXX-copy-review.md",
            "screen-by-screen",
            "verbatim excerpts",
            "screenshot paths",
            "BLOCKER/SHOULD-FIX/NIT",
            "exact plain replacement",
            "states checked",
            "checklist result",
            "fresh-eyes notes",
            "No verdict pass with a BLOCKER",
            "without quoting the visible copy",
            "screenshots and every BLOCKER",
            "before any pass",
            "fresh pass",
        ):
            self.assertIn(piece, text, f"the UI copy review skill is missing: {piece}")
        self.assertGreaterEqual(
            text.count("Done when"), 4, "each section needs a done condition"
        )
        self.assertLessEqual(
            len(source.splitlines()), 60, "the skill grew past its tightened length"
        )

        reviewer = " ".join(REVIEWING.read_text(encoding="utf-8").split())
        self.assertIn(
            "/skill:reviewing-ui-copy", reviewer, "reviewing-changes does not name it"
        )
        self.assertIn("required gate", reviewer, "the UI copy review is not a gate")
        for trigger in (
            "user-visible text",
            "layout",
            "UI states",
            "CLI menu copy",
            "public docs screenshots",
            "landing/help copy",
            "t-XXXX-copy-review.md",
        ):
            self.assertIn(trigger, reviewer, f"the UI copy gate misses: {trigger}")
        crew = " ".join(CREW.read_text(encoding="utf-8").split())
        self.assertIn("/skill:reviewing-ui-copy", crew, "the crew skill does not name the gate")
        for pointer in (reviewer, crew):
            self.assertNotIn(
                "maker never clears", pointer.lower(), "the pointer restates the rule"
            )
            self.assertNotIn(
                "verdict pass with a blocker", pointer.lower(), "the pointer restates the rule"
            )

    def test_the_reviewing_changes_skill_opens_with_a_glossary_and_paces_one_idea(self) -> None:
        # The owner's feedback after the j-0107 walkthrough (t-0523): he wanted more
        # context going in, and one idea at a time, so his questions did not lead to
        # more questions. The glossary and the pacing carry the intent of q-0157,
        # q-0165 and q-0183.
        reviewer = REVIEWING.read_text(encoding="utf-8")
        text = " ".join(reviewer.split())
        # The glossary is ONE piece: the terms together, in one message, before the
        # walk. The reviewer (t-0537) found the old wording read as one line per
        # message, which is slower than the owner intended.
        self.assertIn("## How the walk arrives", reviewer, "the walk shape is one section")
        self.assertIn("The glossary comes next", text)
        self.assertIn("The deeper walk opens with a short glossary", text)
        self.assertIn("the few terms this change uses, in his words", text)
        self.assertIn("The glossary is ONE piece", text)
        self.assertIn("delivered together in one message before the deeper walk begins", text)
        self.assertIn("One term is one line", text, "each term is defined on its own line")
        self.assertIn("why it matters in this change", text)
        self.assertIn("only the terms this change actually uses", text)
        self.assertIn("do not define a word he already knows", text)
        # One idea at a time, one idea per message, a pause after each. The pacing
        # is for the walk proper, after the whole glossary has gone.
        self.assertIn("One idea at a time", text)
        self.assertIn("deeper walk arrives in small pieces, not one long block", text)
        self.assertIn("after the whole glossary has gone in one message", text)
        self.assertIn("One idea per sentence", text)
        self.assertIn("No sentence carries two ideas", text)
        self.assertIn("One idea per message", text)
        self.assertIn("Pause after each message", text)
        self.assertIn("Never send the whole deeper walk as one message", text)
        # The pacing list names every piece, the effect line included, so the two
        # rules cannot drift apart again.
        self.assertIn(
            "The pieces are the effect line, the glossary, the file-by-file walk, "
            "the code-reading piece and the recall check",
            text,
        )
        # The order: effect line, glossary, then the file-by-file walk, and the
        # walkthrough section still follows them.
        low = text.lower()
        self.assertLess(
            low.index("the glossary comes next"),
            low.index("one idea at a time"),
            "the glossary comes before the pacing rule",
        )
        self.assertLess(
            low.index("one idea at a time"),
            low.index("## the walkthrough"),
            "both rules come before the walkthrough steps",
        )

    def test_the_reviewing_changes_skill_leads_with_the_effect_for_an_internal_mechanism(
        self,
    ) -> None:
        # The owner's feedback after the origin/base walkthrough (t-0553): the
        # mechanism explanation ran long and lost him until the reviewer re-anchored
        # on the one-line user effect. An internal-mechanism change opens with that
        # line; the mechanism is offered only if he asks.
        reviewer = REVIEWING.read_text(encoding="utf-8")
        text = " ".join(reviewer.split())
        self.assertIn("Lead with the effect", text)
        self.assertIn("the change is about an internal mechanism", text)
        self.assertIn("open the walk with ONE line on its effect", text)
        self.assertIn("before any file or any mechanism", text)
        self.assertIn("mechanism is offered only if he asks", text)
        self.assertIn("do not let the walk turn into a tour of the machinery", text)
        self.assertIn("answer that one question and return to the effect", text)
        # The mechanism rule and the deeper walk do not pull apart: the reading is
        # part of the deeper walk, given only if he asks.
        self.assertIn("The code-reading session (the deeper walk)", reviewer)
        # The effect line comes before the glossary, which still comes before the
        # walk. The glossary and the one-idea pacing are kept.
        low = text.lower()
        self.assertLess(
            low.index("lead with the effect"),
            low.index("the glossary comes next"),
            "the effect line comes before the glossary",
        )
        self.assertIn("One idea at a time", text)

    def test_the_reviewing_changes_skill_defaults_to_a_short_walk(self) -> None:
        # The owner finds the walks tiresome and long, and agreed the teaching parts
        # should be optional. The default is the effect line plus the decisions; the
        # deeper walk is offered once and given only if he asks. The parts stay.
        reviewer = REVIEWING.read_text(encoding="utf-8")
        text = " ".join(reviewer.split())
        self.assertIn("The walk is short by default", text)
        self.assertIn("the effect line and the decisions, nothing else", text)
        self.assertIn("**The decisions he must make.**", text)
        self.assertIn("want the four questions, the recall check and your sentence?", text)
        self.assertIn("Give a part only if he asks", text)
        self.assertIn("record the walk as short", text)
        # The owner is not the code checker; that is the reviewer's and the tests'.
        self.assertIn("Spotting code issues is not the owner's job", text)
        self.assertIn("That is the reviewer's and the tests'", text)
        self.assertIn("His role is the decision and the merge word", text)
        # The teaching parts are kept, marked as the deeper walk.
        for heading in (
            "The four owner questions (the deeper walk)",
            "The interview card (the deeper walk)",
            "The code-reading session (the deeper walk)",
        ):
            self.assertIn(heading, reviewer, f"a deeper-walk part lost its mark: {heading}")
        # The senior check and its 13-row block are the safety net, not teaching, so
        # the short walk leaves them alone.
        self.assertIn("## The senior check, before any walkthrough", reviewer)
        self.assertIn("## The block you record, before any walkthrough", reviewer)
        for row in ("Problem fit", "Irreversible acts", "Verified vs inferred"):
            self.assertIn(row, text, f"the short walk dropped a senior-check row: {row}")

    def test_the_reviewing_changes_skill_requires_the_interview_card(self) -> None:
        # A walkthrough report without the card leaves the owner with nothing he
        # can say in an interview, so the skill must require it and name its lines.
        reviewer = REVIEWING.read_text(encoding="utf-8")
        text = " ".join(reviewer.split())
        self.assertIn(
            "The interview card (the deeper walk)",
            reviewer,
            "the card is part of the deeper walk, not every walk",
        )
        self.assertIn("INTERVIEW CARD", text, "the report block has no card")
        for line in (
            "The problem",
            "The option rejected, and why",
            "Why this one",
            "The trade-off or risk",
            "What it changes for a user",
        ):
            self.assertIn(line, text, f"the interview card is missing a line: {line}")
        self.assertIn("His sentence", text)
        self.assertIn("in his words", text)
        # His sentence is his, not the reviewer's: the reviewer drafts the scaffolding.
        self.assertIn("His sentence is his", text)
        self.assertIn("he gives the sentence", text)
        # It starts as three lines, so it can begin in the first walkthrough report.
        self.assertIn("Start with three lines", text)
        self.assertIn("the problem, the option rejected, and his sentence", text)
        # A short feedback line sits under his sentence, on the sentence only.
        self.assertIn('His sentence: "..." (his words) FEEDBACK:', text)
        self.assertIn("FEEDBACK line under it", text)
        self.assertIn("one or two kind, specific lines", text)
        self.assertIn("his sentence only, not on the change", text)
        self.assertIn("No flattery and no vague praise", text)
        self.assertIn("never asks him to redo it", text)
        self.assertIn("sits beside it", text)
        # It stays in this report until the learning journal has a home. The card and
        # the code-reading record share one paragraph, so it is written once.
        self.assertIn("q-0056", text, "say where the card moves when the journal lands")
        self.assertIn("moves there", text)
        self.assertIn(
            "What it changes for a user is the effect line",
            text,
            "the card's line 5 is the effect line",
        )
        self.assertEqual(
            text.count("until q-0056 lands"),
            1,
            "the 'until q-0056 lands' paragraph is written once, not twice",
        )

    def test_the_reviewing_changes_skill_carries_the_code_reading_method(self) -> None:
        # The owner cannot read code, so one small piece is read with him in every
        # walkthrough. The reviewing-changes skill carries the method; the step must not
        # silently disappear, and the borrowing is credited.
        reviewer = REVIEWING.read_text(encoding="utf-8")
        text = " ".join(reviewer.split())
        self.assertIn("The code-reading session", text)
        self.assertIn("read ONE small piece of the change with him, line by line", text)
        self.assertIn("what each line does and why", text)
        self.assertIn("one piece per change", text)
        self.assertIn("never every line of every file", text)
        # Short, and the owner may skip it.
        self.assertIn("A few minutes, and he may skip it", text)
        # Cumulative, with a record the next session reads first.
        self.assertIn("It builds up", text)
        self.assertIn("CODE READING", text)
        self.assertIn("So far:", text)
        self.assertIn("Piece is the function, test or hunk in his words", text)
        # The block is drawn once, in the fixed block above; the code-reading method
        # points at it instead of repeating it.
        self.assertEqual(reviewer.count("CODE READING\n"), 1, "the block is drawn once")
        self.assertEqual(reviewer.count("Piece:"), 1, "the block is drawn once")
        self.assertEqual(reviewer.count("So far:"), 1, "the block is drawn once")
        # It stays in this report until q-0056's learning log has a home.
        self.assertIn("the learning log q-0056 defines", text)
        self.assertIn("keep the CODE READING block in this step's report", text)
        # The method is ours; the idea is credited.
        self.assertIn("Matt Pocock", text)
        self.assertIn("only the idea is borrowed", text)
        # It does not delegate the reading to the personal skill.
        self.assertNotIn("/skill:teach-what-we-built", text)

    def test_the_reviewing_changes_skill_states_the_recall_check_and_its_order(self) -> None:
        # The recall check sits between the file walk and the pass: his four questions
        # with the reviewer's answers hidden, his attempt in his own words, then the
        # reveal. It gates nothing - no score, no pass mark.
        reviewer = REVIEWING.read_text(encoding="utf-8")
        text = " ".join(reviewer.split())
        for piece in (
            "The recall check, after the walk and before the pass",
            "OWNER ANSWERS A-D hidden",
            "in his own words",
            "only then do you reveal",
            "no other set",
            "It gates nothing",
            "No score, no pass mark",
            "may pass having missed every question",
            "re-teaches",
            "no new field or store",
        ):
            self.assertIn(piece.lower(), text.lower(), f"the recall step is missing: {piece}")
        # The reveal order, as the brief states it.
        low = text.lower()
        self.assertLess(
            low.index("a-d hidden"),
            low.index("in his own words"),
            "his attempt comes after the answers are hidden",
        )
        self.assertLess(
            low.index("in his own words"),
            low.index("only then do you reveal"),
            "the reveal comes after his attempt",
        )
        # It uses his own four questions, and names no second set.
        self.assertIn("the ones above", text, "the recall uses the four questions above")
        self.assertIn("no other set", text, "the recall names no second question set")
        self.assertIn("A-D", text, "the reveal names the OWNER ANSWERS block")

    def test_the_skill_does_not_restate_the_gate_chain(self) -> None:
        text = " ".join(read_skill().split())
        for old in (
            "A report is not approval. The user reads the diff before a commit.",
            "Say what is ready and let the user do it",
            "the merge into main is the user's step",
            "Pushing is publishing, and it happens at the end, when the user is ready",
        ):
            self.assertNotIn(old, text, f"the old gate wording is still here: {old}")


class PackageTest(unittest.TestCase):
    def test_manifest_points_at_a_real_skill_directory(self) -> None:
        manifest = json.loads((REPO / "package.json").read_text(encoding="utf-8"))
        self.assertIn("pi", manifest)
        for pattern in manifest["pi"]["skills"]:
            path = (REPO / pattern.replace("./", "")).resolve()
            self.assertTrue(path.is_dir(), f"{pattern} is not a directory")
            self.assertTrue((path / "dispatching-work" / "SKILL.md").is_file())

    def test_the_package_ships_the_diff_viewer_and_its_skill(self) -> None:
        manifest = json.loads((REPO / "package.json").read_text(encoding="utf-8"))
        roots = [REPO / pattern.replace("./", "") for pattern in manifest["pi"]["extensions"]]
        self.assertTrue(
            any((root / "diff.ts").is_file() for root in roots),
            f"no diff.ts under {[str(root) for root in roots]}",
        )
        source = (REPO / "extensions" / "diff.ts").read_text(encoding="utf-8")
        self.assertIn('registerCommand("diff"', source)
        source = (REPO / "skills" / "diff-review" / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(frontmatter(source).get("name"), "diff-review")

    def test_the_diff_skill_says_where_the_viewer_runs(self) -> None:
        skill = (REPO / "skills" / "diff-review" / "SKILL.md").read_text(encoding="utf-8")
        low = " ".join(skill.lower().split())
        self.assertIn("pi install", skill, "say how the viewer is installed")
        self.assertIn("/reload", skill, "what to do when a pane does not have it")
        self.assertIn("not only clowder panes", low)
        self.assertIn("before-and-after", low, "the fallback when the viewer is absent")
        self.assertIn("file by file", low)


class MessageDisciplineTest(unittest.TestCase):
    """The front door's own behaviour, made checkable.

    His complaint, 2026-10-25: messages arrive without context, or get lost, and he reads a
    wall of text. The skill now states the shape of a message and the one page of record; these
    tests hold both, and hold the section to a length.
    """

    @staticmethod
    def area() -> str:
        """The brief-writing area: `### The brief` through `### Bounds on a search`."""
        skill = read_skill()
        start = skill.index("### The brief")
        end = skill.index("### Bounds on a search")
        return skill[start:end]

    @staticmethod
    def flat(text: str) -> str:
        return " ".join(text.split())

    def test_the_message_section_sits_in_the_brief_writing_area(self) -> None:
        # Not at the end of the file as an appendix: it is what the front door writes, next to
        # the five parts of a brief.
        area = self.area()
        self.assertIn("### Messages to the owner", area)
        self.assertIn("One message: one decision or report", self.flat(area))

    def test_the_template_names_the_three_lines_the_word_and_no_narration(self) -> None:
        text = self.flat(self.area())
        self.assertIn("three lines of context at most", text)
        self.assertIn("`reply merge`", text)
        self.assertIn("`reply pass`", text)
        self.assertIn("A worker's report goes in the record", text)
        self.assertIn("only its decision reaches him", text)

    def test_the_worked_pair_is_a_worker_narration_against_a_decision(self) -> None:
        area = self.area()
        self.assertIn("- bad -", area)
        self.assertIn("- good -", area)
        bad = area.split("- bad -", 1)[1].split("- good -", 1)[0]
        good = area.split("- good -", 1)[1].split("He said this", 1)[0]
        # The bad one narrates what a worker did, and offers nothing to answer.
        self.assertIn("The worker ran", bad)
        self.assertNotIn("reply", bad)
        # The good one says the decision, why it matters, what it costs, and what to reply.
        self.assertIn("ready for your merge word", good)
        self.assertIn("It adds the policy and one test", good)
        self.assertIn("CI has", good)
        self.assertIn("Reply merge", good)

    def test_the_owner_s_words_are_quoted_verbatim(self) -> None:
        # Verbatim, including the misspelling: it is evidence, not prose to tidy.
        words = (
            "again you need to work on your explanaitions there are so many points in this "
            "statement that need context. its like you start the statement knowing that i "
            "don't know what you are talking about and then go into more detail anyway"
        )
        self.assertIn(words, self.flat(read_skill()))

    def test_the_message_he_complained_about_is_quoted_in_full(self) -> None:
        # First words and last words both, so a later edit cannot truncate it.
        text = self.flat(read_skill())
        self.assertIn(
            'What he was sent: "One thing: the accept path. When the tool and the browser '
            "disagree about the page",
            text,
        )
        self.assertIn(
            "One-click accept in the UI, or a story edit you make yourself?",
            text,
        )

    def test_the_rule_it_produces_is_stated(self) -> None:
        text = self.flat(self.area())
        self.assertIn("open with the situation in his terms, before any detail", text)
        self.assertIn("explain a crew word", text)
        self.assertIn("in one clause at first use", text)
        self.assertIn("a question stands alone", text)

    def test_a_report_has_one_home_and_one_naming_convention(self) -> None:
        # The owner, 2026-12-14: "name one as home, maybe make a naming convention because they
        # picked different ones". Four folders held the same kind of document; the rule lives in
        # the crew skill, and the front door's skill points at it (job j-0423).
        crew = self.flat(CREW.read_text(encoding="utf-8"))
        self.assertIn("A report's file has one home, and it is not inside a repo", crew)
        self.assertIn("<code>/_reports/<task-id>-<slug>.md", crew)
        self.assertIn("t-1806-queue-triage.md", crew)
        self.assertIn("<code>/_reports/extracts/<task-id>/", crew)
        self.assertIn("No pane picks its own folder", crew)
        self.assertIn("nothing moves.", crew)
        self.assertIn("as archives", crew)

        # The path is named once. The front door's skill points at the rule and names the path
        # for a brief; it must not carry a second definition of where reports go.
        front = self.flat(read_skill())
        self.assertIn("A worker's answer file has one home, set in `/skill:crew`", front)
        self.assertNotIn("No pane picks its own folder", front, "the rule was copied")
        for path in (CREW, SKILL, REVIEWING, MAKER, RESEARCHER):
            text = self.flat(path.read_text(encoding="utf-8"))
            self.assertEqual(
                text.count("No pane picks its own folder"),
                1 if path is CREW else 0,
                f"the report-home rule is not single-homed in {path.parent.name}",
            )

    def test_the_record_is_the_files_that_exist_and_the_chat_is_not_one(self) -> None:
        # Defect d-0040: the first wording named "one state file per day ... never appended",
        # and no command wrote or read such a file - a rule about a trustworthy record that
        # pointed at nothing. These four files are the ones the tool really keeps, each with
        # the job it does, and every claim is scoped to this section so deleting the section
        # fails here.
        area = self.area()
        text = self.flat(area)
        self.assertIn("The record is not the chat and not the board.", text)
        self.assertIn("`state.json` under `.clowder/` is cumulative", text)
        self.assertIn("every task, job and queued item", text)
        self.assertIn("rewritten on every change, never appended", text)
        # The j-0223 blocker: audit.py's own rule is that a record edited with no trace is
        # not a record, and the state repair, abandon and report rules all lean on the audit
        # file. A record list that leaves it out reads as a record with no trace.
        self.assertIn("with `state.json.audit` beside it", text)
        self.assertIn(
            "`HANDOVER-<date>.md` is composed from it by `clowder handover write`", text
        )
        self.assertIn("no second copy", text)
        self.assertIn(
            "`handover-notes.md` is the only hand-written part, capped at ten lines", text
        )
        # The fourth file: one home for what cost time, and the command that writes it.
        self.assertIn(
            "`defects.json` holds what cost time, written by `clowder defects add`", text
        )
        # The retired claim cannot come back: there is no per-day state file.
        self.assertNotIn("one state file per day", text.lower())

    def test_the_section_did_not_turn_the_skill_into_an_essay(self) -> None:
        # 561 lines before this section, 587 with it. The budget moved by one when the audit
        # clause came back from the j-0223 review: a fact was restored, not padding added. It
        # moved by three for the queue's recorded shape (job j-0258): a flag, a default and the
        # two refusals, and by one for the board's draw stamp (job j-0266), replacing a line
        # that had become false. The number is a cap, not a target; a later section that earns a
        # line moves this number in the same commit. It moved by two for the verifier's scope
        # (job j-0274): which repo a verifier serves, and when not to offer one. It moved by
        # two for the close gate (job j-0363): the flag and the refusal it answers, and by
        # five for the review gate at the worker's report (job j-0372): the flag, the
        # refusal, and who is asked. It moved by three for the owner's name rule
        # (job j-0379): the pull request number, the job number, and the task id when the
        # task belongs to no job. It moved by two for the resting space (job j-0382): a
        # released space is neither free nor in use, and the old two-way split is what made
        # a detached folder read as lost work (d-0049). Two lines of the same file paid for it:
        # the duplicated "do not work around it" on the dirty-space rule, and a two-line
        # free-space bullet. So main's cap of 603 stands - a cap that only ever rises is not a
        # cap. It moved by two for the machine rule (job j-0395): the front door also refuses
        # the machine, with the one-worker route to the owner, and three lines of the same file
        # paid for it - the `job pin` bullet under the handover section that the `job pin` entry
        # already states - so the cap stood at 603. It moved by nothing for the reviewer's chain
        # (job j-0407): the front door's publish and walkthrough lines were rewritten, paid for
        # by a gate pointer repeated at the end of the file, a doubled chain phrase, and a rule
        # the crew gate already holds - so the cap stood at 603. It moved by nothing for the
        # one-branch handover (job j-0414): the handover section was rewritten in place, and
        # the reopen bullet paid for the pinned-copy bullet it replaced - so the cap stood at
        # 603. It came down by seventeen for the one-home rule (job j-0415): the three writing
        # rules moved to the crew skill whole, with their two worked examples, and the
        # reviewer's seat rules are pointed at instead of copied, while main's reopen bullet
        # stayed. A cap is the file's real length now, not a ceiling it once reached. It moved
        # by two for the report's home (job j-0423): the one place a worker's answer file goes,
        # pointed at from here rather than defined twice. It moved by ten for questions on the
        # board (job t-1894): a question and its record are one act, the closed-task fallback,
        # and the start routine's line that the board is the only list of what waits on him.
        self.assertLessEqual(len(read_skill().splitlines()), 598)


class AsciiTest(unittest.TestCase):
    def test_every_text_file_in_the_repo_is_ascii(self) -> None:
        offenders: list[str] = []
        for path in sorted(REPO.rglob("*")):
            if ".git" in path.parts or not path.is_file():
                continue
            if path.suffix not in TEXT_SUFFIXES and path.name not in TEXT_NAMES:
                continue
            raw = path.read_bytes()
            try:
                raw.decode("ascii")
            except UnicodeDecodeError:
                offenders.append(str(path.relative_to(REPO)))
        self.assertEqual(offenders, [], "non-ASCII characters found")


class ReadmeTest(unittest.TestCase):
    def test_the_test_count_matches_the_suite(self) -> None:
        """A counted fact in the README is counted here, not remembered.

        The same number went stale once already (269 claimed, 696 real), so the
        README states the figure and this test counts the suite the way the
        tests gate does.
        """
        text = (REPO / "README.md").read_text(encoding="utf-8")
        match = re.search(r"(\d+)\s+tests, no dependencies", text)
        self.assertIsNotNone(match, "the README must state the suite size")
        counted = unittest.defaultTestLoader.discover(
            str(REPO / "tests"), top_level_dir=str(REPO)
        ).countTestCases()
        self.assertEqual(int(match.group(1)), counted, "the README test count is stale")


if __name__ == "__main__":
    unittest.main()
