"""Dependency pull requests: the GitHub reader and the board/inbox wording."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from clowder import cli, dependencies
from clowder.board import BoardData, dependency_pull_requests, render_board
from clowder.dependencies import DependencyReport, PullRequest
from clowder.state import StateStore, Task
from tests.support import clean_env, write_config


def _iso(days_ago: float) -> str:
    moment = datetime.now(UTC) - timedelta(days=days_ago)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def pr(number: int = 273, **overrides: object) -> PullRequest:
    base: dict[str, object] = {
        "repo": "AI-Playwright-Test-Generator",
        "number": number,
        "title": "Bump playwright from 1.65.1 to 1.66.0",
        "created_at": _iso(14),
        "failing_check": "Licence Record Freshness",
        "red_since": _iso(14),
    }
    base.update(overrides)
    return PullRequest(**base)  # type: ignore[arg-type]


@dataclass
class _Completed:
    returncode: int = 0
    stdout: str = "[]"
    stderr: str = ""


def _gh_item(
    number: int = 273,
    *,
    login: str = "app/dependabot",
    branch: str = "dependabot/uv/python-minor-patch",
    created: str | None = None,
    state: str = "OPEN",
    checks: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "number": number,
        "title": f"Bump package {number}",
        "url": f"https://github.com/o/r/pull/{number}",
        "author": {"login": login},
        "headRefName": branch,
        "createdAt": created or _iso(10),
        "state": state,
        "statusCheckRollup": checks
        if checks is not None
        else [
            {
                "name": "Licence Record Freshness",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "startedAt": _iso(10),
            }
        ],
    }


class ReaderTest(unittest.TestCase):
    def test_only_open_dependabot_pull_requests_are_kept(self) -> None:
        payload = [
            _gh_item(10),
            _gh_item(11, login="human-dev", branch="task/mine"),
            _gh_item(12, state="MERGED"),
            _gh_item(13, login="dependabot[bot]"),
        ]
        found = dependencies.parse_gh_list(json.dumps(payload), "myrepo")
        self.assertEqual([item.number for item in found], [10, 13])

    def test_failing_check_is_named_with_when_it_turned_red(self) -> None:
        item = _gh_item(
            7,
            checks=[
                {
                    "name": "Lint",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "completedAt": _iso(1),
                },
                {
                    "name": "Licence Record Freshness",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "startedAt": _iso(3),
                    "completedAt": _iso(3),
                },
            ],
        )
        found = dependencies.parse_gh_list(json.dumps([item]), "myrepo")
        self.assertEqual(found[0].failing_check, "Licence Record Freshness")
        self.assertTrue(found[0].is_red)
        # Red age is measured from the failing check, not the PR's creation.
        self.assertEqual(found[0].red_age(), "3d")

    def test_a_green_dependabot_pr_is_listed_with_no_failing_check(self) -> None:
        item = _gh_item(
            8,
            checks=[{"name": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        )
        found = dependencies.parse_gh_list(json.dumps([item]), "myrepo")
        self.assertEqual(len(found), 1)
        self.assertIsNone(found[0].failing_check)
        self.assertIn("no check is failing", found[0].line())

    def test_oldest_pull_request_comes_first(self) -> None:
        older = _gh_item(20, created=_iso(28))
        newer = _gh_item(21, created=_iso(2))
        calls: list[Path] = []

        def runner(argv: list[str], cwd: Path, timeout_s: float) -> _Completed:
            calls.append(cwd)
            return _Completed(stdout=json.dumps([newer, older]))

        with tempfile.TemporaryDirectory() as tmp:
            report = dependencies.read_open({"myrepo": tmp}, runner=runner)
        self.assertEqual([item.number for item in report.pull_requests], [20, 21])
        self.assertEqual(len(calls), 1, "one gh read per repo")

    def test_one_gh_read_covers_every_served_repo(self) -> None:
        calls: list[tuple[list[str], Path]] = []

        def runner(argv: list[str], cwd: Path, timeout_s: float) -> _Completed:
            calls.append((argv, cwd))
            return _Completed(stdout=json.dumps([_gh_item(40 + len(calls), created=_iso(5))]))

        with tempfile.TemporaryDirectory() as tmp:
            one = Path(tmp) / "one"
            two = Path(tmp) / "two"
            one.mkdir()
            two.mkdir()
            report = dependencies.read_open({"one": one, "two": two}, runner=runner)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(report.pull_requests), 2)
        self.assertEqual({item.repo for item in report.pull_requests}, {"one", "two"})
        self.assertEqual(calls[0][0][0:3], ["gh", "pr", "list"])
        self.assertIn("statusCheckRollup", " ".join(calls[0][0]))

    def test_missing_gh_is_one_sentence_not_an_error(self) -> None:
        def runner(argv: list[str], cwd: Path, timeout_s: float) -> _Completed:
            raise FileNotFoundError("gh")

        report = dependencies.read_open({"myrepo": "."}, runner=runner)
        self.assertFalse(report.available)
        assert report.error is not None
        self.assertTrue(report.error.startswith("Could not read GitHub pull requests:"))
        self.assertIn("gh is not installed", report.error)
        self.assertEqual(report.error.count("."), 1)

    def test_unauthenticated_gh_says_so_in_one_sentence(self) -> None:
        def runner(argv: list[str], cwd: Path, timeout_s: float) -> _Completed:
            return _Completed(
                returncode=1,
                stderr="To get started with GitHub CLI, please run: gh auth login",
            )

        report = dependencies.read_open({"myrepo": "."}, runner=runner)
        assert report.error is not None
        self.assertIn("not signed in", report.error)
        self.assertEqual(report.error.count("."), 1)

    def test_network_failure_says_so_in_one_sentence(self) -> None:
        def runner(argv: list[str], cwd: Path, timeout_s: float) -> _Completed:
            return _Completed(returncode=1, stderr="dial tcp: no such host")

        report = dependencies.read_open({"myrepo": "."}, runner=runner)
        assert report.error is not None
        self.assertIn("could not reach GitHub", report.error)
        self.assertEqual(report.error.count("."), 1)

    def test_timeout_and_bad_json_do_not_raise(self) -> None:
        def slow(argv: list[str], cwd: Path, timeout_s: float) -> _Completed:
            raise subprocess.TimeoutExpired(argv, timeout_s)

        report = dependencies.read_open({"myrepo": "."}, runner=slow, timeout_s=2)
        assert report.error is not None
        self.assertIn("did not answer in 2s", report.error)

        def garbage(argv: list[str], cwd: Path, timeout_s: float) -> _Completed:
            return _Completed(stdout="not json")

        report = dependencies.read_open({"myrepo": "."}, runner=garbage)
        assert report.error is not None
        self.assertIn("unreadable answer", report.error)

    def test_one_unreadable_repo_still_shows_the_others(self) -> None:
        def runner(argv: list[str], cwd: Path, timeout_s: float) -> _Completed:
            if cwd.name == "bad":
                return _Completed(returncode=1, stderr="HTTP 401: Bad credentials")
            return _Completed(stdout=json.dumps([_gh_item(50)]))

        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good"
            bad = Path(tmp) / "bad"
            good.mkdir()
            bad.mkdir()
            report = dependencies.read_open({"good": good, "bad": bad}, runner=runner)
        self.assertTrue(report.available)
        self.assertEqual(report.count, 1)
        assert report.note is not None
        self.assertIn("bad", report.note)
        self.assertEqual(report.note.count("."), 1)

    def test_partial_failure_is_kept_when_readable_repos_have_zero_prs(self) -> None:
        def runner(argv: list[str], cwd: Path, timeout_s: float) -> _Completed:
            if cwd.name == "bad":
                return _Completed(returncode=1, stderr="HTTP 401: Bad credentials")
            return _Completed(stdout="[]")

        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good"
            bad = Path(tmp) / "bad"
            good.mkdir()
            bad.mkdir()
            report = dependencies.read_open({"good": good, "bad": bad}, runner=runner)
        self.assertTrue(report.available)
        self.assertEqual(report.count, 0)
        assert report.note is not None
        self.assertIn("bad", report.note)
        self.assertIn("signed in", report.note)
        lines = dependencies.report_lines(report)
        self.assertIn("No open dependency pull requests.", lines)
        self.assertIn(report.note, lines)

    def test_no_repos_is_one_sentence(self) -> None:
        report = dependencies.read_open([])
        assert report.error is not None
        self.assertIn("Could not read GitHub pull requests", report.error)
        self.assertEqual(report.error.count("."), 1)


class RendererTest(unittest.TestCase):
    def data(self, report: DependencyReport | None) -> BoardData:
        return BoardData(
            state_path="C:/state.json",
            generated_at="2026-09-27 10:00",
            dependency_prs=report,
        )

    def test_board_lists_red_dependency_prs_oldest_first_with_check_and_age(self) -> None:
        newer = pr(
            274,
            title="Bump streamlit",
            created_at=_iso(2),
            failing_check="PyTest + Coverage",
            red_since=_iso(2),
        )
        older = pr(273, created_at=_iso(14), red_since=_iso(14))
        report = DependencyReport(pull_requests=(newer, older))
        html = render_board(self.data(report))
        section = html.split("<section id='dependencies'", 1)[1].split("</section>", 1)[0]
        self.assertIn("PR #273", section)
        self.assertIn("PR #274", section)
        self.assertLess(section.index("PR #273"), section.index("PR #274"))
        self.assertIn("Licence Record Freshness", section)
        self.assertIn("red for 14d", section)
        self.assertIn("PyTest + Coverage", section)
        self.assertIn("red for 2d", section)

    def test_board_says_in_one_sentence_when_github_cannot_be_read(self) -> None:
        report = DependencyReport(
            error="Could not read GitHub pull requests: gh is not installed."
        )
        html = render_board(self.data(report))
        section = html.split("<section id='dependencies'", 1)[1].split("</section>", 1)[0]
        self.assertIn("Could not read GitHub pull requests: gh is not installed.", section)
        self.assertIn("clowder board", html)
        self.assertIn("Nothing is recorded as waiting on you.", html)

    def test_board_says_when_there_are_no_open_dependency_prs(self) -> None:
        html = render_board(self.data(DependencyReport()))
        self.assertNotIn("<section id='dependencies'", html, "zero is a status line now")
        line = html.split("id='dependency-line'", 1)[1].split("</p>", 1)[0]
        self.assertIn("Dependency pull requests: none open.", line)

    def test_board_shows_a_partial_failure_even_with_zero_prs(self) -> None:
        note = (
            "Could not read GitHub pull requests: some repos could not be read: "
            "bad (gh is not signed in to GitHub)."
        )
        html = render_board(self.data(DependencyReport(note=note)))
        line = html.split("id='dependency-line'", 1)[1].split("</p>", 1)[0]
        self.assertIn("Dependency pull requests: none open.", line)
        self.assertIn(note, line)

    def test_renderer_never_asks_github(self) -> None:
        report = DependencyReport(pull_requests=(pr(),))
        html = render_board(self.data(report))
        self.assertIn("PR #273", html)
        with mock.patch.object(dependencies, "read_open") as called:
            dependency_pull_requests(self.data(report))
            render_board(self.data(report))
        called.assert_not_called()


class CommandTest(unittest.TestCase):
    def _run(self, config: Path, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            clean_env(),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(["--config", str(config), *args])
        return code, out.getvalue(), err.getvalue()

    def _config(self, root: Path) -> Path:
        repo = root / "repo"
        repo.mkdir()
        return write_config(
            root / "clowder.config.toml",
            workspace={"root": str(root)},
            state={"path": str(root / "state.json")},
            repos={"myrepo": str(repo)},
        )

    def test_inbox_and_board_both_show_the_dependency_line(self) -> None:
        report = DependencyReport(pull_requests=(pr(),))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root)
            with (
                mock.patch.object(cli, "_agents_by_name", return_value={}),
                mock.patch.object(cli.dependencies_mod, "read_open", return_value=report),
            ):
                code, out, err = self._run(config, "inbox")
            self.assertEqual(code, 0, err)
            self.assertIn("PR #273", out)
            self.assertIn("Licence Record Freshness", out)
            self.assertIn("red for 14d", out)

            page = root / "board.html"
            with (
                mock.patch.object(cli.box, "summary", return_value="box"),
                mock.patch.object(cli.dependencies_mod, "read_open", return_value=report),
            ):
                code, out, err = self._run(config, "board", "--out", str(page))
            self.assertEqual(code, 0, err)
            html = page.read_text(encoding="utf-8")
            self.assertIn("PR #273", html)
            self.assertIn("Licence Record Freshness", html)
            self.assertIn("red for 14d", html)

    def test_board_and_inbox_still_work_when_github_is_unavailable(self) -> None:
        report = DependencyReport(
            error="Could not read GitHub pull requests: gh is not installed."
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root)
            with (
                mock.patch.object(cli, "_agents_by_name", return_value={}),
                mock.patch.object(cli.dependencies_mod, "read_open", return_value=report),
            ):
                code, out, err = self._run(config, "inbox")
            self.assertEqual(code, 0, err)
            self.assertIn(report.error or "", out)

            page = root / "board.html"
            with (
                mock.patch.object(cli.box, "summary", return_value="box"),
                mock.patch.object(cli.dependencies_mod, "read_open", return_value=report),
            ):
                code, _, err = self._run(config, "board", "--out", str(page))
            self.assertEqual(code, 0, err)
            html = page.read_text(encoding="utf-8")
            self.assertIn(report.error or "", html)
            self.assertIn("clowder board", html)

    def _seed_task(self, root: Path) -> None:
        store = StateStore(root / "state.json")
        store.add(
            Task(
                id="t-0001",
                question="scout: look around",
                brief="scout: look around",
                shape="scout",
                agent="maker",
                repo="myrepo",
                repo_path=str(root / "repo"),
            )
        )
        store.save()

    def test_inbox_shows_a_partial_failure_when_no_repos_have_prs(self) -> None:
        note = (
            "Could not read GitHub pull requests: some repos could not be read: "
            "bad (could not reach GitHub)."
        )
        report = DependencyReport(note=note)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root)
            with (
                mock.patch.object(cli, "_agents_by_name", return_value={}),
                mock.patch.object(cli.dependencies_mod, "read_open", return_value=report),
            ):
                code, out, err = self._run(config, "inbox")
        self.assertEqual(code, 0, err)
        self.assertIn("No open dependency pull requests.", out)
        self.assertIn(note, out)

    def test_a_state_saving_command_makes_no_github_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root)
            self._seed_task(root)
            with (
                mock.patch.object(
                    cli.dependencies_mod,
                    "read_open",
                    side_effect=AssertionError("a state save called GitHub"),
                ) as read,
                mock.patch.object(
                    dependencies,
                    "_run_gh",
                    side_effect=AssertionError("a state save ran gh"),
                ) as ran,
            ):
                code, out, err = self._run(config, "owner", "t-0001", "--item", "look at this")
            page = (root / "board.html").read_text(encoding="utf-8")
        self.assertEqual(code, 0, err)
        self.assertIn("waiting on the owner", out)
        read.assert_not_called()
        ran.assert_not_called()
        self.assertIn("Dependency pull requests were not read for this draw.", page)

    def test_a_state_save_reuses_the_board_cache_without_github(self) -> None:
        report = DependencyReport(pull_requests=(pr(),))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root)
            self._seed_task(root)
            page = root / "board.html"
            with (
                mock.patch.object(cli.box, "summary", return_value="box"),
                mock.patch.object(
                    cli.dependencies_mod, "read_open", return_value=report
                ) as read,
            ):
                code, _, err = self._run(config, "board", "--out", str(page))
            self.assertEqual(code, 0, err)
            self.assertEqual(read.call_count, 1)
            self.assertIn("PR #273", page.read_text(encoding="utf-8"))

            with mock.patch.object(
                cli.dependencies_mod,
                "read_open",
                side_effect=AssertionError("a state save called GitHub"),
            ) as read:
                code, _, err = self._run(config, "owner", "t-0001", "--item", "look at this")
            self.assertEqual(code, 0, err)
            read.assert_not_called()
            self.assertIn("PR #273", page.read_text(encoding="utf-8"))

    def test_one_board_command_reads_github_once(self) -> None:
        report = DependencyReport(pull_requests=(pr(),))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root)
            with (
                mock.patch.object(cli.box, "summary", return_value="box"),
                mock.patch.object(
                    cli.dependencies_mod, "read_open", return_value=report
                ) as read,
            ):
                code, _, err = self._run(config, "board", "--open")
            self.assertEqual(code, 0, err)
            self.assertEqual(read.call_count, 1)

            # New draw, new store: the next command reads again.
            with (
                mock.patch.object(cli.box, "summary", return_value="box"),
                mock.patch.object(
                    cli.dependencies_mod, "read_open", return_value=report
                ) as read,
            ):
                code, _, err = self._run(config, "board")
            self.assertEqual(code, 0, err)
            self.assertEqual(read.call_count, 1)


if __name__ == "__main__":
    unittest.main()
