"""The board keeper: keep the page live while a step is open, with no port.

The page itself is one static file; a state-changing command rewrites it from the
record alone, and a browser tab re-reads it every 15 seconds while a step is open.
Without a keeper, nothing redraws it live between commands, so worker state and
GitHub read times go stale. The keeper is one small process that, while any step is
open, redraws the page live every interval and stops when no step is open.

It never opens a socket or port. Its state beside the state file is:

- `board-keeper.pid`   the running keeper's pid, start time, interval and target
- `board-keeper.lock`  the OS file lock that makes a second keeper refuse to start
- `board-keeper.log`   append-only debug lines: start, redraw, wait, stop, error
- `board-keeper.stop`  a requested clean stop, removed when the keeper exits

A crashed keeper leaves its pid file behind; the OS drops the lock when it exits, so
the next keeper cleans the stale record and starts. `clowder board --stop` writes the
stop file and the keeper exits cleanly, removing its pid and stop state; the empty lock
file stays on disk, unlocked, and is reused by the next keeper.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .board import LIVE_META
from .timeutil import now_iso, to_epoch

DEFAULT_INTERVAL_S = 30.0
# How long a sleeping keeper waits between cheap polls of the stop file and the board's
# modification time. A state save rewrites the board file, so this is how a sleeping
# keeper notices work changed without paying for a state read every second.
WAIT_POLL_S = 0.5
PID_NAME = "board-keeper.pid"
LOG_NAME = "board-keeper.log"
LOCK_NAME = "board-keeper.lock"
STOP_NAME = "board-keeper.stop"


def pid_path(state_path: str | Path) -> Path:
    return Path(state_path).with_name(PID_NAME)


def log_path(state_path: str | Path) -> Path:
    return Path(state_path).with_name(LOG_NAME)


def lock_path(state_path: str | Path) -> Path:
    return Path(state_path).with_name(LOCK_NAME)


def stop_path(state_path: str | Path) -> Path:
    return Path(state_path).with_name(STOP_NAME)


@dataclass(frozen=True)
class WatchState:
    """What the pure decision needs to know at one tick."""

    now: float
    interval: float
    open_steps: int
    board_exists: bool
    live_read_at: float | None
    record_changed_at: float | None = None
    stop_requested: bool = False
    # When the keeper last finished a live redraw. It spaces redraws from completion so
    # a draw that itself took nearly the interval cannot make the keeper spin.
    last_draw_at: float | None = None


def next_action(state: WatchState) -> tuple[str, float]:
    """Decide the keeper's next act: ("stop" | "redraw" | "wait", delay_seconds).

    - Stop when a stop is requested or no step is open: the keeper exists only while
      work runs, so it does not sit idle forever.
    - Redraw when there is no board, no live read stamp, the record changed after the
      last live read, a timestamp is in the future (not trusted), or the live read is
      older than the interval.
    - Wait for the rest of the interval otherwise. The wait is bounded, so the loop
      never spins on no-ops.
    """
    if state.stop_requested:
        return ("stop", 0.0)
    if state.open_steps <= 0:
        return ("stop", 0.0)
    if not state.board_exists or state.live_read_at is None:
        return ("redraw", 0.0)
    if (
        state.record_changed_at is not None
        and state.record_changed_at > state.live_read_at + 1.0
    ):
        return ("redraw", 0.0)
    age = state.now - state.live_read_at
    if age < 0:
        # A timestamp in the future cannot be trusted: refresh now.
        return ("redraw", 0.0)
    interval = max(0.0, float(state.interval))
    # A successful draw spaces the next one from its completion, so a draw that took
    # nearly the interval cannot make the keeper redraw back to back.
    if state.last_draw_at is not None and state.last_draw_at <= state.now:
        since_draw = state.now - float(state.last_draw_at)
        if since_draw < interval:
            return ("wait", interval - since_draw)
    if age >= interval:
        return ("redraw", 0.0)
    return ("wait", max(0.0, interval - age))


@contextmanager
def keeper_lock(path: Path) -> Iterator[bool]:
    """Try to hold the keeper's process lock; yield True when this process holds it.

    A non-blocking OS file lock: two keepers cannot both hold it, and the OS releases
    it if a keeper dies without cleanup.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    locked = False
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                locked = True
            except OSError:
                locked = False
        else:
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]
                locked = True
            except OSError:
                locked = False
        yield locked
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
            except OSError:
                pass
        handle.close()


def read_pid_record(state_path: str | Path) -> dict[str, object] | None:
    """The keeper record beside the state, or None when absent or unreadable."""
    target = pid_path(state_path)
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def write_pid_record(state_path: str | Path, record: dict[str, object]) -> None:
    target = pid_path(state_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, target)


def remove_pid_file(state_path: str | Path) -> None:
    try:
        pid_path(state_path).unlink()
    except OSError:
        pass


def stop_requested(state_path: str | Path) -> bool:
    return stop_path(state_path).exists()


def request_stop(state_path: str | Path) -> None:
    target = stop_path(state_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"{now_iso()} stop requested\n", encoding="utf-8")


def clear_stop_file(state_path: str | Path) -> None:
    try:
        stop_path(state_path).unlink()
    except OSError:
        pass


def log_line(state_path: str | Path, message: str) -> None:
    """Append one debug line to the keeper log; never fails the keeper."""
    try:
        target = log_path(state_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(f"{now_iso()} {message}\n")
    except OSError:
        pass


def read_live_stamp(path: str | Path) -> str | None:
    """The page's `clowder-live` meta content, or None when absent/unreadable."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(rf'<meta name="{LIVE_META}" content="([^"]*)"', text)
    return match.group(1) if match else None


def read_live_epoch(path: str | Path) -> float | None:
    """When the current page last read the live roster, as an epoch, or None."""
    value = read_live_stamp(path)
    if not value:
        return None
    epoch = to_epoch(value)
    if epoch is None or epoch <= 0:
        return None
    return epoch


def _board_mtime(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _wait_until(
    deadline: float,
    state_path: str | Path,
    target: Path,
    mtime: int | None,
    *,
    now_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
    poll: float = WAIT_POLL_S,
) -> str:
    """Sleep in short polls until the deadline, a stop request, or the board changes.

    Returns "stop", "changed" or "due". Only stats the page and checks the stop file,
    so a sleeping keeper does not re-read the state file every second.
    """
    while True:
        if stop_requested(state_path):
            return "stop"
        if _board_mtime(target) != mtime:
            return "changed"
        remaining = deadline - now_fn()
        if remaining <= 0:
            return "due"
        sleep_fn(min(remaining, poll))


def run_watch(
    state_path: str | Path,
    target: str | Path,
    *,
    interval: float,
    draw: Callable[[], None],
    status: Callable[[], tuple[int, float | None]],
    now_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_ticks: int | None = None,
    poll_s: float = WAIT_POLL_S,
) -> int:
    """Run the keeper loop until no open step remains or a stop is requested.

    Returns 0 after a clean stop, 2 when another keeper already holds the lock.
    `status()` returns (open_steps, record_changed_at_epoch). `draw()` writes the
    live page and must not record a look. Both are callbacks so a test can drive the
    loop with a fake clock and no sleeps.
    """
    page = Path(target)
    with keeper_lock(lock_path(state_path)) as held:
        if not held:
            existing = read_pid_record(state_path) or {}
            existing_pid = existing.get("pid", "?")
            log_line(
                state_path,
                f"refused to start: another board keeper is running (pid {existing_pid})",
            )
            return 2
        prior = read_pid_record(state_path)
        if prior is not None and prior.get("pid") != os.getpid():
            log_line(
                state_path, f"cleaned stale keeper record from pid {prior.get('pid', '?')}"
            )
        elif pid_path(state_path).exists() and prior is None:
            log_line(state_path, "cleaned unreadable stale keeper record")
        clear_stop_file(state_path)
        write_pid_record(
            state_path,
            {
                "pid": os.getpid(),
                "started_at": now_iso(),
                "interval": interval,
                "target": str(page),
                "log": str(log_path(state_path)),
            },
        )
        log_line(state_path, f"keeper started pid {os.getpid()} interval {interval:g}s")
        ticks = 0
        last_draw_at: float | None = None
        try:
            while True:
                ticks += 1
                if max_ticks is not None and ticks > max_ticks:
                    log_line(state_path, "stopped: tick budget reached")
                    break
                stop = stop_requested(state_path)
                try:
                    open_steps, changed = status()
                except Exception as exc:
                    log_line(state_path, f"status failed: {exc}")
                    if stop:
                        log_line(state_path, "stopped: stop requested")
                        break
                    _wait_until(
                        now_fn() + max(interval, poll_s),
                        state_path,
                        page,
                        _board_mtime(page),
                        now_fn=now_fn,
                        sleep_fn=sleep_fn,
                        poll=poll_s,
                    )
                    continue
                live = read_live_epoch(page)
                action, delay = next_action(
                    WatchState(
                        now=now_fn(),
                        interval=interval,
                        open_steps=open_steps,
                        board_exists=page.is_file(),
                        live_read_at=live,
                        record_changed_at=changed,
                        stop_requested=stop,
                        last_draw_at=last_draw_at,
                    )
                )
                if action == "stop":
                    log_line(
                        state_path,
                        "stopped: stop requested" if stop else "stopped: no open step",
                    )
                    break
                if action == "redraw":
                    try:
                        draw()
                    except Exception as exc:
                        log_line(state_path, f"redraw failed: {exc}")
                        _wait_until(
                            now_fn() + max(interval, poll_s),
                            state_path,
                            page,
                            _board_mtime(page),
                            now_fn=now_fn,
                            sleep_fn=sleep_fn,
                            poll=poll_s,
                        )
                        continue
                    last_draw_at = now_fn()
                    log_line(state_path, "redrew the board live")
                    continue
                # wait: bounded, interrupted by a stop request or a state save's page write
                mtime = _board_mtime(page)
                outcome = _wait_until(
                    now_fn() + max(0.0, delay),
                    state_path,
                    page,
                    mtime,
                    now_fn=now_fn,
                    sleep_fn=sleep_fn,
                    poll=poll_s,
                )
                if outcome == "stop":
                    log_line(state_path, "stopped: stop requested")
                    break
        finally:
            record = read_pid_record(state_path)
            if record is None or record.get("pid") == os.getpid():
                remove_pid_file(state_path)
            clear_stop_file(state_path)
            log_line(state_path, "keeper stopped")
    return 0
