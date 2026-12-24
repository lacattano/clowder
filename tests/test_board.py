from __future__ import annotations

import re
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from clowder import catchup as catchup_mod
from clowder import liveboard
from clowder.board import (
    DETAIL_OPEN_KEY,
    FILTER_OPEN_KEY,
    FILTER_SCRIPT,
    FILTERABLE_FIELDS,
    HISTORY_NAME,
    OLDER_DONE_CAP,
    OWNER_OPEN_KEY,
    OWNER_ROW_ATTR,
    UPCOMING_FACE,
    BoardAgent,
    BoardData,
    _task_fields,
    finished_tasks,
    model_rollup,
    open_tasks,
    recent_answers,
    render_board,
    render_history,
    running_now,
    waiting_for_worker,
    waiting_on_you,
    worker_queue,
    write_board,
)
from clowder.defects import Defect
from clowder.dependencies import DependencyReport, PullRequest
from clowder.state import (
    CHANGES_REQUESTED,
    CLOSED,
    FAILED,
    PASSED,
    REPORTED,
    Decision,
    Job,
    Queued,
    StateStore,
    Task,
)
from clowder.timeutil import now_iso, to_iso
from tests.support import write_config


def task(task_id: str = "t-0001", **overrides: object) -> Task:
    base: dict[str, object] = {
        "id": task_id,
        "question": "does the site need a refund policy?",
        "brief": "scout: read the terms page",
        "shape": "scout",
        "agent": "verifier",
        "repo": "myrepo",
        "repo_path": "C:/code/myrepo",
        "job": "j-0001",
        "branch": "task/refund",
        "commit": "1a2b3c4",
        # Fresh by default, so a test only sees the quiet rule when it asks for it.
        "dispatched_at": now_iso(),
    }
    base.update(overrides)
    return Task(**base)  # type: ignore[arg-type]


def job(job_id: str = "j-0001", **overrides: object) -> Job:
    base: dict[str, object] = {
        "id": job_id,
        "label": "refund",
        "repo": "myrepo",
        "repo_path": "C:/code/myrepo",
        "worktree": "C:/code/myrepo/.worktrees/maker",
        "branch": "task/refund",
        "base": "main",
        "agent": "maker",
        "created_at": "2026-09-27T09:00:00Z",
    }
    base.update(overrides)
    return Job(**base)  # type: ignore[arg-type]


def queued(item_id: str = "q-0001", **overrides: object) -> Queued:
    base: dict[str, object] = {
        "id": item_id,
        "brief": "ship: add the refund page",
        "repo": "myrepo",
        "why": "the space holds an open job",
        "agent": "maker",
    }
    base.update(overrides)
    return Queued(**base)  # type: ignore[arg-type]


def dropped(item_id: str = "q-0009", **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "item": item_id,
        "question": "can the docker images be a tenth of their size?",
        "reason": "already merged under PR #27",
        "by": "topcat",
        "at": "2026-10-01T09:40:00Z",
        "repo": "myrepo",
    }
    base.update(overrides)
    return base


def old_task(task_id: str = "t-0001", **overrides: object) -> Task:
    """A step that has been open long enough to be worth a second look."""
    return task(task_id, dispatched_at="2020-01-01T00:00:00Z", **overrides)


def agent(name: str = "maker", **overrides: object) -> BoardAgent:
    base: dict[str, object] = {
        "name": name,
        "pane_id": "w1:p1",
        "status": "idle",
        "space": "C:/code/myrepo/.worktrees/maker",
        "branch": "task/refund",
        "commit": "1a2b3c4",
    }
    base.update(overrides)
    return BoardAgent(**base)  # type: ignore[arg-type]


def data(**overrides: object) -> BoardData:
    base: dict[str, object] = {
        "tasks": [],
        "jobs": [],
        "agents": [],
        "state_path": "C:/state.json",
        "generated_at": "2026-09-27 10:00",
    }
    base.update(overrides)
    return BoardData(**base)  # type: ignore[arg-type]


class RenderTest(unittest.TestCase):
    def test_the_page_stands_alone(self) -> None:
        html = render_board(data())
        self.assertTrue(html.startswith("<!doctype html>"))
        self.assertIn("<title>clowder board</title>", html)
        self.assertIn("<style>", html, "the page carries its own styles")
        self.assertNotIn("http://", html.split("<body>")[0], "no external assets")
        self.assertNotIn("src=", html)

    def test_the_page_carries_no_control_characters(self) -> None:
        # A broken CSS escape in the Done header ("\25b8 ") was read by Python as
        # an octal control byte, so the browser showed a stray "b8"/"be". The page
        # must carry no control byte other than tab, newline or carriage return.
        html = render_board(data(jobs=[job()], tasks=[task()]))
        bad = sorted(
            {hex(ord(char)) for char in html if ord(char) < 32 and char not in "\t\n\r"}
        )
        self.assertEqual(bad, [], f"control characters in the page: {bad}")

    def test_the_done_header_reads_done_cleanly(self) -> None:
        html = render_board(data())
        self.assertIn("<span class='colhead'>Done</span>", html)
        self.assertNotIn("25b8", html, "no collapsed marker escape")
        self.assertNotIn("25be", html, "no open marker escape")

    def test_the_page_reloads_only_while_work_runs(self) -> None:
        # The meta refresh runs only while a step is open: an idle tab must not re-read
        # a big file every 15 seconds. On return from a hidden tab the script reloads
        # too. The scroll place, opened details and filters survive the reload.
        idle = render_board(data())
        busy = render_board(data(tasks=[task(job=None)]))
        self.assertNotIn('http-equiv="refresh"', idle, "no timer while idle")
        self.assertIn('<meta http-equiv="refresh" content="15">', busy)
        self.assertIn(
            '<meta http-equiv="refresh" content="15">',
            busy.split("<body>")[0],
            "the reload belongs in the head",
        )
        for page in (idle, busy):
            self.assertIn("clowder-scroll", page, "the place he was reading is kept")
            self.assertIn("Last updated ", page)
            self.assertIn('data-stale="10"', page)
            self.assertIn(DETAIL_OPEN_KEY, page, "open details are kept")
            self.assertIn(FILTER_OPEN_KEY, page, "filters are kept")
            self.assertIn("visibilitychange", page, "a hidden tab refreshes on return")
            self.assertIn("location.reload()", page)

    def test_the_page_shows_when_it_was_drawn_and_what_changed_since_the_last_draw(
        self,
    ) -> None:
        html = render_board(
            data(
                drawn_at="2026-09-27T10:00:00",
                last_change_at="2026-09-27T09:45:00",
            ),
            previous_draw="2026-09-27T09:30:00",
            previous_record="2026-09-27T09:30:00",
        )
        self.assertIn("Drawn at 2026-09-27 10:00.", html)
        self.assertIn("Something has changed since the page drawn at 2026-09-27 09:30.", html)
        self.assertNotIn("record", html.split('id="drawn"', 1)[1].split("</p>", 1)[0])

    def test_a_page_with_nothing_new_since_the_last_draw_says_so(self) -> None:
        html = render_board(
            data(
                drawn_at="2026-09-27T10:00:00",
                last_change_at="2026-09-27T09:20:00",
            ),
            previous_draw="2026-09-27T09:30:00",
            previous_record="2026-09-27T09:20:00",
        )
        self.assertIn("Nothing has changed since the page drawn at 2026-09-27 09:30.", html)
        self.assertNotIn("out of date", html)

    def test_a_write_and_a_draw_in_the_same_second_are_not_a_change(self) -> None:
        # The reviewer's case 4: a command wrote the record at 09:15:07 and drew the page
        # in that same second, so the old draw stamp equalled the newest record moment.
        # A redraw with nothing written must not claim the copy was out of date.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "board.html"
            write_board(
                data(
                    drawn_at="2026-09-27T09:15:07",
                    last_change_at="2026-09-27T09:15:07",
                ),
                path,
            )
            write_board(
                data(
                    drawn_at="2026-09-27T09:16:00",
                    last_change_at="2026-09-27T09:15:07",
                ),
                path,
            )
            html = path.read_text(encoding="utf-8")
        self.assertIn("Nothing has changed since the page drawn at 2026-09-27 09:15.", html)
        self.assertNotIn("out of date", html)
        self.assertNotIn("Something has changed", html)

    def test_a_newest_moment_that_moved_backwards_is_announced(self) -> None:
        # Case 10: the queue item holding the newest moment was dropped, so the record's
        # newest moment fell. The page must not say nothing changed while something left.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "board.html"
            write_board(
                data(
                    drawn_at="2026-09-27T09:35:00",
                    last_change_at="2026-09-27T10:00:00",
                ),
                path,
            )
            write_board(
                data(
                    drawn_at="2026-09-27T09:40:00",
                    last_change_at="2026-09-27T09:20:00",
                ),
                path,
            )
            html = path.read_text(encoding="utf-8")
        self.assertIn("Something has changed since the page drawn at 2026-09-27 09:35.", html)
        self.assertNotIn("Nothing has changed", html)

    def test_the_first_write_into_an_empty_record_is_announced(self) -> None:
        # Case 9: a page drawn from an empty record carries an empty record stamp. The
        # first write after it is a change, not "no previous record".
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "board.html"
            write_board(data(drawn_at="2026-09-27T09:35:00"), path)
            write_board(
                data(
                    drawn_at="2026-09-27T09:40:00",
                    last_change_at="2026-09-27T09:38:00",
                ),
                path,
            )
            html = path.read_text(encoding="utf-8")
        self.assertIn("Something has changed since the page drawn at 2026-09-27 09:35.", html)

    def test_a_quiet_redraw_in_the_same_minute_names_the_copy_not_the_time_twice(self) -> None:
        # The quiet case he sees most: the same minute printed twice, one line apart,
        # read like the page arguing with itself.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "board.html"
            write_board(
                data(
                    drawn_at="2026-09-27T09:15:10",
                    last_change_at="2026-09-27T09:15:10",
                ),
                path,
            )
            write_board(
                data(
                    drawn_at="2026-09-27T09:15:50",
                    last_change_at="2026-09-27T09:15:10",
                ),
                path,
            )
            html = path.read_text(encoding="utf-8")
        self.assertIn("Nothing has changed since the copy you had open.", html)
        drawn = html.split('id="drawn"', 1)[1].split("</p>", 1)[0]
        self.assertEqual(drawn.count("09:15"), 1, "the same minute is named once")

    def test_a_change_inside_one_minute_does_not_print_the_same_time_twice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "board.html"
            write_board(
                data(
                    drawn_at="2026-09-27T09:15:10",
                    last_change_at="2026-09-27T09:15:10",
                ),
                path,
            )
            write_board(
                data(
                    drawn_at="2026-09-27T09:15:50",
                    last_change_at="2026-09-27T09:15:40",
                ),
                path,
            )
            html = path.read_text(encoding="utf-8")
        self.assertIn("The copy you had open was out of date. This one is current.", html)
        drawn = html.split('id="drawn"', 1)[1].split("</p>", 1)[0]
        self.assertEqual(drawn.count("09:15"), 1, "the same minute is named once")

    def test_a_redraw_reads_the_older_stamp_and_detects_the_change(self) -> None:
        # The page a command replaces is the one in his browser. Its stamp is read back
        # from the file, so the redraw can say what moved while that copy was up.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "board.html"
            write_board(
                data(
                    drawn_at="2026-09-27T09:30:00",
                    last_change_at="2026-09-27T09:30:00",
                ),
                path,
            )
            first = path.read_text(encoding="utf-8")
            self.assertIn("Drawn at 2026-09-27 09:30.", first)
            self.assertNotIn("out of date", first, "the first draw has nothing to compare")

            write_board(
                data(
                    drawn_at="2026-09-27T10:00:00",
                    last_change_at="2026-09-27T09:45:00",
                ),
                path,
            )
            second = path.read_text(encoding="utf-8")
        self.assertIn(
            "Drawn at 2026-09-27 10:00.", second, "a redraw reports the current stamp"
        )
        self.assertIn("Something has changed since the page drawn at 2026-09-27 09:30.", second)

    def test_a_quiet_record_still_reports_a_change_since_the_last_draw(self) -> None:
        # The change is caught by the stamps, not by the in-flight reload: with nothing
        # running the page still names the old draw and the change.
        html = render_board(
            data(
                drawn_at="2026-09-27T10:00:00",
                last_change_at="2026-09-27T09:45:00",
            ),
            previous_draw="2026-09-27T09:30:00",
            previous_record="2026-09-27T09:30:00",
        )
        self.assertNotIn('http-equiv="refresh"', html, "nothing runs, so no timer")
        self.assertIn("Something has changed since the page drawn at 2026-09-27 09:30.", html)

    def test_the_drawn_line_carries_no_internals(self) -> None:
        # His words: no file, no command, no render machinery - and one plain sentence
        # about what a look is. The old "redraw by another command" is the d-0094 phrase.
        html = render_board(
            data(
                drawn_at="2026-09-27T10:00:00",
                last_change_at="2026-09-27T09:45:00",
            ),
            previous_draw="2026-09-27T09:30:00",
            previous_record="2026-09-27T09:30:00",
        )
        drawn = html.split('id="drawn"', 1)[1].split("</p>", 1)[0]
        for internals in ("state.json", "redraw", "command", "meta ", "generated", "JSON"):
            self.assertNotIn(internals, drawn)
        self.assertIn("A look is marked by the front door", drawn)
        self.assertNotIn("Only opening the page counts as a look", drawn)
        self.assertNotIn("redraw by another command", html)

    def test_the_page_shows_when_it_was_generated_and_when_it_last_changed(self) -> None:
        html = render_board(
            data(
                generated_at="2026-09-27 10:00",
                last_change="2026-09-27 09:15",
            )
        )
        self.assertIn("generated 2026-09-27 10:00", html)
        self.assertIn("last change 2026-09-27 09:15", html)

    def test_a_page_with_nothing_in_flight_shows_no_frozen_age(self) -> None:
        # Drawn at 10:00, last looked at 09:15, nothing recorded since 09:15: the page
        # says the look, not the draw. "generated 10:00" alone would read as fresh
        # when nothing has happened.
        html = render_board(
            data(
                generated_at="2026-09-27 10:00",
                # Naive timestamps here: the page stores UTC and shows local, which a
                # test cannot pin without knowing the machine's zone.
                last_looked="2026-09-27T09:15:00",
                last_change="2026-09-27 09:15",
            )
        )
        self.assertIn("Nothing has landed since you last looked at 2026-09-27 09:15.", html)
        self.assertIn('data-stale="10"', html, "the page says when it counts as stale")

    def test_the_changed_section_reads_the_last_look_not_the_draw(self) -> None:
        # The defect seen on 2026-10-30: the reference was the draw, and every command
        # draws, so the section could never show anything. A draw is not a look.
        html = render_board(
            data(
                generated_at="2026-09-27 10:00",
                last_looked="2026-09-27T09:15:00",
            )
        )
        self.assertIn("Nothing has landed since you last looked at 2026-09-27 09:15.", html)
        self.assertNotIn("last drawn", html)
        self.assertNotIn("first draw", html)

    def test_a_page_with_no_look_does_not_claim_it_was_just_drawn(self) -> None:
        html = render_board(data(generated_at="2026-09-27 10:00"))
        self.assertIn("You have not looked at this page yet", html)
        self.assertNotIn("first draw", html)
        self.assertNotIn("last drawn", html)

    def test_every_section_is_present_even_when_empty(self) -> None:
        html = render_board(data())
        for heading in (
            "Waiting on you",
            "Dependency pull requests",
            "Running now",
            "What landed since you last looked",
            "Upcoming",
            "In Progress",
            "Done",
            "All records",
            "Older done",
            "Full changed history",
            "Agents and spaces",
            "Answers",
        ):
            self.assertIn(heading, html)
        self.assertIn("Nothing is recorded as waiting on you.", html)
        for dropped_heading in ("Dropped from the queue", "By model", "For the front door"):
            self.assertNotIn(dropped_heading, html, "audit data moved to the history page")
        history = render_history(data())
        self.assertIn("Nothing is waiting for the front door.", history)
        self.assertIn("No queue item has been dropped.", history)
        self.assertIn("Dropped from the queue", history)

    def test_an_open_step_is_shown(self) -> None:
        html = render_board(data(tasks=[task(job=None)], agents=[agent()]))
        doing = html[html.index("rows-doing") : html.index("rows-done")]
        self.assertIn("t-0001", doing)
        self.assertIn("does the site need a refund policy?", doing)
        self.assertIn("in progress", doing)

    def test_an_answer_is_shown_with_its_usage(self) -> None:
        answered = task(
            status=REPORTED,
            answer="Yes - the terms page is a placeholder.",
            usage={"total_tokens": 8200, "cost_total": 0.001},
        )
        html = render_board(data(tasks=[answered]))
        self.assertIn("Yes - the terms page is a placeholder.", html)
        self.assertIn("8.2k", html)
        self.assertIn("$0.0010", html)

    def test_a_closed_job_is_marked_as_such(self) -> None:
        html = render_board(data(jobs=[job(status=CLOSED)]))
        self.assertIn("closed", html)
        self.assertIn("refund", html)

    def test_the_job_card_folds_the_owner_s_gates(self) -> None:
        # The pass and the merge word are off the card face now; they are folded
        # into the details line, so the record is never lost.
        passed = job(pass_at="2026-09-29T10:00:00Z", pass_by="lacattano")
        html = render_board(data(jobs=[passed]))
        self.assertIn("details", html)
        self.assertIn("pass yes", html)
        self.assertIn("word no", html)

    def test_a_queued_item_is_to_do_not_the_owner_s_work(self) -> None:
        html = render_board(data(queued=[queued()]))
        self.assertIn(
            "Nothing is recorded as waiting on you.", html, "the owner has nothing to do"
        )
        owner = html.split("Waiting on you", 1)[1].split("Running now", 1)[0]
        self.assertNotIn("q-0001", owner, "a queued item is not the owner's work")
        todo = html[html.index("rows-todo") : html.index("rows-doing")]
        self.assertIn("q-0001", todo)
        self.assertIn("the space holds an open job", todo)

    def test_the_worker_section_names_the_front_door(self) -> None:
        history = render_history(data(front_door_name="topcat"))
        self.assertIn("Nothing is waiting for topcat.", history)

    def test_the_front_door_name_is_used_when_its_list_is_not_empty(self) -> None:
        history = render_history(
            data(
                tasks=[old_task()],
                agents=[agent("verifier", status="idle")],
                front_door_name="topcat",
            )
        )
        front = history.split("<h2>For topcat", 1)[1].split("</section>", 1)[0]
        self.assertIn("no answer", front)

    def test_a_dropped_item_is_history_not_work(self) -> None:
        page = data(dropped=[dropped()])
        html = render_board(page)
        self.assertNotIn("Dropped from the queue", html)
        history = render_history(page)
        self.assertIn("Dropped from the queue", history)
        dropped_part = history.split("Dropped from the queue", 1)[1]
        self.assertIn("q-0009", dropped_part)
        self.assertIn("already merged under PR #27", dropped_part)
        self.assertIn("topcat", dropped_part)
        upcoming = html.split("<section id='upcoming'", 1)[1].split("</section>", 1)[0]
        self.assertNotIn("q-0009", upcoming, "a dropped item is not queued")

    def test_the_drop_history_is_newest_first(self) -> None:
        history = render_history(
            data(
                dropped=[
                    dropped("q-0009", question="the first drop"),
                    dropped("q-0010", question="the second drop"),
                ]
            )
        ).split("Dropped from the queue", 1)[1]
        self.assertLess(history.index("q-0010"), history.index("q-0009"))


class LiveBoardTest(unittest.TestCase):
    """The page a state write writes by itself, and what it keeps off the first screen.

    One command writes the file (`clowder board`); every other write is the record's
    own save, which is what these tests pin.
    """

    def test_a_state_mutation_rewrites_the_page(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            store.save()
            page = Path(tmp) / "board.html"
            self.assertTrue(page.is_file(), "the first save writes the page")
            before = page.read_text(encoding="utf-8")
            stamp = page.stat().st_mtime_ns
            time.sleep(0.05)
            store.add(
                Task(
                    id="t-0001",
                    question="does the site need a refund policy?",
                    brief="scout: read the terms page",
                    shape="scout",
                    agent="verifier",
                    repo="myrepo",
                    repo_path="C:/code/myrepo",
                )
            )
            store.save()
            after = page.read_text(encoding="utf-8")
            self.assertGreater(page.stat().st_mtime_ns, stamp, "the file was rewritten")
            self.assertNotEqual(before, after, "the page carries the new record")
            self.assertIn("t-0001", after)

    def test_the_page_says_when_it_was_last_written(self) -> None:
        html = render_board(data(generated_at="2026-11-19 17:20"))
        self.assertIn("Last updated 2026-11-19 17:20.", html)
        self.assertIn('data-stale="10"', html, "the script knows what stale means")

    def test_live_build_fills_a_github_pr_url_from_the_origin_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "myrepo"
            (repo / ".git").mkdir(parents=True)
            (repo / ".git" / "config").write_text(
                '[core]\n\tbare = false\n[remote "origin"]\n'
                "\turl = git@github.com:lacattano/clowder.git\n",
                encoding="utf-8",
            )
            store = StateStore(Path(tmp) / "state.json")
            store.add_job(job("j-0001", pr="12", repo_path=str(repo)))
            board = liveboard.build(store)
        self.assertEqual(
            board.pr_urls.get("j-0001"),
            "https://github.com/lacattano/clowder/pull/12",
        )

    def test_a_long_brief_is_folded_not_printed(self) -> None:
        # "No queue item or finished step may print its full brief": the line holds a
        # clipped preview, and the whole text is behind the toggle.
        long_brief = "ship: " + "x" * 600
        html = render_board(data(queued=[queued(brief=long_brief)]))
        folded = html.split("<details class='more'><summary>", 1)[1]
        summary = folded.split("</summary>", 1)[0]
        self.assertLess(len(summary), 300, "the line is a couple of lines, not a brief")
        self.assertNotIn("x" * 300, summary)
        self.assertIn("x" * 600, folded.split("</summary>", 1)[1], "nothing is dropped")

    def test_a_step_finished_before_the_window_is_behind_the_history_toggle(self) -> None:
        old = task("t-0001", status=REPORTED, reported_at="2026-01-01T00:00:00Z")
        fresh = task("t-0002", status=REPORTED, reported_at=now_iso())
        html = render_board(data(tasks=[old, fresh]))
        first_screen = html.split('<details class="history"', 1)[0]
        self.assertIn("t-0002", first_screen)
        self.assertNotIn(
            "t-0001", first_screen, "an item older than a day is not on the first screen"
        )
        history = html.split('<details class="history"', 1)[1]
        self.assertIn("t-0001", history, "it is folded, not dropped")

    def test_a_runner_with_no_live_read_says_unknown_never_working(self) -> None:
        # A step with no report and no live read: the page must not call it fine.
        line = running_now(data(tasks=[old_task()], live_ok=False))[0]
        self.assertIn("unknown", line)

    def test_a_job_with_no_branch_says_unknown(self) -> None:
        html = render_board(data(jobs=[job(branch=None)]))
        self.assertIn("branch unknown", html)

    def test_a_failing_page_write_does_not_fail_the_command(self) -> None:
        # The record is saved; the page is one warning. A board that cannot be written
        # must never cost the command the owner actually asked for.
        import contextlib
        import io
        from unittest import mock

        from clowder import board, cli

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            (Path(tmp) / "myrepo").mkdir()
            config = write_config(
                Path(tmp) / "clowder.config.toml",
                workspace={"root": tmp},
                repos={"myrepo": str(Path(tmp) / "myrepo")},
                state={"path": str(state)},
            )
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(board, "write_board", side_effect=OSError("disk full")),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                code = cli.main(
                    [
                        "--config",
                        str(config),
                        "queue",
                        "add",
                        "myrepo",
                        "ship: add the refund page",
                        "--agent",
                        "maker",
                        "--why",
                        "the space holds an open job",
                    ]
                )
            self.assertEqual(code, 0, "the queue item was recorded")
            self.assertTrue(state.is_file(), "the record is saved")
            self.assertIn("could not be written", err.getvalue())
            self.assertIn("disk full", err.getvalue())


class WaitingTest(unittest.TestCase):
    def test_a_reload_keeps_an_opened_owner_row_open(self) -> None:
        # d-0236: the page is rewritten by every state change and re-read by the browser,
        # which closed the detail he had just opened. Each row carries a key of its own,
        # and the script remembers the open ones by that key, so a re-render reopens it.
        first = task(
            "t-0041",
            owner_item="the team-page design is ready",
            owner_item_at="2026-12-10T09:00:00Z",
            owner_detail="A costs X.",
        )
        page = render_board(data(tasks=[first]))
        keys = re.findall(r'data-owner-row="([^"]+)"', page)
        self.assertEqual(keys, ["decision:t-0041"], "the key is the row's own record")
        self.assertIn(OWNER_OPEN_KEY, page, "the open rows have one store")
        self.assertIn("row.open = true", page, "the saved row is reopened after render")
        # The markup and the script must name the same two strings; a rename on one
        # side alone would quietly lose the open state, and no browser run is in CI.
        self.assertIn(OWNER_ROW_ATTR, FILTER_SCRIPT)
        self.assertIn(OWNER_OPEN_KEY, FILTER_SCRIPT)
        # The same record drawn again - the reload he sees - carries the same key, so a
        # row saved as open is found by name and not by where it happened to sit.
        again = render_board(data(tasks=[first]))
        self.assertEqual(re.findall(r'data-owner-row="([^"]+)"', again), keys)

    def test_a_row_that_leaves_does_not_open_the_row_in_its_place(self) -> None:
        # Two open decisions, then the first clears. The second now sits where the first
        # sat, but it carries its own key, so the first row's saved open state cannot
        # open it: a key is a name, never a position.
        gone = task(
            "t-0041",
            owner_item="first",
            owner_item_at="2026-12-10T09:00:00Z",
            owner_detail="the first detail",
        )
        survivor = task(
            "t-0042",
            owner_item="second",
            owner_item_at="2026-12-10T10:00:00Z",
            owner_detail="the second detail",
        )
        before = re.findall(
            r'data-owner-row="([^"]+)"', render_board(data(tasks=[gone, survivor]))
        )
        after = re.findall(r'data-owner-row="([^"]+)"', render_board(data(tasks=[survivor])))
        self.assertEqual(sorted(before), ["decision:t-0041", "decision:t-0042"])
        self.assertEqual(after, ["decision:t-0042"], "the survivor keeps its own key")
        self.assertNotIn("decision:t-0041", after, "the row that left cannot be reopened")

    def test_a_departed_row_s_key_never_lands_on_another_record(self) -> None:
        # The reviewer's blocker, without a browser. Because a cleared decision's
        # survivor takes over the change's name, a name is not a record: keyed by name,
        # the departed row's saved key was the successor's key, and the successor
        # rendered open though nobody opened it. Keyed by the record, page B carries the
        # survivor's own key and never the departed one. Pure Python, so CI runs it.
        change = job("j-0001", pr="116")
        first = task(
            "t-0041",
            job="j-0001",
            owner_item="refund or credit?",
            owner_item_at="2026-12-10T09:00:00Z",
            owner_detail="A costs X.",
        )
        second = task(
            "t-0042",
            job="j-0001",
            owner_item="14 days or 30?",
            owner_item_at="2026-12-10T10:00:00Z",
            owner_detail="B costs Y.",
        )

        def key_on(lines: list[str], heading: str) -> str:
            line = next(line for line in lines if heading in line)
            match = re.search(r'data-owner-row="([^"]+)"', line)
            self.assertIsNotNone(match, "the row has no key to remember it by")
            return match.group(1)

        page_a = waiting_on_you(data(jobs=[change], tasks=[first, second]))
        page_b = waiting_on_you(data(jobs=[change], tasks=[second]))
        departed = key_on(page_a, "refund or credit?")
        survivor_before = key_on(page_a, "14 days or 30?")
        survivor_after = key_on(page_b, "14 days or 30?")

        self.assertNotEqual(survivor_before, departed, "two records, two keys")
        self.assertEqual(survivor_after, survivor_before, "the survivor keeps its own key")
        self.assertNotIn(departed, "\n".join(page_b), "the departed key is not in page B")
        # The page carries these same keys, so this is what the script reads.
        self.assertIn(departed, render_board(data(jobs=[change], tasks=[first, second])))
        self.assertNotIn(departed, render_board(data(jobs=[change], tasks=[second])))

    def test_two_decisions_on_one_change_answer_to_different_names(self) -> None:
        # A decision outlives the step that made it, so a closed step's decision and a
        # later step's decision on the same job both stand. Both rows used to render the
        # change's name with the same reply word, so a reply by that name named neither
        # (the review of j-0379 built this shape and saw two "PR 116" rows).
        change = job("j-0001", pr="116")
        first = task(
            "t-0041",
            job="j-0001",
            open_decision="refund or credit?",
            created_at="2026-12-10T09:00:00Z",
        )
        second = task(
            "t-0042",
            job="j-0001",
            open_decision="14 days or 30?",
            created_at="2026-12-10T10:00:00Z",
        )
        lines = waiting_on_you(data(jobs=[change], tasks=[first, second]))
        self.assertEqual(len(lines), 2)
        # One row keeps the change's name; the other answers to its own task id, so each
        # name reaches exactly one question.
        self.assertEqual(sum(line.count("PR 116") for line in lines), 1)
        self.assertEqual(sum(line.count("t-0042") for line in lines), 1)
        named = next(line for line in lines if "PR 116" in line)
        other = next(line for line in lines if "t-0042" in line)
        self.assertIn("refund or credit?", named)
        self.assertNotIn("14 days or 30?", named)
        self.assertIn("14 days or 30?", other)
        self.assertNotIn("refund or credit?", other)

    def test_when_the_named_decision_clears_the_survivor_shows_the_name_it_answers_to(
        self,
    ) -> None:
        # The row holding the change's name clears, so the next row on that change takes
        # the name over. It is reachable by the name it now shows, and by no other.
        change = job("j-0001", pr="116")
        survivor = task(
            "t-0042",
            job="j-0001",
            open_decision="14 days or 30?",
            created_at="2026-12-10T10:00:00Z",
        )
        lines = waiting_on_you(data(jobs=[change], tasks=[survivor]))
        self.assertEqual(len(lines), 1)
        self.assertIn("PR 116", lines[0], "the survivor now carries the change's name")
        self.assertNotIn("t-0042", lines[0], "and no longer answers to the old one")
        self.assertIn("14 days or 30?", lines[0])
        self.assertEqual(sum(line.count("PR 116") for line in lines), 1)

    def test_an_owner_item_and_a_merge_line_keep_the_shared_name(self) -> None:
        # The decision, stated: their reply words differ, and a reply is the name plus the
        # word, so the pair is unambiguous. Both rows name the change; falling back to the
        # job id here would name one change twice at once.
        change = job(
            "j-0001",
            pr="116",
            pass_at="2026-12-10T09:30:00Z",
            published_at="2026-12-10T10:00:00Z",
        )
        # The step carrying the item is closed - a recorded question outlives it - so the
        # job has no open step and its merge line is offered too.
        item = task(
            "t-0041",
            job="j-0001",
            status=CLOSED,
            owner_item="reply pass on the refund change",
            owner_item_at="2026-12-10T09:00:00Z",
        )
        lines = waiting_on_you(data(jobs=[change], tasks=[item]))
        self.assertEqual(len(lines), 2)
        # The row key is not a name on the page: count what he reads.
        visible = [re.sub(r'data-owner-row="[^"]*"', "", line) for line in lines]
        self.assertEqual(sum(line.count("PR 116") for line in visible), 2)
        merge_line = next(line for line in lines if "reply merge" in line)
        item_line = next(line for line in lines if "reply with your answer" in line)
        self.assertIn("PR 116", merge_line)
        self.assertIn("PR 116", item_line)
        # The pair he replies with is unique: one row is answered by the merge word, the
        # other by an answer of his own.
        self.assertNotEqual(merge_line, item_line)

    def test_a_change_with_a_pull_request_shows_its_number(self) -> None:
        # The name he replies with is the change's own. A pull request number wins
        # over the job number, because that is the handle he reads in GitHub.
        merge = job("j-0378", pr="110", pass_at=now_iso(), published_at=now_iso())
        waiting = waiting_on_you(data(jobs=[merge]))
        self.assertEqual(len(waiting), 1)
        # The row key holds the job id; it is not a name on the page, so count what he
        # reads.
        visible = re.sub(r'data-owner-row="[^"]*"', "", waiting[0])
        visible = re.sub(r"<a class='card-link'[^>]*>|</a>", "", visible)
        self.assertIn("PR 110", visible)
        self.assertNotIn("j-0378", visible, "the pull request number is the name")

    def test_a_change_without_a_pull_request_shows_the_job_number(self) -> None:
        passed = job("j-0378", pass_at=now_iso(), published_at=now_iso())
        waiting = waiting_on_you(data(jobs=[passed]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("j-0378", waiting[0])
        self.assertNotIn("PR ", waiting[0], "no number was recorded, so none is shown")

    def test_a_decision_with_no_job_shows_the_task_number(self) -> None:
        waiting = waiting_on_you(data(tasks=[task("t-0042", open_decision="14 days or 30?")]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("<b class='owner-name'>t-0042</b>", waiting[0])

    def test_a_decision_on_a_change_shows_the_change_s_name(self) -> None:
        # A task belongs to a job, and the job belongs to the change: the line names
        # the change, and only falls back to the task when it has no job.
        change = job("j-0378", pr="110")
        item = task("t-0042", job="j-0378", open_decision="14 days or 30?")
        waiting = waiting_on_you(data(jobs=[change], tasks=[item]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("<b class='owner-name'>PR 110</b>", waiting[0])
        self.assertNotIn("t-0042", waiting[0], "the change's name is enough")

    def test_not_yours_shows_no_job_or_task_number(self) -> None:
        # Not yours is the front door's work, not his: he never asked for a handle
        # there, and one would only invite him to reply to it.
        passed = job("j-0378", pr="110", pass_at=now_iso())
        page = data(jobs=[passed])
        self.assertEqual(waiting_on_you(page), [])
        worker = " ".join(waiting_for_worker(page))
        self.assertIn("not yours", worker)
        self.assertIn("refund", worker)
        self.assertNotIn("j-0378", worker)
        self.assertNotIn("PR 110", worker)

    def test_a_long_change_name_keeps_the_row_on_one_line(self) -> None:
        long_title = "the refund page that tells a customer what they get back " * 6
        merge = job(
            "j-0378",
            title=long_title,
            pr="110",
            pass_at=now_iso(),
            published_at=now_iso(),
        )
        lines = waiting_on_you(data(jobs=[merge]))
        self.assertEqual(len(lines), 1, "one change, one line")
        # The detail is folded behind a click and keeps its own breaks; the row he
        # reads is one line.
        self.assertNotIn("\n", lines[0].split("<details", 1)[0], "the row is one line")
        self.assertIn("PR 110", lines[0])
        self.assertIn(long_title.strip(), lines[0], "the change is not clipped")
        self.assertIn("reply merge", lines[0], "the word that answers it is on the line")

    def test_a_decision_waits_on_the_human(self) -> None:
        waiting = waiting_on_you(data(tasks=[task(open_decision="14 days or 30?")]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("decision", waiting[0])
        self.assertIn("14 days or 30?", waiting[0])
        self.assertIn("reply with your answer", waiting[0], "the word that answers it")
        self.assertIn("waited", waiting[0], "how long it has waited")
        # The task belongs to no job, so its own id is the name he replies with.
        self.assertIn("t-0001", waiting[0], "the name he answers with")

    def test_an_answered_decision_does_not_wait(self) -> None:
        answered = task(
            open_decision="14 days or 30?",
            decision_answer="14 days",
            decision_answered_at="2026-09-29T10:00:00Z",
        )
        self.assertEqual(waiting_on_you(data(tasks=[answered])), [])

    def test_an_owner_item_waits_on_the_human(self) -> None:
        waiting = waiting_on_you(
            data(
                tasks=[
                    task(
                        owner_item="the team-page design is ready, in this chat",
                        owner_item_at=now_iso(),
                    )
                ]
            )
        )
        self.assertEqual(len(waiting), 1)
        self.assertIn("your move", waiting[0])
        self.assertIn("the team-page design is ready", waiting[0])
        self.assertIn("reply with your answer", waiting[0])
        self.assertIn("waited", waiting[0])
        self.assertIn("t-0001", waiting[0], "the name he answers with")
        self.assertLess(
            waiting[0].index("the team-page design"),
            waiting[0].index("your move"),
            "the thing comes before the note about it",
        )

    def test_a_passed_change_renders_the_detail_written_for_him(self) -> None:
        # The page is drawn from the state file: no live read, no mux.
        held = job(
            "j-0001",
            reviewer="verifier",
            review_commit="a" * 40,
            handed_over_at=now_iso(),
            review_verdict=PASSED,
            review_detail=(
                "The refund page now says what a customer gets back."
                + chr(10)
                + "Passing means one read-through."
                + chr(10)
                + "Evidence: 371 tests and a driver run."
            ),
        )
        waiting = waiting_on_you(data(jobs=[held]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("what a customer gets back", waiting[0])
        self.assertIn("Passing means one read-through.", waiting[0])
        self.assertIn("Evidence: 371 tests and a driver run.", waiting[0])
        self.assertIn("owner-detail", waiting[0])

    def test_a_changes_requested_change_is_never_in_for_you(self) -> None:
        sent_back = job(
            "j-0001",
            reviewer="verifier",
            review_commit="a" * 40,
            handed_over_at=now_iso(),
            review_verdict=CHANGES_REQUESTED,
        )
        self.assertEqual(waiting_on_you(data(jobs=[sent_back])), [])
        html = render_board(data(jobs=[sent_back]))
        doing = html[html.index('id="rows-doing"') :]
        self.assertIn("changes requested", doing)

    def test_a_job_and_its_owner_item_are_one_line(self) -> None:
        held = job(
            "j-0001",
            title="the refund change",
            reviewer="verifier",
            review_commit="a" * 40,
            handed_over_at=now_iso(),
            review_verdict=PASSED,
            review_detail="The detail.",
        )
        item = task(
            job="j-0001",
            owner_item="reply pass on the refund change",
            owner_item_at=now_iso(),
        )
        waiting = waiting_on_you(data(jobs=[held], tasks=[item]))
        self.assertEqual(len(waiting), 1, "one decision, one line")
        self.assertIn("reply pass on the refund change", waiting[0])
        self.assertNotIn("<b>2.</b>", waiting[0])

    def test_a_long_owner_item_is_shown_in_full(self) -> None:
        item = "read every word of this: " + "x" * 600
        waiting = waiting_on_you(data(tasks=[task(owner_item=item, owner_item_at=now_iso())]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("x" * 600, waiting[0], "the owner item is not clipped")

    def test_an_owner_item_with_a_detail_renders_both_in_full(self) -> None:
        detail = "A: 14 days, costs X.\nB: 30 days, costs Y.\n" + "Recommend A. " * 60
        waiting = waiting_on_you(
            data(
                tasks=[
                    task(
                        owner_item="choose A or B",
                        owner_item_at=now_iso(),
                        owner_detail=detail,
                    )
                ]
            )
        )
        self.assertEqual(len(waiting), 1)
        self.assertIn("choose A or B", waiting[0], "the one line is still first")
        self.assertIn("owner-detail", waiting[0])
        self.assertIn("A: 14 days, costs X.", waiting[0])
        self.assertIn("costs Y.", waiting[0])
        self.assertIn(("Recommend A. " * 60).strip(), waiting[0], "the full detail, not a clip")
        self.assertIn(
            "costs X." + chr(10) + "B: 30 days",
            waiting[0],
            "the detail keeps its own line breaks instead of being flattened",
        )

    def test_an_owner_item_without_a_detail_has_no_detail_body(self) -> None:
        waiting = waiting_on_you(
            data(tasks=[task(owner_item="choose A or B", owner_item_at=now_iso())])
        )
        self.assertEqual(len(waiting), 1)
        self.assertIn("choose A or B", waiting[0])
        self.assertNotIn("owner-detail", waiting[0])

    def test_a_long_owner_detail_is_folded_not_printed(self) -> None:
        # One line each: the body he was shown before - the options and the cost - is
        # behind a click, so the top of the page stays a list and not an essay.
        body = "option A costs " + "q" * 400
        waiting = waiting_on_you(
            data(
                tasks=[task(owner_item="pick one", owner_detail=body, owner_item_at=now_iso())]
            )
        )
        self.assertEqual(len(waiting), 1)
        self.assertIn("<details", waiting[0])
        self.assertLess(waiting[0].index("<details"), waiting[0].index(body))

    def test_a_long_open_decision_is_shown_in_full(self) -> None:
        decision = "choose one: " + "y" * 600
        waiting = waiting_on_you(data(tasks=[task(open_decision=decision)]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("y" * 600, waiting[0], "the decision is not clipped")

    def test_a_long_question_beside_a_decision_is_shown_in_full(self) -> None:
        question = "what should we do about " + "z" * 600
        waiting = waiting_on_you(
            data(tasks=[task(open_decision="choose one", question=question)])
        )
        self.assertEqual(len(waiting), 1)
        self.assertIn(
            "z" * 600, waiting[0], "the question the decision is about is not clipped"
        )

    def test_owner_items_are_ordered_newest_first_by_name(self) -> None:
        first = task("t-0001", owner_item="choose A or B", owner_item_at="2026-10-01T10:00:00Z")
        second = task(
            "t-0002", owner_item="choose C or D", owner_item_at="2026-10-01T11:00:00Z"
        )
        waiting = waiting_on_you(data(tasks=[second, first]))
        # Newest first, by his instruction: the question he was asked a minute ago is
        # the one he is looking for. Each line carries its own name instead of a number
        # that moves, so the order can change without changing what he replies with.
        self.assertIn("<b class='owner-name'>t-0002</b>", waiting[0])
        self.assertIn("<span class='owner-title'>choose C or D</span>", waiting[0])
        self.assertIn("<b class='owner-name'>t-0001</b>", waiting[1])
        self.assertIn("<span class='owner-title'>choose A or B</span>", waiting[1])

    def test_two_items_in_the_same_second_put_the_newer_record_first(self) -> None:
        # The CI failure: a command writes two questions inside one second, so the
        # moments are equal. A sort on the moment alone kept the store's order, which
        # is oldest first, and the heading says newest first. The id is minted when the
        # work arrives, so it breaks the tie.
        first = task("t-0001", owner_item="choose A or B", owner_item_at="2026-10-01T10:00:00Z")
        second = task(
            "t-0002", owner_item="choose C or D", owner_item_at="2026-10-01T10:00:00Z"
        )
        waiting = waiting_on_you(data(tasks=[first, second]))
        self.assertIn("<span class='owner-title'>choose C or D</span>", waiting[0])
        self.assertIn("<span class='owner-title'>choose A or B</span>", waiting[1])

    def test_the_running_list_is_newest_first(self) -> None:
        page = data(
            tasks=[
                task("t-0001", job=None, dispatched_at="2026-10-01T09:00:00Z"),
                task("t-0002", job=None, dispatched_at="2026-10-01T11:00:00Z"),
            ]
        )
        running = running_now(page)
        self.assertIn("t-0002", running[0], "the step that just started is at the top")
        self.assertIn("t-0001", running[1])

    def test_the_queue_is_oldest_first(self) -> None:
        page = data(
            queued=[
                queued("q-0001", created_at="2026-10-01T11:00:00Z"),
                queued("q-0002", created_at="2026-10-01T09:00:00Z"),
            ]
        )
        queue = worker_queue(page)
        self.assertIn("q-0002", queue[0], "the item that has waited longest is at the top")
        self.assertIn("q-0001", queue[1])

    def test_finished_today_is_newest_first(self) -> None:
        page = data(
            tasks=[
                task("t-0001", status=REPORTED, reported_at=now_iso()),
                task(
                    "t-0002",
                    status=REPORTED,
                    reported_at=to_iso(datetime.now(UTC) - timedelta(minutes=5)),
                ),
            ]
        )
        recent, _ = finished_tasks(page)
        self.assertEqual([task.id for task in recent], ["t-0001", "t-0002"])

    def test_an_uncheckable_commit_is_a_worker_note_not_a_warning(self) -> None:
        notes = data(tasks=[task()], risk_notes={"t-0001": "unknown"})
        self.assertEqual(waiting_on_you(notes), [], "could not check is not work at risk")
        worker = " ".join(waiting_for_worker(notes))
        self.assertIn("could not check", worker)
        self.assertIn("t-0001", worker)

    def test_an_open_decision_carries_its_name_too(self) -> None:
        waiting = waiting_on_you(data(tasks=[task(open_decision="14 days or 30?")]))
        self.assertIn("<b class='owner-name'>t-0001</b>", waiting[0])
        self.assertIn("decision", waiting[0])
        self.assertIn("14 days or 30?", waiting[0])

    def test_owner_items_and_decisions_are_one_list(self) -> None:
        item = task("t-0001", owner_item="choose A or B", owner_item_at="2026-10-01T10:00:00Z")
        decision = task(
            "t-0002", open_decision="14 days or 30?", created_at="2026-10-01T11:00:00Z"
        )
        waiting = waiting_on_you(data(tasks=[item, decision]))
        self.assertIn("<b class='owner-name'>t-0002</b>", waiting[0])
        self.assertIn("14 days or 30?", waiting[0], "the newer question is first")
        self.assertIn("<b class='owner-name'>t-0001</b>", waiting[1])
        self.assertIn("choose A or B", waiting[1])

    def test_a_merge_and_an_empty_change_are_named(self) -> None:
        merge = " ".join(
            waiting_for_worker(data(tasks=[task()], risk_notes={"t-0001": "merge"}))
        )
        self.assertIn("merge commit", merge)
        self.assertNotIn("could not check", merge)
        empty = " ".join(
            waiting_for_worker(data(tasks=[task()], risk_notes={"t-0001": "empty"}))
        )
        self.assertIn("empty change", empty)
        self.assertNotIn("could not check", empty)

    def test_an_owner_item_naming_the_merge_is_the_only_line(self) -> None:
        # One decision, one line: an item that names the merge stands in for the
        # derived "your word" line on the same job.
        passed = job(pass_at=now_iso(), published_at=now_iso())
        item = task("t-0001", status=REPORTED, owner_item="merge the refund change")
        waiting = waiting_on_you(data(jobs=[passed], tasks=[item]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("owner-title", waiting[0])
        self.assertNotIn("your word", waiting[0])

    def test_an_item_about_another_thing_does_not_hide_the_merge_line(self) -> None:
        # The merge word is still his to give, so it must still be shown. Only an
        # item that names the merge stands in for it; a false hit would hide a
        # decision, which is worse than showing one twice.
        passed = job(pass_at=now_iso(), published_at=now_iso())
        item = task("t-0001", status=REPORTED, owner_item="choose the colours")
        waiting = waiting_on_you(data(jobs=[passed], tasks=[item]))
        self.assertEqual(len(waiting), 2)
        self.assertIn("choose the colours", " ".join(waiting))
        self.assertIn("your word", " ".join(waiting))

    def test_a_defect_seen_twice_waits_for_the_front_door_not_the_owner(self) -> None:
        # Opening the job is the front door's act, so this list belongs in the
        # worker section. One line and an id: the detail stays in the record.
        defect = Defect(
            id="d-0001",
            line="a step does not close when it reports",
            first_seen="2026-10-24T09:00:00Z",
            last_seen="2026-10-25T09:00:00Z",
            count=2,
            state="open",
        )
        page = data(repeated_defects=[defect])
        self.assertEqual(waiting_on_you(page), [], "none of this is the owner's act")
        worker = " ".join(waiting_for_worker(page))
        self.assertIn("seen twice, no job", worker)
        self.assertIn("d-0001", worker)
        self.assertIn("a step does not close when it reports", worker)
        self.assertIn("not enough", worker, "bumping the count is refused as a fix")

    def test_a_waiting_change_shows_the_reviewers_owner_line(self) -> None:
        # The owner could not decide from the row: it named the change and the commit,
        # but not what the change does. The reviewer's own report line is the body.
        held = job(
            "j-0001",
            reviewer="reviewer",
            review_commit="1a2b3c4",
            review_verdict=PASSED,
            handed_over_at=now_iso(),
            owner_line="The refund page now tells a customer what they get back.",
        )
        waiting = waiting_on_you(data(jobs=[held]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("The refund page now tells a customer what they get back.", waiting[0])
        self.assertIn("pass it so it can be published", waiting[0])
        self.assertIn("the checks then run", waiting[0], "what a pass commits him to")
        self.assertIn("merging is a separate word from you", waiting[0])
        self.assertIn("reply pass", waiting[0], "the reply words are unchanged")
        self.assertIn(
            "<b class='owner-name'>j-0001</b>", waiting[0], "the name he replies with"
        )
        self.assertIn("owner-detail", waiting[0], "the body is rendered under the row")

    def test_a_waiting_change_with_no_summary_says_so(self) -> None:
        held = job(
            "j-0001",
            reviewer="reviewer",
            review_commit="1a2b3c4",
            review_verdict=PASSED,
            handed_over_at=now_iso(),
        )
        waiting = waiting_on_you(data(jobs=[held]))
        self.assertIn("The review-ready detail was not recorded", waiting[0])
        self.assertIn("pass it so it can be published", waiting[0])

    def test_a_merge_row_body_says_what_the_word_does(self) -> None:
        passed = job(
            "j-0001",
            pass_at=now_iso(),
            published_at=now_iso(),
            owner_line="The refund page now tells a customer what they get back.",
        )
        waiting = waiting_on_you(data(jobs=[passed]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("The checks must pass before the merge.", waiting[0])
        self.assertEqual(
            waiting[0].count("checks"), 1, "the checks fact is said once in one glance"
        )
        self.assertIn("reply merge", waiting[0], "the reply words are unchanged")

    def test_a_change_that_moved_past_the_checked_commit_hides_the_old_summary(self) -> None:
        # The reviewer's real job: a review at 46a15d2 stored the line, the branch moved
        # to 2241842, and the row showed the earlier summary under the new commit. That
        # is exactly when he would read it as describing the code in front of him.
        held = job(
            "j-0001",
            reviewer="reviewer",
            review_commit="46a15d2",
            review_verdict=PASSED,
            handed_over_at=now_iso(),
            owner_line="The refund page now tells a customer what they get back.",
        )
        waiting = waiting_on_you(data(jobs=[held], rereview={"j-0001": "2241842"}))
        self.assertEqual(len(waiting), 1)
        self.assertNotIn(
            "tells a customer what they get back", waiting[0], "stale words withheld"
        )
        self.assertIn("written for an earlier check", waiting[0])
        self.assertIn("wait for the reviewer", waiting[0], "waiting is the obvious move")
        self.assertNotIn("could not be read", waiting[0], "the moved case says only that")
        self.assertIn("moved to 2241842", waiting[0], "the note still names both commits")
        self.assertIn("reply pass", waiting[0], "the reply words are unchanged")

        unconfirmed = waiting_on_you(data(jobs=[held], review_unconfirmed={"j-0001"}))
        self.assertNotIn("tells a customer what they get back", unconfirmed[0])
        self.assertIn("the current commit could not be read", unconfirmed[0])
        self.assertIn("wait for the reviewer", unconfirmed[0])
        self.assertNotIn(
            "written for an earlier check",
            unconfirmed[0],
            "the unread case must not claim the check is old",
        )

    def test_the_change_body_carries_no_internals(self) -> None:
        # His words only: no handle, no command, no file. The page keeps its draw stamp.
        held = job(
            "j-0001",
            reviewer="reviewer",
            review_commit="1a2b3c4",
            review_verdict=PASSED,
            handed_over_at=now_iso(),
            owner_line="The refund page now tells a customer what they get back.",
        )
        page = data(
            jobs=[held],
            generated_at="2026-09-27 10:00",
            drawn_at="2026-09-27T10:00:00",
        )
        html = render_board(page)
        body = html.split("class='owner-detail'", 1)[1].split("</div>", 1)[0]
        for internals in (
            "j-000",
            "t-000",
            "clowder",
            "commit",
            "state.json",
            "ship:",
            "scout:",
        ):
            self.assertNotIn(internals, body)
        self.assertIn("Drawn at 2026-09-27 10:00.", html)

    def test_a_cleared_owner_item_does_not_wait(self) -> None:
        self.assertEqual(waiting_on_you(data(tasks=[task()])), [])

    def test_a_pass_without_a_word_waits_once_it_is_published(self) -> None:
        passed = job(pass_at=now_iso(), published_at=now_iso())
        waiting = waiting_on_you(data(jobs=[passed]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("reply merge", waiting[0])
        self.assertIn("refund", waiting[0], "named in words")
        self.assertIn("j-0001", waiting[0], "the name he replies with")

    def test_a_passed_but_unpublished_change_is_not_his(self) -> None:
        # There is nothing he can do until the front door publishes it and CI runs.
        passed = job(pass_at=now_iso())
        self.assertEqual(waiting_on_you(data(jobs=[passed])), [])
        worker = " ".join(waiting_for_worker(data(jobs=[passed])))
        self.assertIn("not yours", worker)
        self.assertIn("publishes it and CI runs there", worker)

    def test_a_reviewed_job_waits_for_the_owner_s_word(self) -> None:
        reviewed = job(
            reviewer="verifier",
            review_commit="a" * 40,
            review_verdict=PASSED,
            pass_at=now_iso(),
            published_at=now_iso(),
        )
        waiting = waiting_on_you(data(jobs=[reviewed], tasks=[task(status=REPORTED)]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("reply merge", waiting[0])
        self.assertIn("verifier", waiting[0])
        self.assertIn("the front door merges it", waiting[0])
        self.assertIn("your word", waiting[0])

    def test_a_held_change_waits_with_its_age(self) -> None:
        held = job(
            reviewer="verifier",
            review_commit="a" * 40,
            review_verdict=PASSED,
            handed_over_at=now_iso(),
        )
        waiting = waiting_on_you(data(jobs=[held]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("refund", waiting[0])
        self.assertIn("reply pass, or what to change", waiting[0])
        self.assertIn("j-0001", waiting[0], "the name he replies with")
        self.assertIn("checked by verifier", waiting[0])
        self.assertIn("waiting for your walkthrough", waiting[0])
        self.assertIn("waited", waiting[0])
        self.assertNotIn("gone quiet", waiting[0], "a fresh hold is not flagged")

    def test_a_held_change_that_has_sat_is_flagged(self) -> None:
        held = job(
            reviewer="verifier",
            review_commit="a" * 40,
            review_verdict=PASSED,
            handed_over_at="2020-01-01T00:00:00Z",
        )
        waiting = waiting_on_you(data(jobs=[held]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("waiting for your walkthrough", waiting[0])
        self.assertIn("gone quiet", waiting[0])

    def test_a_held_change_that_moved_after_review_needs_a_rereview(self) -> None:
        # The reviewer checked an old commit; the branch has moved. The owner must
        # not be invited to walk the stale one.
        held = job(
            reviewer="verifier",
            review_commit="a" * 40,
            review_verdict=PASSED,
            handed_over_at=now_iso(),
        )
        waiting = waiting_on_you(data(jobs=[held], rereview={held.id: "b" * 40}))
        self.assertEqual(len(waiting), 1)
        self.assertIn("moved to", waiting[0])
        self.assertIn("the reviewer must check it again", waiting[0])
        self.assertNotIn("held for your review", waiting[0])
        self.assertIn("aaaaaaa", waiting[0], "the checked commit is named")
        self.assertIn("bbbbbbb", waiting[0], "the current tip is named")

    def test_the_jobs_table_shows_needs_rereview_when_the_tip_moved(self) -> None:
        held = job(reviewer="verifier", review_commit="a" * 40)
        html = render_board(
            data(
                jobs=[held],
                tasks=[task(status=REPORTED)],
                rereview={held.id: "b" * 40},
            )
        )
        doing = html[html.index('id="rows-doing"') : html.index('id="rows-done"')]
        self.assertIn("needs re-review", doing)

    def test_the_row_data_state_matches_the_displayed_state_for_a_rereview(self) -> None:
        # The state filter reads data-state; the pill shows the words. They must be
        # the same, or selecting "needs re-review" matches no row.
        held = job(reviewer="verifier", review_commit="a" * 40)
        html = render_board(
            data(
                jobs=[held],
                tasks=[task(status=REPORTED)],
                rereview={held.id: "b" * 40},
            )
        )
        doing = html[html.index('id="rows-doing"') : html.index('id="rows-done"')]
        row = re.search(r"<tr([^>]*)>", doing).group(1)
        self.assertIn('data-state="needs re-review"', row)
        self.assertIn(">needs re-review<", doing)

    def test_the_row_data_state_matches_the_displayed_state_for_the_equal_tip(self) -> None:
        held = job(reviewer="verifier", review_commit="a" * 40, review_verdict=PASSED)
        html = render_board(data(jobs=[held], tasks=[task(status=REPORTED)]))
        doing = html[html.index('id="rows-doing"') : html.index('id="rows-done"')]
        row = re.search(r"<tr([^>]*)>", doing).group(1)
        self.assertIn('data-state="waiting on a walkthrough"', row)
        self.assertIn(">waiting on a walkthrough<", doing)

    def test_the_row_data_state_matches_review_unconfirmed(self) -> None:
        held = job(reviewer="verifier", review_commit="a" * 40)
        html = render_board(
            data(
                jobs=[held],
                tasks=[task(status=REPORTED)],
                review_unconfirmed={held.id},
            )
        )
        doing = html[html.index('id="rows-doing"') : html.index('id="rows-done"')]
        row = re.search(r"<tr([^>]*)>", doing).group(1)
        self.assertIn('data-state="review unconfirmed"', row)
        self.assertIn(">review unconfirmed<", doing)

    def test_an_open_review_step_reads_under_review(self) -> None:
        # The owner must not be invited to walk while the reviewer is still going.
        held = job(
            reviewer="verifier",
            review_commit="a" * 40,
            review_verdict=PASSED,
            handed_over_at=now_iso(),
        )
        html = render_board(data(jobs=[held], tasks=[task()]))
        doing = html[html.index("rows-doing") : html.index("rows-done")]
        self.assertIn("under review", doing)
        self.assertNotIn("waiting on a walkthrough", doing)

    def test_a_reported_review_step_returns_the_owner_word(self) -> None:
        held = job(
            reviewer="verifier",
            review_commit="a" * 40,
            review_verdict=PASSED,
            handed_over_at=now_iso(),
        )
        html = render_board(data(jobs=[held], tasks=[task(status=REPORTED)]))
        doing = html[html.index("rows-doing") : html.index("rows-done")]
        self.assertIn("waiting on a walkthrough", doing)
        self.assertNotIn("under review", doing)

    def test_an_open_rereview_reads_under_review_not_the_merge_word(self) -> None:
        # j-0095: it showed waiting-on-your-merge-word while its re-review was open.
        passed = job(
            reviewer="verifier",
            review_commit="a" * 40,
            review_verdict=PASSED,
            pass_at=now_iso(),
            published_at=now_iso(),
        )
        html = render_board(data(jobs=[passed], tasks=[task()]))
        doing = html[html.index("rows-doing") : html.index("rows-done")]
        self.assertIn("under review", doing)
        self.assertNotIn("waiting on your merge word", doing)

    def test_a_job_the_owner_has_waved_through_does_not_wait(self) -> None:
        reviewed = job(
            reviewer="verifier",
            review_commit="a" * 40,
            review_verdict=PASSED,
            pass_at=now_iso(),
            merge_word="merge",
            merge_word_at="2026-09-29T10:00:00Z",
        )
        waiting = waiting_on_you(data(jobs=[reviewed], tasks=[task(status=REPORTED)]))
        self.assertEqual(
            waiting, [], "his word is given, so the merge is the front door's step"
        )

    def test_a_reviewed_job_with_an_open_step_does_not(self) -> None:
        reviewed = job(reviewer="verifier", review_commit="a" * 40)
        waiting = waiting_on_you(data(jobs=[reviewed], tasks=[task()]))
        self.assertEqual(waiting, [], "the step is still open, so nobody is waiting")

    def test_work_on_no_branch_is_a_front_door_warning_not_his_queue(self) -> None:
        waiting = waiting_on_you(
            data(
                tasks=[task(worktree="C:/code/myrepo/.worktrees/maker")],
                stranded={"t-0001"},
            )
        )
        self.assertEqual(waiting, [], "keeping the commit is the front door's act")
        worker = " ".join(
            waiting_for_worker(
                data(
                    tasks=[task(worktree="C:/code/myrepo/.worktrees/maker")],
                    stranded={"t-0001"},
                )
            )
        )
        self.assertIn("work at risk", worker)
        self.assertIn("on no branch", worker)
        self.assertIn("No command can keep it from here", worker)

    def test_the_keep_command_prints_the_full_sha_the_builder_resolved(self) -> None:
        # d-0174: a command printed for a person must carry the full commit. The page is
        # a pure render, so it may only print what the builder resolved; with a full sha
        # in hand it prints that and nothing shorter.
        full = "6ba4d0d" + "0" * 33
        worker = " ".join(
            waiting_for_worker(
                data(
                    tasks=[task(worktree="C:/code/myrepo/.worktrees/maker")],
                    stranded={"t-0001"},
                    full_commits={"t-0001": full},
                )
            )
        )
        self.assertIn(f"branch keep-t-0001 {full}", worker)
        self.assertNotIn("branch keep-t-0001 1a2b3c4", worker, "never the short form")

    def test_a_stranded_commit_names_the_change_it_belongs_to(self) -> None:
        worker = " ".join(
            waiting_for_worker(
                data(
                    tasks=[task(worktree="C:/code/myrepo/.worktrees/maker")],
                    jobs=[job()],
                    stranded={"t-0001"},
                )
            )
        )
        self.assertIn("the change refund", worker)
        self.assertIn("work at risk", worker)

    def test_a_quiet_agent_is_called_out(self) -> None:
        waiting = waiting_for_worker(
            data(tasks=[old_task()], agents=[agent("verifier", status="idle")])
        )
        self.assertEqual(len(waiting), 1)
        self.assertIn("no answer", waiting[0])
        self.assertIn("idle", waiting[0])

    def test_a_quiet_agent_that_is_working_does_not(self) -> None:
        waiting = waiting_for_worker(
            data(tasks=[old_task()], agents=[agent("verifier", status="working")])
        )
        self.assertEqual(waiting, [], "working is not stuck")

    def test_an_agent_that_vanished_is_called_out(self) -> None:
        waiting = waiting_for_worker(data(tasks=[old_task()], agents=[]))
        self.assertEqual(len(waiting), 1)
        self.assertIn("gone quiet", waiting[0])
        self.assertIn("not in the live agent list", waiting[0])

    def test_a_vanished_agent_is_not_blamed_when_the_list_is_unreadable(self) -> None:
        # No live read: the page cannot say "gone" or "idle". It can say the record has
        # not changed for that long, which is exactly what a dead worker needs.
        waiting = waiting_for_worker(data(tasks=[old_task()], agents=[], live_ok=False))
        self.assertEqual(len(waiting), 1)
        self.assertIn("not checked live", waiting[0])
        self.assertIn("shipped nothing to the record", waiting[0])
        self.assertNotIn("gone quiet", waiting[0])
        self.assertNotIn("is idle", waiting[0])

    def test_a_fresh_step_does_not(self) -> None:
        self.assertEqual(
            waiting_for_worker(data(tasks=[task(dispatched_at=now_iso())], agents=[agent()])),
            [],
        )

    def test_a_queued_item_is_a_to_do_card(self) -> None:
        # It no longer sits in the worker's bullet list; it is a card in To Do.
        html = render_board(data(queued=[queued()]))
        todo = html[html.index("rows-todo") : html.index("rows-doing")]
        self.assertIn("q-0001", todo)
        self.assertIn("maker", todo)
        self.assertIn("the space holds an open job", todo)

    def test_a_queued_item_does_not_wait_on_the_owner(self) -> None:
        self.assertEqual(waiting_on_you(data(queued=[queued()])), [])

    def test_a_quiet_agent_does_not_wait_on_the_owner(self) -> None:
        waiting = waiting_on_you(
            data(tasks=[old_task()], agents=[agent("verifier", status="idle")])
        )
        self.assertEqual(waiting, [], "the front door chases a quiet worker")

    def test_a_closed_job_never_waits(self) -> None:
        closed = job(status=CLOSED, reviewer="verifier", review_commit="a" * 40)
        self.assertEqual(waiting_on_you(data(jobs=[closed])), [])

    def test_the_four_sections_come_first_in_his_order(self) -> None:
        # His catch-up band first: waiting, the compact dependency line, running and
        # what landed, then the columns; everything older is behind All records.
        html = render_board(
            data(
                tasks=[task(job=None)],
                jobs=[job()],
                queued=[queued()],
                agents=[agent()],
            )
        )
        order = [
            "Waiting on you",
            "Dependency pull requests",
            "Running now",
            "What landed since you last looked",
            "Upcoming",
            "In Progress",
            "Done",
            "All records",
            "Filters",
            "Older done",
            "Full changed history",
            "Agents and spaces",
            "Answers",
        ]
        positions = [html.index(item) for item in order]
        self.assertEqual(positions, sorted(positions), "the page reads in his order")
        first_screen = html.split('<details class="history"', 1)[0]
        for old_section in (
            "Agents and spaces",
            "Answers",
            "Dropped from the queue",
            "Filters",
        ):
            self.assertNotIn(old_section, first_screen, "old records are behind the toggle")
        self.assertNotIn("By model", first_screen)
        self.assertNotIn("For the front door", first_screen)

    def test_the_changed_section_is_capped_and_says_so(self) -> None:
        # The first look at an old record can hold months of merges. The newest few are
        # what he can act on; the cut is named so it is never hidden.
        jobs = [
            job(
                f"j-{index:04d}",
                title=f"change {index}",
                merged_at=f"2026-10-0{index % 9 + 1}T10:00:00Z",
            )
            for index in range(20)
        ]
        html = render_board(data(jobs=jobs))
        section = html.split("What landed since you last looked", 1)[1].split("</section>", 1)[
            0
        ]
        self.assertIn("Showing the newest 12 of 20", section)
        self.assertEqual(section.count("<li>"), 12, "twelve lines, not twenty")
        self.assertNotIn("j-0001", section, "no job id in his section")

    def test_the_page_does_not_claim_nothing_changed_while_a_step_runs(self) -> None:
        # The reviewer's case: a step dispatched at 12:41, the owner last looked at
        # 12:40, no merge. The section counts landed work only and says so; "nothing
        # changed" would contradict the "Running now" list on the same page.
        html = render_board(
            data(
                tasks=[task(job=None, dispatched_at="2026-10-26T12:41:00")],
                generated_at="2026-10-26 18:41",
                last_looked="2026-10-26T12:40:00",
                last_change="2026-10-26 12:41",
            )
        )
        self.assertIn("Nothing has landed since you last looked at 2026-10-26 12:40.", html)
        self.assertNotIn("Nothing has changed", html)
        self.assertIn("Running now", html)
        self.assertIn("does the site need a refund policy?", html)

    def test_a_quiet_step_is_marked_when_the_roster_is_not_live(self) -> None:
        # Blocker: a dead worker read as busy. With no live read, the record's age is the
        # evidence, and the page must use it - in the section and in its wording.
        old = task(job=None, dispatched_at="2020-01-01T00:00:00Z")
        page = data(tasks=[old], live_ok=False)
        running = running_now(page)
        self.assertEqual(len(running), 1)
        self.assertIn("unknown for", running[0])
        worker = " ".join(waiting_for_worker(page))
        self.assertIn("not checked live", worker)
        self.assertIn("shipped nothing to the record", worker)
        self.assertNotIn("is idle", worker)
        html = render_board(page)
        self.assertIn("The live state of each worker was not read", html)

        # A fresh step is not marked.
        fresh = running_now(data(tasks=[task(job=None)], live_ok=False))
        self.assertNotIn("nothing recorded for", fresh[0])

    @staticmethod
    def minutes_ago(minutes: int) -> str:
        return to_iso(datetime.now(UTC) - timedelta(minutes=minutes))

    def test_a_five_minute_step_is_not_marked(self) -> None:
        page = data(tasks=[task(job=None, dispatched_at=self.minutes_ago(5))], live_ok=False)
        self.assertNotIn("nothing recorded for", running_now(page)[0])

    def test_a_forty_five_minute_step_is_not_marked(self) -> None:
        # This crew's steps run 10 to 40 minutes routinely, so 45 is still healthy.
        page = data(tasks=[task(job=None, dispatched_at=self.minutes_ago(45))], live_ok=False)
        self.assertNotIn("nothing recorded for", running_now(page)[0])

    def test_a_seventy_minute_step_is_marked_and_the_worker_line_names_it(self) -> None:
        page = data(tasks=[task(job=None, dispatched_at=self.minutes_ago(70))], live_ok=False)
        running = running_now(page)
        self.assertIn("unknown for", running[0])
        self.assertIn("1h", running[0], "the quiet time is named")
        worker = " ".join(waiting_for_worker(page))
        self.assertIn("not checked live", worker)
        self.assertIn("shipped nothing to the record for 1h", worker)

    def test_a_running_step_shows_its_cost_class(self) -> None:
        # The class is what the gate compares, so the page that says why a step waits
        # must show it instead of the old one-word "heavy".
        page = data(
            tasks=[
                task("t-0001", cost="suite", heavy=True),
                task("t-0002", cost="model"),
                task("t-0003"),
            ]
        )
        running = " ".join(running_now(page))
        self.assertIn("<span class='pill'>suite</span>", running)
        self.assertIn("<span class='pill'>model</span>", running)
        self.assertEqual(running.count("class='pill'"), 2, "an unmarked step has no pill")
        self.assertNotIn(">heavy<", running)

    def test_the_page_carries_what_the_box_has_left(self) -> None:
        page = data(
            tasks=[task(job=None, cost="suite", heavy=True)],
            capacity="box: 20.0 GiB free; a suite step would send right now.",
        )
        html = render_board(page)
        self.assertIn("box: 20.0 GiB free", html)
        self.assertIn("the pill is what the step costs the box", html.lower())

    def test_a_live_read_marks_nothing_on_age_alone(self) -> None:
        # With the roster read live, the page knows the status and must not call an
        # ordinary long step quiet: a 70-minute step with a working agent is not news.
        old = task(job=None, dispatched_at="2020-01-01T00:00:00Z")
        live = data(tasks=[old], agents=[agent("verifier", status="working")], live_ok=True)
        self.assertNotIn("nothing recorded for", running_now(live)[0])
        self.assertEqual(waiting_for_worker(live), [], "working is not stuck")

    def test_for_you_names_each_line_and_shows_the_wait(self) -> None:
        # The owner answered "board 3" after the numbers had moved, and it named a
        # different change (2026-12-10). Each line carries the change's own name now,
        # and the wait is on the line.
        page = data(
            tasks=[
                task(
                    "t-0001",
                    job=None,
                    owner_item="choose A or B",
                    owner_item_at="2026-10-26T09:00:00Z",
                    owner_detail="A costs X.",
                ),
                task(
                    "t-0002",
                    job=None,
                    open_decision="14 days or 30?",
                    created_at="2026-10-26T10:00:00Z",
                ),
            ],
            jobs=[
                job(
                    "j-0001",
                    pass_at="2026-10-26T08:00:00Z",
                    published_at="2026-10-26T09:00:00Z",
                )
            ],
        )
        lines = waiting_on_you(page)
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertTrue("reply " in line, "a way to answer it is on the line")
            self.assertIn("waited ", line)
            self.assertIn("owner-name", line, "the name he replies with is on the line")
        item = next(line for line in lines if "choose A or B" in line)
        self.assertLess(item.index("choose A or B"), item.index("waited"))

    def test_the_queue_and_the_record_view_show_the_same_count(self) -> None:
        # The Upcoming column counts queued records when there are no planned jobs.
        page = data(
            queued=[queued("q-0001"), queued("q-0002"), queued("q-0003")],
            repeated_defects=[
                Defect(
                    id="d-0001",
                    line="a step does not close when it reports",
                    first_seen="2026-10-01T09:00:00Z",
                    last_seen="2026-10-02T09:00:00Z",
                    count=2,
                    state="open",
                )
            ],
        )
        html = render_board(page)
        upcoming = html.split("<section id='upcoming'", 1)[1].split("</section>", 1)[0]
        self.assertIn("count'>3</span>", upcoming)
        for item_id in ("q-0001", "q-0002", "q-0003"):
            self.assertIn(item_id, upcoming)
        front = (
            render_history(page).split("<h2>For the front door", 1)[1].split("</section>", 1)[0]
        )
        self.assertIn(
            "d-0001", front, "the defect warning is the front door's, not a queue item"
        )

    def test_a_warning_is_not_added_to_the_queue_count(self) -> None:
        page = data(
            queued=[queued("q-0001"), queued("q-0002")],
            tasks=[old_task()],
            agents=[agent("verifier", status="idle")],
        )
        html = render_board(page)
        upcoming = html.split("<section id='upcoming'", 1)[1].split("</section>", 1)[0]
        self.assertIn("count'>2</span>", upcoming, "two queued records, two")
        front = (
            render_history(page).split("<h2>For the front door", 1)[1].split("</section>", 1)[0]
        )
        self.assertIn("no answer", front, "the quiet step is a warning, not a queue item")
        self.assertNotIn("q-0001", front, "a queued item is never a warning")

    def test_the_two_queue_views_never_disagree(self) -> None:
        for count in (0, 1, 5):
            page = data(queued=[queued(f"q-{index:04d}") for index in range(count)])
            html = render_board(page)
            upcoming = html.split("<section id='upcoming'", 1)[1].split("</section>", 1)[0]
            self.assertIn(f"count'>{count}</span>", upcoming)
            self.assertEqual(upcoming.count("data-card='queued:"), count)

    def test_the_render_is_a_smoke_not_a_benchmark(self) -> None:
        # A generous ceiling, not a measurement: the point is that a page draw stays
        # interactive now that it reads no multiplexer and no git. A real benchmark
        # would flake on a loaded box, which is exactly when the page matters.
        import time

        big = data(
            tasks=[task(f"t-{index:04d}", job=None) for index in range(400)],
            jobs=[job(f"j-{index:04d}") for index in range(40)],
        )
        started = time.perf_counter()
        render_board(big)
        self.assertLess(time.perf_counter() - started, 5.0, "the render is a draw, not a run")


class FilterTest(unittest.TestCase):
    """The declarative field list, and the controls and data both come from it."""

    def rows(self, html: str) -> list[list[str]]:
        """The field names on every filterable row, in order."""
        found = []
        for chunk in re.findall(r"<tr([^>]*)>", html):
            names = re.findall(r"data-([a-z-]+)=", chunk)
            if names:
                found.append(names)
        return found

    def test_the_filterable_field_list_matches_the_rows(self) -> None:
        # A filter may not name a field the rows do not carry, so every card on
        # the page must expose exactly the declared fields.
        names = [field.name for field in FILTERABLE_FIELDS]
        self.assertTrue(names, "the column list is the point")
        html = render_board(
            data(
                tasks=[task(job=None)],
                jobs=[job(), job(job_id="j-0002")],
            )
        )
        rows = self.rows(html)
        self.assertGreaterEqual(len(rows), 3, "a job and a job-less step both carry them")
        for row in rows:
            self.assertEqual(row, names, "a row must expose exactly the declared fields")

    def test_the_controls_are_generated_from_the_same_list(self) -> None:
        names = {field.name for field in FILTERABLE_FIELDS}
        html = render_board(data(tasks=[task()], jobs=[job()]))
        controls = set(re.findall(r"data-filter=\"([a-z-]+)\"", html))
        self.assertTrue(controls)
        self.assertEqual(controls - names, set(), "a filter names a field not in the list")
        for wanted in ("repo", "kind", "status", "waiting-on-you", "blocked", "age"):
            self.assertIn(wanted, controls, f"the {wanted} filter is missing")
        self.assertIn("data-sort", html, "the sort is there")
        for field in FILTERABLE_FIELDS:
            if field.control == "date":
                continue
            self.assertIn(
                f"<span>{field.label}</span>", html, f"the {field.name} control is not labelled"
            )

    def test_a_filter_that_matches_nothing_shows_the_empty_state(self) -> None:
        # A filter that keeps nothing must leave an empty state on the page, not an
        # error and not a half-drawn table.
        html = render_board(data(tasks=[task()], jobs=[job()]))
        empties = re.findall(r"data-empty data-for=\"([a-z-]+)\"", html)
        self.assertEqual(sorted(empties), ["rows-doing", "rows-done", "rows-todo"])
        self.assertIn("Nothing matches those filters.", html)
        self.assertIn("empty.hidden = matched !== 0", html, "the script shows the empty state")

    def test_the_owner_section_is_first_and_is_not_filtered(self) -> None:
        html = render_board(data(tasks=[task()], jobs=[job()]))
        waiting = html.index("Waiting on you")
        self.assertLess(waiting, html.index("Filters"), "what waits on him stays first")
        self.assertLess(waiting, html.index("Upcoming"))
        # No filterable row, and no empty state, sits in his section.
        section = html[waiting : html.index("Running now")]
        self.assertNotIn("data-filter", section)
        self.assertNotIn("data-empty", section)

    def test_the_filters_are_client_side_only(self) -> None:
        html = render_board(data(tasks=[task()], jobs=[job()]))
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertNotIn("<link", html)
        self.assertNotIn("fetch(", html)
        self.assertNotIn("XMLHttpRequest", html)


class KanbanTest(unittest.TestCase):
    """Upcoming, In Progress and Done, the Done 24h cut, and the filter on cards."""

    @staticmethod
    def section(html: str, ident: str) -> str:
        marker = f"<section id='{ident}'"
        start = html.index(marker)
        return html[start : html.index("</section>", start)]

    def test_the_three_columns_and_what_falls_in_each(self) -> None:
        html = render_board(
            data(
                queued=[queued("q-0001")],
                jobs=[
                    job("j-0001"),
                    job("j-0002", status=CLOSED, closed_at=now_iso()),
                    job("j-0003"),
                    job("j-0004", merged_at=now_iso()),
                ],
                tasks=[
                    task("t-0001", job=None),
                    task(
                        "t-0002",
                        job=None,
                        status=REPORTED,
                        answer="done",
                        reported_at=now_iso(),
                    ),
                    task("t-0003", job=None, status="abandoned", abandoned_at=now_iso()),
                    task("t-0004", job="j-0003", status=REPORTED, reported_at=now_iso()),
                ],
            )
        )
        upcoming = self.section(html, "upcoming")
        doing = self.section(html, "in-progress")
        done = self.section(html, "done")
        self.assertIn("q-0001", upcoming, "a queued item is Upcoming")
        self.assertIn("j-0001", upcoming, "a planned job with no steps is Upcoming")
        self.assertIn("j-0003", doing, "an open job with a step is In Progress")
        self.assertIn("t-0001", doing, "an open standalone task is In Progress")
        self.assertIn("j-0002", done, "a recently closed job is Done")
        self.assertIn("j-0004", done, "a merged job is Done even if status says open")
        self.assertIn("t-0002", done, "a recently answered task is Done")
        self.assertIn("t-0003", done, "an abandoned step is kept in Done, never hidden")

    def test_done_shows_only_the_last_24_hours_and_older_done_is_a_disclosure(self) -> None:
        recent_job = job("j-0001", status=CLOSED, closed_at=now_iso())
        old_job = job("j-0002", status=CLOSED, closed_at="2026-01-01T00:00:00Z")
        recent_task = task("t-0001", job=None, status=REPORTED, reported_at=now_iso())
        old_task = task("t-0002", job=None, status=REPORTED, reported_at="2026-01-01T00:00:00Z")
        html = render_board(data(jobs=[recent_job, old_job], tasks=[recent_task, old_task]))
        done = self.section(html, "done")
        self.assertIn("j-0001", done)
        self.assertIn("t-0001", done)
        self.assertNotIn("j-0002", done)
        self.assertNotIn("t-0002", done)
        older = self.section(html, "older")
        self.assertIn("Older done (2)", older)
        self.assertIn("rows-older-done", older)
        self.assertIn("j-0002", older)
        self.assertIn("t-0002", older)
        self.assertLess(html.index("id='done'"), html.index('id="all-records"'))

    def test_a_step_closed_on_its_report_reads_answered(self) -> None:
        # A step that reports now closes itself, so a closed status alone would
        # read "closed, no answer came" - the opposite of what happened.
        html = render_board(
            data(
                tasks=[
                    task(
                        "t-0001",
                        job=None,
                        status=CLOSED,
                        answer="the refund page is missing",
                        closed_at=now_iso(),
                    )
                ]
            )
        )
        done = self.section(html, "done")
        self.assertIn("answered", done)
        self.assertNotIn("no answer came", done)

    def test_a_job_and_its_step_are_one_card(self) -> None:
        html = render_board(data(jobs=[job("j-0001")], tasks=[task("t-0001", job="j-0001")]))
        doing = self.section(html, "in-progress")
        self.assertIn("j-0001", doing)
        self.assertEqual(doing.count("<div class='card'"), 1, "one card for the job")
        self.assertNotIn("card-task-t-0001", doing, "the step is not a second card")
        self.assertIn("data-step='t-0001'", doing, "the step is on the job timeline")

    def test_a_done_card_shows_no_reason(self) -> None:
        # A finished change waits on nothing, so its card carries no reason line.
        closed = job("j-0001", status=CLOSED, closed_at=now_iso())
        html = render_board(data(jobs=[closed], agents=[agent("maker", status="working")]))
        done = self.section(html, "done")
        self.assertNotIn("maker is working", done)
        self.assertNotIn("checking it", done)

    def test_a_failed_step_with_no_job_is_on_the_board(self) -> None:
        # A FAILED dispatch is not open, has no answer, and has no recorded finish
        # time, so it sits in Older done instead of vanishing.
        failed = task("t-0001", job=None, status=FAILED)
        html = render_board(data(tasks=[failed]))
        older = self.section(html, "older")
        self.assertIn("t-0001", older, "a failed job-less step must not disappear")
        self.assertIn(">failed<", older, "a stopped step is not called in progress")

    def test_the_done_column_names_abandoned_work(self) -> None:
        gone = task("t-0001", job=None, status="abandoned", abandoned_at=now_iso())
        html = render_board(data(tasks=[gone]))
        done = self.section(html, "done")
        self.assertIn("abandoned, no answer came", done)
        self.assertIn("1 abandoned without an answer", done)

    def test_the_labels_are_recorded_and_coloured(self) -> None:
        html = render_board(
            data(
                queued=[queued(labels=["sev:blocker", "phase:pre-launch"])],
                jobs=[job(labels=["sev:high"])],
            )
        )
        self.assertIn("sev:blocker", html)
        self.assertIn("sev-blocker", html, "the sev: family colours the pill")
        self.assertIn("phase:pre-launch", html)
        self.assertIn("phase-pre-launch", html, "the phase: family colours the pill")
        self.assertIn("sev:high", html)
        self.assertIn("sev-high", html)
        # severity and phase are filter columns too, fed by the label.
        self.assertIn('data-filter="severity"', html)
        self.assertIn('data-filter="phase"', html)
        self.assertIn('data-severity="blocker"', html)
        self.assertIn('data-phase="pre-launch"', html)

    def test_the_done_column_shows_its_recent_count_without_a_cap(self) -> None:
        closed = [job(f"j-{n:04d}", status=CLOSED, closed_at=now_iso()) for n in range(1, 4)]
        html = render_board(data(jobs=closed))
        done = self.section(html, "done")
        self.assertIn("colhead'>Done</span>", done)
        self.assertIn("count'>3</span>", done)
        self.assertNotIn("data-cap", done)
        for n in range(1, 4):
            self.assertIn(f"j-{n:04d}", done)
        self.assertIn("Older done (0)", html)

    def test_the_filter_reaches_every_card(self) -> None:
        html = render_board(data(queued=[queued()], jobs=[job()]))
        rows = [row for row in re.findall(r"<tr([^>]*)>", html) if "data-repo=" in row]
        self.assertGreaterEqual(len(rows), 2, "the queued card and the job card")
        for row in rows:
            self.assertNotIn("cap=", row)
        self.assertIn("row.hidden = !show", html)


class CardContextTest(unittest.TestCase):
    """Each card carries the brief, timeline, answers, state and its questions."""

    @staticmethod
    def card(html: str, anchor: str) -> str:
        start = html.index(f"id='{anchor}'")
        return html[start : html.index("</td>", start)]

    def test_job_card_carries_brief_timeline_answers_state_and_questions(self) -> None:
        j1 = job(
            "j-0001",
            title="the refund change",
            effect="a customer sees the refund window",
            pr="118",
        )
        j2 = job("j-0002", title="the other change")
        tasks = [
            task(
                "t-0001",
                job="j-0001",
                shape="scout",
                agent="verifier",
                question="read the terms",
                brief="scout: read the terms page",
                status=REPORTED,
                answer="terms need 14 days",
                dispatched_at="2026-09-27T09:00:00Z",
                reported_at="2026-09-27T10:00:00Z",
            ),
            task(
                "t-0002",
                job="j-0001",
                shape="ship",
                agent="maker",
                question="add the refund page",
                brief="ship: add the page",
                status=REPORTED,
                answer="the page is live",
                dispatched_at="2026-09-27T10:30:00Z",
                reported_at="2026-09-27T11:00:00Z",
                branch="task/refund",
                commit="abc1234",
            ),
            task(
                "t-0003",
                job="j-0001",
                shape="ship",
                agent="maker",
                question="refund window?",
                brief="ship: choose the window",
                status=REPORTED,
                answer="the report says X",
                reported_at="2026-09-27T11:30:00Z",
                owner_item="14 days or 30?",
                owner_item_at="2026-09-27T12:00:00Z",
                owner_detail="A costs X.",
            ),
            task(
                "t-0009",
                job="j-0002",
                question="other work",
                brief="ship: other",
                shape="ship",
                status=REPORTED,
                reported_at="2026-09-27T11:00:00Z",
            ),
        ]
        html = render_board(
            data(
                jobs=[j1, j2],
                tasks=tasks,
                pr_urls={"j-0001": "https://github.com/o/r/pull/118"},
            )
        )
        card = self.card(html, "card-job-j-0001")
        other = self.card(html, "card-job-j-0002")
        self.assertIn("PR 118", card, "the change's one number is the PR when recorded")
        self.assertIn("https://github.com/o/r/pull/118", card, "PR link when URL available")
        self.assertIn("the refund change", card)
        self.assertIn("a customer sees the refund window", card)
        self.assertIn("in progress", card)
        self.assertIn("scout: read the terms page", card, "the brief is on the card")
        self.assertIn("Research answer", card)
        self.assertIn("terms need 14 days", card)
        self.assertIn("Worker result", card)
        self.assertIn("the page is live", card)
        self.assertIn("abc1234", card)
        self.assertIn("14 days or 30?", card)
        self.assertIn("reply with your answer", card)
        self.assertIn("A costs X.", card)
        self.assertIn("task t-0003", card)
        self.assertIn("task/refund", card)
        self.assertIn("the report says X", card)
        self.assertIn("since 2026-09-27", card)
        self.assertNotIn("14 days or 30?", other, "a question stays on its own card")
        self.assertNotIn("terms need 14 days", other)
        self.assertNotIn("PR 118", other)

    def test_latest_research_answer_is_shown_first(self) -> None:
        j = job("j-0001")
        tasks = [
            task(
                "t-0001",
                job="j-0001",
                shape="scout",
                answer="older research answer",
                dispatched_at="2026-09-27T09:00:00Z",
                reported_at="2026-09-27T10:00:00Z",
                status=REPORTED,
            ),
            task(
                "t-0002",
                job="j-0001",
                shape="scout",
                answer="newer research answer",
                dispatched_at="2026-09-27T11:00:00Z",
                reported_at="2026-09-27T12:00:00Z",
                status=REPORTED,
            ),
        ]
        card = self.card(render_board(data(jobs=[j], tasks=tasks)), "card-job-j-0001")
        self.assertLess(
            card.index("newer research answer"),
            card.index("older research answer"),
            "the latest answer is shown first",
        )
        self.assertEqual(card.count("Research answer"), 2, "each scout answer stays a step")

    def test_an_answered_decision_stays_on_the_card_with_its_answer(self) -> None:
        j = job("j-0001")
        answered = task(
            "t-0001",
            job="j-0001",
            open_decision="14 days or 30?",
            decision_answer="14 days",
            decision_answered_at="2026-09-27T12:00:00Z",
            created_at="2026-09-27T09:00:00Z",
        )
        html = render_board(data(jobs=[j], tasks=[answered]))
        card = self.card(html, "card-job-j-0001")
        self.assertIn("14 days or 30?", card)
        self.assertIn("Answer: 14 days", card)
        self.assertIn("answered", card)
        self.assertEqual(waiting_on_you(data(jobs=[j], tasks=[answered])), [])

    def test_queued_card_carries_why_and_brief(self) -> None:
        q = queued(
            "q-0001", question="add the refund page", brief="ship: add the page", why="busy"
        )
        card = self.card(render_board(data(queued=[q])), "card-queued-q-0001")
        self.assertIn("add the refund page", card)
        self.assertIn("ship: add the page", card)
        self.assertIn("why: busy", card)
        self.assertIn("agent maker", card)


class CatchupBandTest(unittest.TestCase):
    """The catch-up band is first and its numbers agree with owner and catch-up."""

    @staticmethod
    def section(html: str, ident: str) -> str:
        marker = f"<section id='{ident}'"
        start = html.index(marker)
        return html[start : html.index("</section>", start)]

    def test_catchup_band_order_and_counts_agree(self) -> None:
        waiting_task = task(
            "t-0001",
            job=None,
            open_decision="14 days or 30?",
            created_at="2026-09-27T08:00:00Z",
            dispatched_at="2026-09-27T08:00:00Z",
        )
        open_task = task(
            "t-0002",
            job=None,
            question="run the suite",
            dispatched_at="2026-09-27T09:10:00Z",
        )
        merged_recent = job(
            "j-0001",
            title="new refund",
            effect="a customer sees 14 days",
            status=CLOSED,
            merged_at="2026-09-27T10:00:00Z",
            closed_at="2026-09-27T10:00:00Z",
        )
        merged_old = job(
            "j-0002",
            title="old change",
            effect="older change",
            status=CLOSED,
            merged_at="2026-09-27T07:00:00Z",
            closed_at="2026-09-27T07:00:00Z",
        )
        report = DependencyReport(
            pull_requests=(
                PullRequest(
                    repo="myrepo",
                    number=12,
                    title="bump the parser",
                    failing_check="test",
                    red_since="2026-09-27T08:00:00Z",
                ),
            )
        )
        page = data(
            tasks=[waiting_task, open_task],
            jobs=[merged_recent, merged_old],
            dependency_prs=report,
            last_looked="2026-09-27T09:00:00Z",
        )
        html = render_board(page)
        order = [
            "Waiting on you",
            "Dependency pull requests",
            "Running now",
            "What landed since you last looked",
            "Upcoming",
            "In Progress",
            "Done",
            "All records",
        ]
        positions = [html.index(item) for item in order]
        self.assertEqual(positions, sorted(positions), "catch-up band is first")

        needs = self.section(html, "needs")
        self.assertIn(f"count'>{len(waiting_on_you(page))}</span>", needs)
        self.assertIn("count'>1</span>", needs)
        running = self.section(html, "running")
        self.assertIn(f"count'>{len(open_tasks(page.tasks))}</span>", running)
        landed_since = [
            item
            for item in catchup_mod.landed(page.jobs)
            if item.at >= (page.last_looked or "")
        ]
        self.assertEqual(len(landed_since), 1)
        changed = self.section(html, "changed")
        self.assertIn("count'>1</span>", changed)
        self.assertIn("a customer sees 14 days", changed)
        self.assertNotIn("older change", changed)
        dependencies = self.section(html, "dependencies")
        self.assertIn("PR #12", dependencies)
        self.assertIn("bump the parser", dependencies)
        self.assertIn("test", dependencies, "the red check is on the compact line")


class ModelRollupTest(unittest.TestCase):
    """Per model: changes passed first time, and changes the verifier sent back."""

    def test_two_models_are_counted_correctly(self) -> None:
        # Two writers under different models. One of them had the change sent back,
        # which the record shows as the verifier running the review twice.
        passed = job(
            "j-0001", agent="maker", reviewer="verifier", pass_at="2026-09-27T10:00:00Z"
        )
        sent_back = job(
            "j-0002",
            agent="maker2",
            reviewer="verifier",
            pass_at="2026-09-27T11:00:00Z",
        )
        steps = [
            task(
                "t-0001",
                agent="maker",
                job="j-0001",
                model="big-model",
                status=REPORTED,
                reported_at="2026-09-27T10:00:00Z",
            ),
            task("t-0002", agent="verifier", job="j-0001", status=REPORTED),
            task(
                "t-0003",
                agent="maker2",
                job="j-0002",
                model="free-model",
                status=REPORTED,
                reported_at="2026-09-27T11:00:00Z",
            ),
            task("t-0004", agent="verifier", job="j-0002", status=REPORTED),
            # The same verifier, a second review on the same change: it went back.
            task("t-0005", agent="verifier", job="j-0002", status=REPORTED),
        ]
        rollup = model_rollup(data(tasks=steps, jobs=[passed, sent_back]))
        self.assertEqual(
            rollup,
            [("big-model", 1, 0), ("free-model", 0, 1)],
            "each model is counted in the column that happened to it",
        )

    def test_a_change_still_waiting_is_in_neither_column(self) -> None:
        waiting = job("j-0001", agent="maker", reviewer="verifier")
        steps = [
            task("t-0001", agent="maker", job="j-0001", model="big-model", status=REPORTED),
            task("t-0002", agent="verifier", job="j-0001", status=REPORTED),
        ]
        self.assertEqual(model_rollup(data(tasks=steps, jobs=[waiting])), [])

    def test_a_change_with_no_recorded_model_is_named_as_such(self) -> None:
        # Measurement, not invention: an unreadable model says so rather than
        # guessing one.
        merged = job("j-0001", agent="maker", pass_at="2026-09-27T10:00:00Z")
        steps = [task("t-0001", agent="maker", job="j-0001", status=REPORTED)]
        self.assertEqual(
            model_rollup(data(tasks=steps, jobs=[merged])),
            [("not recorded", 1, 0)],
        )

    def test_the_board_shows_the_rollup_and_the_model_on_an_answer(self) -> None:
        merged = job("j-0001", agent="maker", pass_at="2026-09-27T10:00:00Z")
        steps = [
            task(
                "t-0001",
                agent="maker",
                job="j-0001",
                model="free-model",
                status=REPORTED,
                answer="the change is ready",
                reported_at="2026-09-27T10:00:00Z",
            )
        ]
        page = data(tasks=steps, jobs=[merged])
        html = render_board(page)
        self.assertIn("free-model", html, "the answer records its model")
        history = render_history(page)
        self.assertIn("By model", history)
        self.assertIn("passed first time", history)
        self.assertIn("nothing here gates anything", history, "the figure is not a gate")


class PlainNameTest(unittest.TestCase):
    """Work named in the owner's words, so he needs no handle to follow it."""

    def test_a_closed_job_does_not_read_in_progress(self) -> None:
        # The blocker: the derived state ignored status and closed_at, so a change
        # that had stopped read "in progress" on the board and in `job list --all`.
        closed = job(
            status=CLOSED,
            closed_at="2026-09-27T10:00:00Z",
            released_at="2026-09-27T10:00:00Z",
        )
        self.assertEqual(closed.state_in_words, "closed")
        self.assertNotEqual(closed.state_in_words, "in progress")
        # It does not hide either: the words are what the owner reads for history.
        html = render_board(data(jobs=[closed]))
        self.assertIn(">closed<", html.replace("'", '"'))
        self.assertIn(str(closed.id), html)

    def test_a_merged_job_still_reads_merged_not_closed(self) -> None:
        # Merging closes the job too, so "merged" must win over "closed".
        done = job(
            status=CLOSED,
            pass_at="2026-09-27T09:00:00Z",
            published_at="2026-09-27T09:30:00Z",
            merged_at="2026-09-27T10:00:00Z",
            closed_at="2026-09-27T10:00:00Z",
        )
        self.assertEqual(done.state_in_words, "merged")

    def test_every_state_a_row_can_carry_is_a_declared_choice(self) -> None:
        # A value a row produces that the control cannot name is a filter that
        # silently matches nothing. The declared list must cover all of them.
        declared = set(next(f for f in FILTERABLE_FIELDS if f.name == "state").values)
        produced = set()
        for one in (
            job(),
            job(status=CLOSED, closed_at="2026-09-27T10:00:00Z"),
            job(pass_at="2026-09-27T09:00:00Z"),
            job(reviewer="verifier", review_commit="a" * 40),
            job(pass_at="2026-09-27T09:00:00Z", published_at="2026-09-27T09:05:00:00Z"),
            job(merged_at="2026-09-27T10:00:00Z"),
        ):
            produced.add(one.state_in_words)
        produced.add(
            job(
                reviewer="verifier", review_commit="a" * 40, review_verdict=PASSED
            ).state_in_words_at("b" * 40)
        )
        produced.add(
            job(reviewer="verifier", review_commit="a" * 40).state_in_words_at(
                None, unreadable=True
            )
        )
        for step in (
            task(),
            task(task_id="t-0002", status=REPORTED),
            task(task_id="t-0003", status="abandoned"),
            task(task_id="t-0004", status="closed"),
            task(task_id="t-0005", status=FAILED),
        ):
            produced.add(_task_fields(step)["state"])
        self.assertEqual(
            produced - declared,
            set(),
            "a row can carry a state the control cannot name",
        )

    def test_the_card_still_filters_on_status(self) -> None:
        # The card face carries the words; the raw status is still on the row, so
        # the status filter still works.
        html = render_board(data(jobs=[job()]))
        todo = html[html.index('id="rows-todo"') : html.index('id="rows-doing"')]
        row = re.search(r"<tr([^>]*)>", todo).group(1)
        self.assertIn('data-status="open"', row)
        self.assertIn('data-filter="status"', html)

    def test_state_in_words_is_derived_correctly(self) -> None:
        # Derived from the pass and merge word he actually gave, never stored.
        self.assertEqual(job().state_in_words, "in progress")
        self.assertEqual(
            job(
                reviewer="verifier", review_commit="a" * 40, review_verdict=PASSED
            ).state_in_words,
            "waiting on a walkthrough",
        )
        self.assertEqual(
            job(
                reviewer="verifier",
                review_commit="a" * 40,
                review_verdict=CHANGES_REQUESTED,
            ).state_in_words,
            "changes requested",
        )
        self.assertEqual(
            job(reviewer="verifier", review_commit="a" * 40).state_in_words,
            "review verdict not recorded",
        )
        self.assertEqual(job(pass_at="2026-09-27T10:00:00Z").state_in_words, "passed")
        self.assertEqual(
            job(
                pass_at="2026-09-27T10:00:00Z", published_at="2026-09-27T10:05:00Z"
            ).state_in_words,
            "waiting on your merge word",
        )
        self.assertEqual(
            job(
                pass_at="2026-09-27T10:00:00Z",
                published_at="2026-09-27T10:05:00Z",
                merged_at="2026-09-27T10:30:00Z",
            ).state_in_words,
            "merged",
        )

    def test_a_job_with_no_title_falls_back_to_readable_words(self) -> None:
        # Never a bare id: the label is already words, and the effect falls back
        # to the branch rather than nothing.
        plain = job()
        self.assertEqual(plain.name_in_words, plain.label)
        self.assertNotEqual(plain.name_in_words, plain.id)
        self.assertEqual(plain.effect_in_words, plain.branch)

    def test_a_title_and_effect_are_used_when_given(self) -> None:
        named = job(title="the page-context fix", effect="a second page opens in context")
        self.assertEqual(named.name_in_words, "the page-context fix")
        self.assertEqual(named.effect_in_words, "a second page opens in context")

    def test_the_board_shows_the_title_before_the_identifier(self) -> None:
        named = job(
            title="the page-context fix",
            effect="a second page opens in context",
            pass_at="2026-09-27T10:00:00Z",
        )
        html = render_board(data(jobs=[named]))
        self.assertIn("the page-context fix", html)
        self.assertIn("a second page opens in context", html)
        self.assertIn("passed", html)
        # The title opens the card; the id follows on the identification line.
        todo = html[html.index("rows-todo") : html.index("rows-doing")]
        self.assertLess(
            todo.index("the page-context fix"),
            todo.index(named.id),
            "the title comes before the id",
        )

    def test_the_title_is_a_declared_filter_column(self) -> None:
        # q-0142's field list, reused: title and state are declared once, and
        # both the controls and the row data come from it.
        names = [field.name for field in FILTERABLE_FIELDS]
        self.assertIn("title", names)
        self.assertIn("state", names)
        named = job(title="the busy-board fix")
        html = render_board(data(jobs=[named]))
        todo = html[html.index('id="rows-todo"') : html.index('id="rows-doing"')]
        row = re.search(r"<tr([^>]*)>", todo).group(1)
        self.assertIn('data-title="the busy-board fix"', row)
        self.assertIn('data-state="in progress"', row)
        for name in ("title", "state"):
            self.assertIn(f'data-filter="{name}"', html, f"the {name} control is missing")


class SafetyTest(unittest.TestCase):
    def test_agent_text_is_escaped(self) -> None:
        nasty = task(
            question="<script>alert('x')</script>",
            answer="<img src=x onerror=alert(1)>",
            open_decision="</li><li>injected",
        )
        html = render_board(data(tasks=[nasty], agents=[agent()]))
        # The page carries one script, its own filter loop. Nothing an agent wrote
        # may become a tag.
        self.assertEqual(html.count("<script>"), 1, "only the page's own filter script")
        self.assertNotIn("<script>alert", html)
        self.assertNotIn("<img", html)
        self.assertNotIn("<li>injected", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("&lt;img", html)

    def test_a_long_answer_is_expandable_not_lost(self) -> None:
        answer = "y" * 500
        html = render_board(data(tasks=[task(status=REPORTED, answer=answer)]))
        # The preview stays short, but the whole answer is on the page, behind a click.
        self.assertIn("...", html)
        self.assertIn("<details", html)
        self.assertIn(answer, html)

    def test_a_long_queued_reason_is_expandable_not_lost(self) -> None:
        why = "w" * 400
        html = render_board(data(queued=[queued(why=why)]))
        self.assertIn("<details", html)
        self.assertIn(why, html)

    def test_a_missing_agent_list_is_stated_not_hidden(self) -> None:
        html = render_board(
            data(
                live_ok=False,
                note="The agent list could not be read (boom), so this page shows state only.",
            )
        )
        self.assertIn("could not be read", html)
        self.assertIn("state only", html)

    def test_the_state_path_and_time_are_on_the_page(self) -> None:
        html = render_board(data(state_path="C:/somewhere/state.json"))
        self.assertIn("C:/somewhere/state.json", html)
        self.assertIn("2026-09-27 10:00", html)


class HelpersTest(unittest.TestCase):
    def test_open_tasks_only(self) -> None:
        tasks = [task("t-0001"), task("t-0002", status=REPORTED, answer="done")]
        self.assertEqual([t.id for t in open_tasks(tasks)], ["t-0001"])

    def test_recent_answers_are_newest_first(self) -> None:
        tasks = [
            task("t-0001", status=REPORTED, answer="first"),
            task("t-0002", status=REPORTED, answer="second"),
        ]
        self.assertEqual([t.id for t in recent_answers(tasks)], ["t-0002", "t-0001"])

    def test_a_space_says_what_it_holds(self) -> None:
        self.assertEqual(agent(branch=None, detached=True).place_label, "free, on 1a2b3c4")
        self.assertEqual(agent(main_checkout=True).place_label, "the main checkout")
        self.assertEqual(
            agent(branch="task/refund", commit="abc1234").place_label,
            "task/refund @ abc1234",
        )

    def test_write_board_creates_the_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "deep" / "board.html"
            written = write_board(data(), target)
            self.assertTrue(written.is_file())
            self.assertIn("clowder board", written.read_text(encoding="utf-8"))


class Stage0Test(unittest.TestCase):
    """Presentation caps and honest as-of stamps: the Stage 0 slim board."""

    def test_asof_strip_names_each_source_and_says_not_checked(self) -> None:
        html = render_board(
            data(
                generated_at="2026-12-24 14:40",
                drawn_at="2026-12-24T14:40:00Z",
                last_change_at="2026-12-24T14:39:00Z",
            )
        )
        strip = html.split("<ul class='asof' id='asof'>", 1)[1].split("</ul>", 1)[0]
        self.assertIn("record changed <b>", strip)
        self.assertIn("page drawn <b>", strip)
        self.assertIn("live roster <span class='missing'>not checked</span>", strip)
        self.assertIn("GitHub <span class='missing'>not checked</span>", strip)
        read = render_board(
            data(
                drawn_at="2026-12-24T14:40:00Z",
                last_change_at="2026-12-24T14:39:00Z",
                roster_read_at="2026-12-24T14:40:00Z",
                github_read_at="2026-12-24T14:35:00Z",
            )
        )
        read_strip = read.split("<ul class='asof' id='asof'>", 1)[1].split("</ul>", 1)[0]
        self.assertIn("live roster <b>", read_strip)
        self.assertIn("GitHub <b>", read_strip)
        self.assertNotIn(
            "as current as the record",
            FILTER_SCRIPT,
            "the stale warning may not claim the whole page is current",
        )
        self.assertIn("No state record has changed in", FILTER_SCRIPT)

    def test_zero_dependency_report_is_a_status_line_not_a_section(self) -> None:
        report = DependencyReport()
        html = render_board(data(dependency_prs=report, github_read_at="2026-12-24T14:35:00Z"))
        self.assertNotIn("<section id='dependencies'", html)
        self.assertIn("id='dependency-line'", html)
        self.assertIn("Dependency pull requests: none open.", html)
        self.assertIn("GitHub read 2026-12-24 14:35.", html)

    def test_upcoming_folds_to_the_oldest_three(self) -> None:
        items = [
            queued(f"q-{n:04d}", created_at=f"2026-12-0{n}T09:00:00Z") for n in range(1, 6)
        ]
        html = render_board(data(queued=items))
        upcoming = html.split("<section id='upcoming'", 1)[1].split("</section>", 1)[0]
        self.assertIn("5 queued; oldest waited", upcoming)
        self.assertIn("The oldest 3 are shown.", upcoming)
        face = upcoming.split('id="rows-todo"', 1)[1].split("</tbody>", 1)[0]
        self.assertEqual(face.count("data-card='queued:"), UPCOMING_FACE)
        self.assertIn("q-0001", face)
        self.assertNotIn("q-0005", face)
        self.assertIn("data-detail-key='upcoming:rest'", upcoming)
        rest = upcoming.split('id="rows-todo-rest"', 1)[1].split("</tbody>", 1)[0]
        self.assertEqual(rest.count("data-card='queued:"), 2)
        for n in range(1, 6):
            self.assertIn(f"q-{n:04d}", upcoming)

    def test_done_24h_is_compact_rows_and_older_done_is_capped(self) -> None:
        recent = job("j-0001", status=CLOSED, closed_at=now_iso())
        old = [
            job(f"j-{n:04d}", status=CLOSED, closed_at="2026-01-01T00:00:00Z")
            for n in range(1, OLDER_DONE_CAP + 6)
        ]
        page = data(jobs=[recent, *old])
        html = render_board(page)
        done = html.split("<section id='done'", 1)[1].split("</section>", 1)[0]
        self.assertIn("done-row", done)
        self.assertNotIn("<div class='card'", done, "a finished change is a compact row")
        older = html.split("<section id='older'", 1)[1].split("</section>", 1)[0]
        older_table = older.split('id="rows-older-done"', 1)[1].split("</tbody>", 1)[0]
        self.assertEqual(older_table.count("done-row"), OLDER_DONE_CAP)
        self.assertIn(f"Showing the newest {OLDER_DONE_CAP} of {len(old)}.", older)
        history = render_history(page)
        history_table = history.split('id="rows-history-done"', 1)[1].split("</tbody>", 1)[0]
        self.assertEqual(history_table.count("done-row"), len(old))

    def test_card_face_has_title_state_one_line_and_age_detail_behind_click(self) -> None:
        open_job = job(
            "j-0001",
            title="the refund change",
            effect="a customer sees the refund window",
            created_at="2026-09-27T09:00:00Z",
        )
        html = render_board(
            data(jobs=[open_job], tasks=[task("t-0001", job="j-0001", brief="the whole brief")])
        )
        card = html.split("id='card-job-j-0001'", 1)[1].split("</td>", 1)[0]
        face = card.split("card-detail", 1)[0]
        self.assertIn("card-title'>the refund change", face)
        self.assertIn("pill state'>", face)
        self.assertIn("a customer sees the refund window", face)
        self.assertIn("class='age'", face)
        self.assertNotIn("the whole brief", face, "detail is not on the face")
        self.assertIn("card-detail", card)
        self.assertIn("data-detail-key='job:j-0001:detail'", card)
        self.assertIn("the whole brief", card, "nothing is dropped")

    def test_write_board_also_writes_the_history_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "board.html"
            write_board(data(dropped=[dropped()]), target)
            history = target.with_name(HISTORY_NAME)
            self.assertTrue(history.is_file())
            text = history.read_text(encoding="utf-8")
            self.assertIn("Dropped from the queue", text)
            self.assertIn("q-0009", text)


class Stage1DecisionBandTest(unittest.TestCase):
    """Decisions are first-class rows in the owner's waiting band."""

    def test_a_decision_row_carries_reply_word_age_and_detail(self) -> None:
        decision = Decision(
            id="dec-0001",
            question="14 days or 30?",
            options=[
                {"label": "A", "effect": "14 days, costs less"},
                {"label": "B", "effect": "30 days, costs more"},
            ],
            recommendation="A",
            source="report t-0100",
            created_at="2026-09-27T09:00:00Z",
        )
        html = render_board(data(decisions=[decision]))
        section = html.split("<section id='needs'", 1)[1].split("</section>", 1)[0]
        self.assertIn("14 days or 30?", section)
        self.assertIn("reply with your answer", section)
        self.assertIn("waited ", section)
        self.assertIn('data-owner-row="decision:dec-0001"', section)
        self.assertIn("- A: 14 days, costs less", section)
        self.assertIn("- B: 30 days, costs more", section)
        self.assertIn("Recommendation: A", section)
        self.assertIn("Source: report t-0100", section)

    def test_decisions_are_newest_first_in_the_band(self) -> None:
        old = Decision(
            id="dec-0001",
            question="older question?",
            options=[{"label": "A", "effect": "x"}, {"label": "B", "effect": "y"}],
            created_at="2026-09-27T08:00:00Z",
        )
        new = Decision(
            id="dec-0002",
            question="newer question?",
            options=[{"label": "C", "effect": "z"}, {"label": "D", "effect": "w"}],
            created_at="2026-09-27T10:00:00Z",
        )
        html = render_board(data(decisions=[old, new]))
        section = html.split("<section id='needs'", 1)[1].split("</section>", 1)[0]
        self.assertLess(section.index("newer question?"), section.index("older question?"))

    def test_an_answered_decision_leaves_the_band(self) -> None:
        answered = Decision(
            id="dec-0001",
            question="14 days or 30?",
            options=[{"label": "A", "effect": "x"}, {"label": "B", "effect": "y"}],
            status="answered",
            answer="14 days",
            answered_at="2026-09-27T10:00:00Z",
        )
        html = render_board(data(decisions=[answered]))
        section = html.split("<section id='needs'", 1)[1].split("</section>", 1)[0]
        self.assertNotIn("14 days or 30?", section)
        self.assertIn("Nothing is recorded as waiting on you.", section)

    def test_a_chat_only_question_is_not_shown(self) -> None:
        html = render_board(data())
        section = html.split("<section id='needs'", 1)[1].split("</section>", 1)[0]
        self.assertIn("Nothing is recorded as waiting on you.", section)
        self.assertIn(
            "a report the front door holds in its words will not appear here", section
        )


if __name__ == "__main__":
    unittest.main()
