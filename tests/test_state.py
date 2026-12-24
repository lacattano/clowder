from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from clowder.errors import StateError
from clowder.state import (
    ABANDONED,
    DISPATCHED,
    REPORTED,
    SCHEMA_VERSION,
    Job,
    Queued,
    StateStore,
    Task,
    file_lock,
)
from clowder.timeutil import now_iso

REPO = Path(__file__).resolve().parent.parent

# Two writers, in two processes, as two crew commands would be.
WRITER = (
    "import sys\n"
    "from clowder.state import StateStore, Task\n"
    "path, tid = sys.argv[1], sys.argv[2]\n"
    "store = StateStore(path)\n"
    "store.add(Task(id=tid, question='q', brief='b', shape='ship',\n"
    "               agent='maker', repo='repo', repo_path='C:/repo'))\n"
    "store.save()\n"
)

# A writer that claims its id inside the reservation, and can hold the lock a
# moment, so a second writer is made to wait outside it. It writes its signal
# file once it is inside, so a test can start the second writer at a known point.
RESERVER = (
    "import sys, time\n"
    "from pathlib import Path\n"
    "from clowder.state import StateStore, Task\n"
    "path, agent, hold, signal = sys.argv[1], sys.argv[2], float(sys.argv[3]), sys.argv[4]\n"
    "store = StateStore(path)\n"
    "with store.reserved() as held:\n"
    "    if signal:\n"
    "        Path(signal).write_text('holding', encoding='utf-8')\n"
    "    time.sleep(hold)\n"
    "    store.add(Task(id=store.next_id(), question='q', brief=agent, shape='scout',\n"
    "                   agent=agent, repo='repo', repo_path='C:/repo'))\n"
    "    store.save()\n"
    "print(held.would_have_been, held.moved)\n"
)


def make_task(task_id: str = "t-0001", **overrides: object) -> Task:
    base: dict[str, object] = {
        "id": task_id,
        "question": "does the site need a refund policy?",
        "brief": "scout: check the terms page",
        "shape": "scout",
        "agent": "verifier",
        "repo": "myrepo",
        "repo_path": "C:/code/myrepo",
    }
    base.update(overrides)
    return Task(**base)  # type: ignore[arg-type]


def make_queued(item_id: str = "q-0001", **overrides: object) -> Queued:
    base: dict[str, object] = {
        "id": item_id,
        "brief": "ship: add the refund page",
        "repo": "myrepo",
        "why": "the maker's space holds an open job",
        "agent": "maker",
    }
    base.update(overrides)
    return Queued(**base)  # type: ignore[arg-type]


def make_job(job_id: str = "j-0001", **overrides: object) -> Job:
    base: dict[str, object] = {
        "id": job_id,
        "label": "refund",
        "repo": "myrepo",
        "repo_path": "C:/code/myrepo",
        "worktree": "C:/code/myrepo/.worktrees/maker",
        "branch": "task/refund",
        "base": "main",
        "agent": "maker",
    }
    base.update(overrides)
    return Job(**base)  # type: ignore[arg-type]


class StateStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.json"

    def test_missing_file_is_an_empty_store(self) -> None:
        store = StateStore(self.path)
        self.assertEqual(len(store), 0)
        self.assertEqual(store.all(), [])

    def test_add_then_reload_round_trips_every_field(self) -> None:
        store = StateStore(self.path)
        task = make_task(
            worktree="C:/wt/refund",
            status=REPORTED,
            dispatched_at=now_iso(),
            reported_at=now_iso(),
            answer="yes, it is missing",
            answer_source="session",
            open_decision="14 days or 30?",
            usage={"turns": 3, "total_tokens": 8200},
            mux_argv=["herdr", "agent", "prompt", "verifier", "brief"],
        )
        store.add(task)
        store.save()

        reloaded = StateStore(self.path).get("t-0001")
        self.assertEqual(reloaded.question, task.question)
        self.assertEqual(reloaded.worktree, "C:/wt/refund")
        self.assertEqual(reloaded.status, REPORTED)
        self.assertEqual(reloaded.answer, "yes, it is missing")
        self.assertEqual(reloaded.open_decision, "14 days or 30?")
        self.assertEqual(reloaded.usage, {"turns": 3, "total_tokens": 8200})
        self.assertEqual(reloaded.mux_argv[-1], "brief")

    def test_a_heavy_step_round_trips_and_defaults_to_light(self) -> None:
        store = StateStore(self.path)
        store.add(make_task("t-0001", heavy=True))
        store.save()
        self.assertTrue(StateStore(self.path).get("t-0001").heavy)

        # A record written before the field existed is light, not malformed: the
        # dataclass default fills it, so the schema needs no bump.
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        payload["tasks"]["t-0001"].pop("heavy")
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertFalse(StateStore(self.path).get("t-0001").heavy)

    def test_a_decision_answer_survives_a_reload(self) -> None:
        store = StateStore(self.path)
        store.add(
            make_task(
                open_decision="14 days or 30?",
                decision_answer="14 days",
                decision_answered_at="2026-09-29T10:00:00Z",
            )
        )
        store.save()

        reloaded = StateStore(self.path).get("t-0001")
        self.assertEqual(reloaded.open_decision, "14 days or 30?")
        self.assertEqual(reloaded.decision_answer, "14 days")
        self.assertEqual(reloaded.decision_answered_at, "2026-09-29T10:00:00Z")
        self.assertFalse(reloaded.decision_is_open, "his answer closes it")

    def test_next_id_increments_and_survives_reload(self) -> None:
        store = StateStore(self.path)
        first = store.next_id()
        store.add(make_task(first))
        store.save()

        second_store = StateStore(self.path)
        second = second_store.next_id()
        self.assertEqual(first, "t-0001")
        self.assertEqual(second, "t-0002")

    def test_duplicate_id_is_refused(self) -> None:
        store = StateStore(self.path)
        store.add(make_task("t-0001"))
        with self.assertRaises(StateError):
            store.add(make_task("t-0001"))

    def test_unknown_id_says_which_file(self) -> None:
        store = StateStore(self.path)
        with self.assertRaises(StateError) as caught:
            store.get("t-9999")
        self.assertIn(str(self.path), str(caught.exception))

    def test_corrupt_json_is_refused(self) -> None:
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(StateError) as caught:
            StateStore(self.path).load()
        self.assertIn("not valid JSON", str(caught.exception))

    def test_unknown_schema_is_refused(self) -> None:
        self.path.write_text(
            json.dumps({"schema": 99, "seq": 0, "tasks": {}}), encoding="utf-8"
        )
        with self.assertRaises(StateError) as caught:
            StateStore(self.path).load()
        self.assertIn("schema", str(caught.exception))

    def test_an_unknown_task_field_is_ignored_and_kept(self) -> None:
        record = make_task("t-0001").to_dict()
        record["surprise"] = 7
        payload = {"schema": SCHEMA_VERSION, "seq": 1, "tasks": {"t-0001": record}}
        self.path.write_text(json.dumps(payload), encoding="utf-8")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            store = StateStore(self.path)
            task = store.get("t-0001")
        self.assertEqual(task.extra, {"surprise": 7})
        self.assertIn("surprise", err.getvalue(), "the reader names the field it ignored")

        store.save()  # a newer copy may still need it, so it is not dropped
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["tasks"]["t-0001"]["surprise"], 7)

    def test_an_unknown_top_level_key_survives_a_save(self) -> None:
        # Blocker from the j-0231 review: a save rebuilt the payload without top-level
        # keys it did not know, so an older copy dropped `seen` and `catchup_at`. A key
        # this copy does not know is carried through like a field on a record.
        store = StateStore(self.path)
        store.add(make_task())
        store.save()
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        raw["a_newer_copy"] = {"kept": True}
        self.path.write_text(json.dumps(raw), encoding="utf-8")

        later = StateStore(self.path)
        later.add(make_task("t-0002"))
        later.save()
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["a_newer_copy"], {"kept": True})
        self.assertIn("t-0002", saved["tasks"], "the save still worked")

    def test_the_read_picture_survives_a_round_trip(self) -> None:
        store = StateStore(self.path)
        store.record_read(
            {"landed:j-1": "2026-10-29T09:00:00Z|merged"}, at="2026-10-29T10:00:00Z"
        )
        store.save()
        again = StateStore(self.path)
        self.assertEqual(again.seen(), {"landed:j-1": "2026-10-29T09:00:00Z|merged"})
        self.assertEqual(again.catchup_at, "2026-10-29T10:00:00Z")

    def test_drop_unknown_fields_removes_the_named_field_everywhere(self) -> None:
        task = make_task("t-0001")
        task.extra = {"surprise": 1}
        job = make_job("j-0001")
        job.extra = {"surprise": 2}
        item = make_queued("q-0001")
        item.extra = {"surprise": 3}
        store = StateStore(self.path)
        store.add(task)
        store.add_job(job)
        store.add_queued(item)
        store.save()

        store = StateStore(self.path)
        removed = store.drop_unknown_fields("surprise")
        self.assertEqual(removed, {"task": 1, "job": 1, "queued": 1})
        store.save()
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        for group, key in (("tasks", "t-0001"), ("jobs", "j-0001"), ("queued", "q-0001")):
            self.assertNotIn("surprise", saved[group][key])

    def test_drop_unknown_fields_leaves_known_fields_alone(self) -> None:
        store = StateStore(self.path)
        store.add(make_task("t-0001", answer="kept"))
        store.save()
        removed = store.drop_unknown_fields("surprise")
        self.assertEqual(removed, {"task": 0, "job": 0, "queued": 0})
        self.assertEqual(store.get("t-0001").answer, "kept")

    def test_an_abandoned_step_survives_a_reload_with_no_answer(self) -> None:
        task = make_task("t-0001")
        task.status = ABANDONED
        task.abandoned_at = now_iso()
        task.abandon_reason = "the pane died"
        store = StateStore(self.path)
        store.add(task)
        store.save()

        again = StateStore(self.path).get("t-0001")
        self.assertTrue(again.is_abandoned)
        self.assertFalse(again.is_open)
        self.assertIsNone(again.answer)
        self.assertEqual(again.abandon_reason, "the pane died")
        self.assertEqual(again.abandoned_at, task.abandoned_at)

    def test_save_leaves_no_temp_file(self) -> None:
        store = StateStore(self.path)
        store.add(make_task())
        store.save()
        leftovers = [p.name for p in self.path.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_select_filters(self) -> None:
        store = StateStore(self.path)
        store.add(make_task("t-0001", agent="maker", status=DISPATCHED))
        store.add(make_task("t-0002", agent="verifier", status=REPORTED, answer="done"))
        store.add(make_task("t-0003", agent="verifier", repo="other", status=DISPATCHED))
        store.save()

        self.assertEqual(len(store.all()), 3)
        self.assertEqual([t.id for t in store.select(agent="verifier")], ["t-0002", "t-0003"])
        self.assertEqual([t.id for t in store.select(open_only=True)], ["t-0001", "t-0003"])
        self.assertEqual([t.id for t in store.select(repo="other")], ["t-0003"])
        self.assertEqual([t.id for t in store.select(status=REPORTED)], ["t-0002"])

    def test_open_means_no_answer_yet(self) -> None:
        self.assertTrue(make_task(status=DISPATCHED).is_open)
        self.assertFalse(make_task(status=REPORTED).is_open)

    def test_age_is_measured_from_dispatch(self) -> None:
        task = make_task(
            dispatched_at="2026-09-27T10:00:00Z", reported_at="2026-09-27T10:00:14Z"
        )
        self.assertAlmostEqual(task.age_seconds, 14.0, places=3)


class QueuedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.json"

    def test_a_queued_item_survives_a_reload(self) -> None:
        store = StateStore(self.path)
        item = make_queued(shape="scout", job="j-0001", question="the refund page?")
        store.add_queued(item)
        store.save()

        reloaded = StateStore(self.path).get_queued("q-0001")
        self.assertEqual(reloaded.brief, item.brief)
        self.assertEqual(reloaded.repo, "myrepo")
        self.assertEqual(reloaded.agent, "maker")
        self.assertEqual(reloaded.role, None)
        self.assertEqual(reloaded.why, item.why)
        self.assertEqual(reloaded.shape, "scout")
        self.assertEqual(reloaded.job, "j-0001")
        self.assertEqual(reloaded.question, "the refund page?")
        self.assertEqual(reloaded.target, "maker")

    def test_a_record_with_no_shape_reads_as_a_ship(self) -> None:
        # Every item written before the shape was stored still behaves as it did.
        item = Queued.from_dict(
            {"id": "q-0009", "brief": "b", "repo": "myrepo", "why": "w", "agent": "maker"}
        )
        self.assertEqual(item.shape, "ship")

    def test_a_role_only_item_targets_the_role(self) -> None:
        store = StateStore(self.path)
        store.add_queued(make_queued(agent=None, role="verifier"))
        store.save()

        reloaded = StateStore(self.path).get_queued("q-0001")
        self.assertEqual(reloaded.target, "verifier")

    def test_next_queue_id_increments_and_survives_reload(self) -> None:
        store = StateStore(self.path)
        first = store.next_queue_id()
        store.add_queued(make_queued(first))
        store.save()

        second_store = StateStore(self.path)
        second = second_store.next_queue_id()
        self.assertEqual(first, "q-0001")
        self.assertEqual(second, "q-0002")

    def test_removing_a_queued_item_survives_reload(self) -> None:
        store = StateStore(self.path)
        store.add_queued(make_queued())
        store.save()

        again = StateStore(self.path)
        again.remove_queued("q-0001")
        again.save()
        self.assertEqual(StateStore(self.path).all_queued(), [])

    def test_an_unknown_queued_field_is_ignored_and_kept(self) -> None:
        record = make_queued("q-0001").to_dict()
        record["surprise"] = 3
        payload = {"schema": SCHEMA_VERSION, "seq": 0, "queued": {"q-0001": record}}
        self.path.write_text(json.dumps(payload), encoding="utf-8")

        store = StateStore(self.path)
        self.assertEqual(store.get_queued("q-0001").extra, {"surprise": 3})
        store.save()
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["queued"]["q-0001"]["surprise"], 3)


class JobGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.json"

    def test_the_owner_s_two_words_survive_a_reload(self) -> None:
        store = StateStore(self.path)
        store.add_job(
            make_job(
                pass_shown="the diff of task/refund",
                pass_answer="yes, ship it",
                pass_at="2026-09-29T10:00:00Z",
                pass_by="lacattano",
                merge_word="merge it",
                merge_word_at="2026-09-29T11:00:00Z",
                merge_word_by="lacattano",
            )
        )
        store.save()

        reloaded = StateStore(self.path).get_job("j-0001")
        self.assertTrue(reloaded.has_pass)
        self.assertTrue(reloaded.has_merge_word)
        self.assertEqual(reloaded.pass_shown, "the diff of task/refund")
        self.assertEqual(reloaded.pass_answer, "yes, ship it")
        self.assertEqual(reloaded.pass_by, "lacattano")
        self.assertEqual(reloaded.merge_word, "merge it")
        self.assertEqual(reloaded.merge_word_by, "lacattano")

    def test_a_job_with_no_words_has_no_gates(self) -> None:
        job = make_job()
        self.assertFalse(job.has_pass)
        self.assertFalse(job.has_merge_word)


class ConcurrencyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.json"

    def test_two_writers_at_once_keep_every_record(self) -> None:
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", WRITER, str(self.path), tid],
                cwd=str(REPO),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for tid in ("t-0001", "t-0002")
        ]
        for proc in procs:
            _, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))

        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(set(payload["tasks"]), {"t-0001", "t-0002"})

    def test_a_reservation_reads_the_file_another_command_just_wrote(self) -> None:
        # The first writer holds the lock before it mints its id. The second starts
        # behind it and must wait, then mint the id after the first one, not the
        # same id from a file it read earlier. d-0064.
        signal = Path(self.tmp.name) / "holding"
        first = subprocess.Popen(
            [sys.executable, "-c", RESERVER, str(self.path), "maker", "3.0", str(signal)],
            cwd=str(REPO),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        # Start the second writer only once the first is inside the lock with the
        # file unwritten, so it is certain to read the older file and then wait.
        deadline = time.monotonic() + 10
        while not signal.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(signal.exists(), "the first writer never took the lock")
        second = subprocess.Popen(
            [sys.executable, "-c", RESERVER, str(self.path), "verifier", "0", ""],
            cwd=str(REPO),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        outs: list[str] = []
        for proc in (first, second):
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
            outs.append(out.strip())

        payload = json.loads(self.path.read_text(encoding="utf-8"))
        tasks = payload["tasks"]
        self.assertEqual(sorted(tasks), ["t-0001", "t-0002"])
        self.assertEqual({task["agent"] for task in tasks.values()}, {"maker", "verifier"})
        # Neither writer clashes, and the second one says which id it would have
        # taken from the file it read before it waited.
        self.assertEqual(outs, ["t-0001 False", "t-0001 True"])

    def test_a_second_writer_folds_in_a_new_record(self) -> None:
        base = StateStore(self.path)
        base.add(make_task("t-0001"))
        base.save()

        first = StateStore(self.path)
        second = StateStore(self.path)
        second.add(make_task("t-0002"))
        second.save()
        first.add(make_task("t-0003"))
        first.save()  # must keep t-0002, not lose it

        ids = {task.id for task in StateStore(self.path).all()}
        self.assertEqual(ids, {"t-0001", "t-0002", "t-0003"})

    def test_a_stale_writer_is_refused(self) -> None:
        base = StateStore(self.path)
        base.add(make_task("t-0001"))
        base.save()

        writer = StateStore(self.path)
        other = StateStore(self.path)
        writer.get("t-0001").answer = "mine"
        other.get("t-0001").answer = "theirs"
        other.save()

        with self.assertRaises(StateError) as caught:
            writer.save()
        self.assertIn("stale save", str(caught.exception))
        self.assertEqual(StateStore(self.path).get("t-0001").answer, "theirs")


class FileLockTest(unittest.TestCase):
    """The state lock retries, never dies with Errno 36, and is reentrant per thread."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.json.lock"

    def test_a_contended_lock_waits_then_raises_a_clear_state_error(self) -> None:
        holder_has_it = threading.Event()
        release = threading.Event()

        def hold() -> None:
            with file_lock(self.path, timeout_s=2.0, poll_s=0.01):
                holder_has_it.set()
                release.wait(2.0)

        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(holder_has_it.wait(2.0))
        try:
            with self.assertRaises(StateError) as caught:
                with file_lock(self.path, timeout_s=0.08, poll_s=0.005):
                    pass
        finally:
            release.set()
            thread.join(2.0)
        message = str(caught.exception)
        self.assertIn("another clowder command is holding the lock", message)
        self.assertIn("Nothing was changed", message)

    def test_a_waiting_lock_succeeds_as_soon_as_the_holder_releases(self) -> None:
        holding = threading.Event()
        release = threading.Event()

        def hold() -> None:
            with file_lock(self.path, timeout_s=2.0, poll_s=0.01):
                holding.set()
                release.wait(2.0)

        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(holding.wait(2.0))
        release.set()
        thread.join(2.0)
        with file_lock(self.path, timeout_s=0.5, poll_s=0.01):
            got_it = True
        self.assertTrue(got_it)

    def test_a_lock_is_reentrant_for_the_same_thread(self) -> None:
        with file_lock(self.path, timeout_s=0.1, poll_s=0.01):
            with file_lock(self.path, timeout_s=0.1, poll_s=0.01):
                nested = True
            with file_lock(self.path, timeout_s=0.1, poll_s=0.01):
                again = True
        self.assertTrue(nested and again)
        # Once the outermost lock is released, another thread can take it.
        acquired = threading.Event()

        def second() -> None:
            with file_lock(self.path, timeout_s=0.5, poll_s=0.01):
                acquired.set()

        thread = threading.Thread(target=second)
        thread.start()
        thread.join(2.0)
        self.assertTrue(acquired.is_set())


if __name__ == "__main__":
    unittest.main()
