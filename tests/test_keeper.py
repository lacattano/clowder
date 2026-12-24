"""The board keeper: pure decision, lock/pid lifecycle and stale state."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from clowder import cli, keeper
from clowder import dependencies as dependencies_mod
from clowder.board import BoardData, render_board
from clowder.config import load_config
from clowder.dependencies import DependencyReport
from clowder.state import StateStore
from tests.support import write_config


def iso_at(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


class NextActionTest(unittest.TestCase):
    def watch(self, **overrides: object) -> keeper.WatchState:
        base: dict[str, object] = {
            "now": 1000.0,
            "interval": 30.0,
            "open_steps": 1,
            "board_exists": True,
            "live_read_at": 990.0,
            "record_changed_at": 980.0,
        }
        base.update(overrides)
        return keeper.WatchState(**base)  # type: ignore[arg-type]

    def test_stops_on_a_stop_request_or_no_open_step(self) -> None:
        self.assertEqual(keeper.next_action(self.watch(stop_requested=True))[0], "stop")
        self.assertEqual(keeper.next_action(self.watch(open_steps=0))[0], "stop")

    def test_redraws_when_the_board_or_live_stamp_is_missing_or_stale(self) -> None:
        self.assertEqual(keeper.next_action(self.watch(board_exists=False))[0], "redraw")
        self.assertEqual(keeper.next_action(self.watch(live_read_at=None))[0], "redraw")
        self.assertEqual(
            keeper.next_action(self.watch(live_read_at=969.0))[0],
            "redraw",
            "older than the interval",
        )
        self.assertEqual(
            keeper.next_action(self.watch(live_read_at=1001.0))[0],
            "redraw",
            "a future stamp is not trusted",
        )

    def test_redraws_when_the_record_changed_after_the_live_read(self) -> None:
        self.assertEqual(
            keeper.next_action(self.watch(live_read_at=990.0, record_changed_at=995.0))[0],
            "redraw",
        )
        self.assertEqual(
            keeper.next_action(self.watch(live_read_at=990.0, record_changed_at=990.0))[0],
            "wait",
            "the same second is not a change",
        )

    def test_a_slow_draw_still_waits_after_completion_instead_of_spinning(self) -> None:
        action, delay = keeper.next_action(
            self.watch(now=1027.0, live_read_at=1000.0, last_draw_at=1027.0)
        )
        self.assertEqual(action, "wait")
        self.assertAlmostEqual(delay, 30.0, msg="one full interval after a slow draw")
        action, delay = keeper.next_action(
            self.watch(now=1060.0, live_read_at=1000.0, last_draw_at=1027.0)
        )
        self.assertEqual(action, "redraw")

    def test_waits_for_the_rest_of_the_interval_and_never_spins(self) -> None:
        action, delay = keeper.next_action(self.watch(live_read_at=990.0, now=995.0))
        self.assertEqual(action, "wait")
        self.assertAlmostEqual(delay, 25.0)
        action, delay = keeper.next_action(self.watch(live_read_at=990.0, now=1020.0))
        self.assertEqual(action, "redraw")
        self.assertEqual(delay, 0.0)


class FilesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state.json"
        self.page = self.root / "board.html"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_lock_rejects_a_second_holder_and_releases(self) -> None:
        lock = keeper.lock_path(self.state)
        with keeper.keeper_lock(lock) as first:
            self.assertTrue(first)
            with keeper.keeper_lock(lock) as second:
                self.assertFalse(second, "a second keeper must not hold the lock")
        with keeper.keeper_lock(lock) as again:
            self.assertTrue(again, "the lock is free once released")

    def test_pid_record_round_trip_and_corrupt_file(self) -> None:
        self.assertIsNone(keeper.read_pid_record(self.state))
        keeper.write_pid_record(self.state, {"pid": 123, "interval": 30.0})
        self.assertEqual(keeper.read_pid_record(self.state)["pid"], 123)
        keeper.pid_path(self.state).write_text("{not json", encoding="utf-8")
        self.assertIsNone(keeper.read_pid_record(self.state))

    def test_live_stamp_parsing_handles_missing_garbage_and_valid(self) -> None:
        self.assertIsNone(keeper.read_live_epoch(self.page))
        self.page.write_text("<html></html>", encoding="utf-8")
        self.assertIsNone(keeper.read_live_epoch(self.page))
        self.page.write_text(
            '<meta name="clowder-live" content="not-a-date">', encoding="utf-8"
        )
        self.assertIsNone(keeper.read_live_epoch(self.page))
        self.page.write_text(
            f'<meta name="clowder-live" content="{iso_at(1000.0)}">', encoding="utf-8"
        )
        self.assertAlmostEqual(keeper.read_live_epoch(self.page) or 0.0, 1000.0)

    def test_board_page_carries_the_live_meta(self) -> None:
        without = render_board(BoardData(generated_at="2026-10-26 09:00"))
        self.assertIn('<meta name="clowder-live" content="">', without)
        page = render_board(
            BoardData(
                generated_at="2026-10-26 09:00",
                roster_read_at="2026-10-26T09:00:00Z",
            )
        )
        self.assertIn('<meta name="clowder-live" content="2026-10-26T09:00:00Z">', page)


class RunWatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state.json"
        self.page = self.root / "board.html"
        self.clock = {"now": 1000.0}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def now(self) -> float:
        return self.clock["now"]

    def sleep(self, seconds: float) -> None:
        self.clock["now"] += seconds

    def test_redraws_then_waits_and_stops_when_no_step_is_open(self) -> None:
        calls = {"draw": 0, "status": 0}

        def status() -> tuple[int, float | None]:
            calls["status"] += 1
            return (1 if calls["status"] <= 2 else 0, None)

        def draw() -> None:
            calls["draw"] += 1
            self.page.write_text(
                f'<meta name="clowder-live" content="{iso_at(self.clock["now"])}">',
                encoding="utf-8",
            )

        code = keeper.run_watch(
            self.state,
            self.page,
            interval=10.0,
            draw=draw,
            status=status,
            now_fn=self.now,
            sleep_fn=self.sleep,
        )
        self.assertEqual(code, 0)
        self.assertEqual(calls["draw"], 1, "one redraw, then a bounded wait")
        self.assertFalse(keeper.pid_path(self.state).exists(), "pid file cleaned on exit")
        log = keeper.log_path(self.state).read_text(encoding="utf-8")
        self.assertIn("keeper started", log)
        self.assertIn("redrew the board live", log)
        self.assertIn("stopped: no open step", log)
        self.assertEqual(self.clock["now"], 1010.0, "waited the interval after the redraw")

    def test_stop_request_ends_the_loop_and_cleans_its_state(self) -> None:
        def status() -> tuple[int, float | None]:
            return (1, None)

        def draw() -> None:
            keeper.request_stop(self.state)
            self.page.write_text(
                f'<meta name="clowder-live" content="{iso_at(self.clock["now"])}">',
                encoding="utf-8",
            )

        code = keeper.run_watch(
            self.state,
            self.page,
            interval=30.0,
            draw=draw,
            status=status,
            now_fn=self.now,
            sleep_fn=self.sleep,
        )
        self.assertEqual(code, 0)
        self.assertFalse(keeper.pid_path(self.state).exists())
        self.assertFalse(keeper.stop_path(self.state).exists())
        self.assertIn("stopped: stop requested", keeper.log_path(self.state).read_text("utf-8"))

    def test_second_keeper_refuses_and_does_not_overwrite_the_first(self) -> None:
        keeper.write_pid_record(self.state, {"pid": 4242})
        with keeper.keeper_lock(keeper.lock_path(self.state)) as held:
            self.assertTrue(held)
            code = keeper.run_watch(
                self.state,
                self.page,
                interval=30.0,
                draw=lambda: None,
                status=lambda: (1, None),
                max_ticks=1,
                now_fn=self.now,
                sleep_fn=self.sleep,
            )
        self.assertEqual(code, 2)
        self.assertEqual(keeper.read_pid_record(self.state)["pid"], 4242)
        self.assertIn(
            "another board keeper is running",
            keeper.log_path(self.state).read_text(encoding="utf-8"),
        )

    def test_a_stale_pid_file_is_cleaned_and_reported_on_the_next_run(self) -> None:
        keeper.write_pid_record(self.state, {"pid": 999999})
        code = keeper.run_watch(
            self.state,
            self.page,
            interval=30.0,
            draw=lambda: None,
            status=lambda: (0, None),
            max_ticks=2,
            now_fn=self.now,
            sleep_fn=self.sleep,
        )
        self.assertEqual(code, 0)
        log = keeper.log_path(self.state).read_text(encoding="utf-8")
        self.assertIn("cleaned stale keeper record from pid 999999", log)
        self.assertFalse(keeper.pid_path(self.state).exists())

    def test_a_draw_error_backs_off_instead_of_churning(self) -> None:
        calls = {"draw": 0}

        def draw() -> None:
            calls["draw"] += 1
            raise OSError("disk full")

        code = keeper.run_watch(
            self.state,
            self.page,
            interval=5.0,
            draw=draw,
            status=lambda: (1, None),
            max_ticks=1,
            now_fn=self.now,
            sleep_fn=self.sleep,
        )
        self.assertEqual(code, 0)
        self.assertEqual(calls["draw"], 1)
        self.assertEqual(self.clock["now"], 1005.0, "a failed draw waits the interval")
        self.assertIn(
            "redraw failed: disk full",
            keeper.log_path(self.state).read_text(encoding="utf-8"),
        )


class BoardWatchCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state.json"
        self.config = write_config(
            Path(self.root) / "clowder.config.toml",
            workspace={"root": str(self.root)},
            state={"path": str(self.state)},
        )
        StateStore(self.state).save()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--config", str(self.config), *args])
        return code, out.getvalue(), err.getvalue()

    def test_stop_with_no_keeper_says_so_and_cleans_stale_state(self) -> None:
        code, out, _ = self.run_cli("board", "--stop")
        self.assertEqual(code, 0)
        self.assertIn("no board keeper is running", out)
        keeper.write_pid_record(self.state, {"pid": 999999})
        code, out, _ = self.run_cli("board", "--stop")
        self.assertEqual(code, 0)
        self.assertIn("cleaned stale keeper state", out)
        self.assertFalse(keeper.pid_path(self.state).exists())

    def test_watch_refuses_bad_combinations_and_a_zero_interval(self) -> None:
        code, _, err = self.run_cli("board", "--watch", "--stop")
        self.assertEqual(code, 1)
        self.assertIn("not both", err)
        code, _, err = self.run_cli("board", "--foreground")
        self.assertEqual(code, 1)
        self.assertIn("only used with --watch", err)
        code, _, err = self.run_cli("board", "--watch", "--interval", "0")
        self.assertEqual(code, 1)
        self.assertIn("positive", err)
        code, _, err = self.run_cli("board", "--watch", "--open")
        self.assertEqual(code, 1)
        self.assertIn("does not open the page", err)

    def test_foreground_watch_with_no_open_step_exits_cleanly(self) -> None:
        code, _, err = self.run_cli("board", "--watch", "--foreground")
        self.assertEqual(code, 0, err)
        self.assertFalse(keeper.pid_path(self.state).exists())
        self.assertIn(
            "stopped: no open step", keeper.log_path(self.state).read_text(encoding="utf-8")
        )


class KeeperDrawTest(unittest.TestCase):
    """A keeper draw reuses the cached GitHub report; it never fetches GitHub itself."""

    def test_keeper_draw_does_not_read_github_or_rewrite_the_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state.json"
            StateStore(state).save()
            config = load_config(
                write_config(
                    root / "clowder.config.toml",
                    workspace={"root": str(root)},
                    state={"path": str(state)},
                )
            )
            cache = root / "dependency-cache.json"
            dependencies_mod.save_cache(cache, DependencyReport())
            old = 1_000_000_000
            os.utime(cache, (old, old))
            mtime_before = cache.stat().st_mtime_ns
            content_before = cache.read_text(encoding="utf-8")

            with (
                mock.patch.object(cli, "_board_agents", return_value=([], False, None)),
                mock.patch.object(
                    cli,
                    "_dependency_report",
                    side_effect=AssertionError("the keeper must not read GitHub"),
                ),
                mock.patch.object(
                    dependencies_mod,
                    "read_open",
                    side_effect=AssertionError("the keeper must not read GitHub"),
                ),
                mock.patch.object(cli, "write_board") as written,
            ):
                cli._keeper_draw(config, state, root / "board.html")()
            data = written.call_args[0][0]
            self.assertEqual(written.call_count, 1)
            self.assertEqual(
                cache.stat().st_mtime_ns,
                mtime_before,
                "the keeper did not rewrite the dependency cache",
            )
            self.assertEqual(cache.read_text(encoding="utf-8"), content_before)
            self.assertEqual(
                data.github_read_at,
                cli._cache_stamp(cache),
                "the GitHub stamp is the cache file's old mtime, not the tick time",
            )
            self.assertIsNotNone(data.dependency_prs, "the cached report was loaded")
            self.assertIsNotNone(data.github_read_at)


if __name__ == "__main__":
    unittest.main()
