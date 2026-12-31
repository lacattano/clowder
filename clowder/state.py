"""The one state file.

Every task is one record in one JSON file. It is written atomically, so a crash
mid-write cannot leave a half file behind, and it is plain text, so a human can
read it and a diff can show it.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .errors import StateError
from .timeutil import elapsed_seconds, now_iso

SCHEMA_VERSION = 2

# Every top-level key this copy knows. Read once and used in two places: loading, to
# keep a key a newer copy wrote, and saving, so that key is written back. A set written
# twice is a set that drifts.
KNOWN_KEYS = {
    "schema",
    "rev",
    "seq",
    "job_seq",
    "queue_seq",
    "tasks",
    "jobs",
    "queued",
    "decisions",
    "decision_seq",
    "seen",
    "catchup_at",
    "agents",
}

DISPATCHED = "dispatched"
REPORTED = "reported"
FAILED = "failed"
ABANDONED = "abandoned"
# A step that can never report, closed with its answer kept. The value is shared
# with a closed job: both mean "not in flight any more".
CLOSED = "closed"

STATUSES = (DISPATCHED, REPORTED, FAILED, ABANDONED, CLOSED)

SHAPES = ("ship", "scout")

# What a review can say about a change. The front door records the verdict when the
# review reports; the board words its line from this, never from the fact that a
# review step exists - a change the reviewer sent back is not a pass (d-0145).
PASSED = "passed"
CHANGES_REQUESTED = "changes-requested"
REVIEW_VERDICTS = (PASSED, CHANGES_REQUESTED)

OPEN = "open"
ANSWERED = "answered"

JOB_STATUSES = (OPEN, CLOSED)
DECISION_STATUSES = (OPEN, ANSWERED)


@dataclass
class Task:
    """One dispatched job and everything known about it."""

    id: str
    question: str
    brief: str
    shape: str
    agent: str
    repo: str
    repo_path: str
    status: str = DISPATCHED
    worktree: str | None = None
    sender: str | None = None
    job: str | None = None
    branch: str | None = None
    commit: str | None = None
    created_at: str = field(default_factory=now_iso)
    dispatched_at: str | None = None
    pane_id: str | None = None
    agent_session: str | None = None
    mux_argv: list[str] = field(default_factory=list)
    mux_returncode: int | None = None
    mux_error: str | None = None
    reported_at: str | None = None
    answer: str | None = None
    answer_source: str | None = None
    # A dead step: a pane died or the machine restarted, and no answer will ever
    # come. The reason is kept; the answer stays empty.
    abandoned_at: str | None = None
    abandon_reason: str | None = None
    # A dead step closed with its answer kept, instead of abandoned. The status is
    # terminal, and the answer is not suppressed when the step is read.
    closed_at: str | None = None
    close_reason: str | None = None
    open_decision: str | None = None
    decision_answer: str | None = None
    decision_answered_at: str | None = None
    # One line the front door records when something waits on the owner and no
    # other field carries it, e.g. a report it is holding for him. `owner_detail`
    # is the full body behind that line: the options, what each costs, and the
    # recommendation. It lives with the item, never apart from it.
    owner_item: str | None = None
    owner_item_at: str | None = None
    owner_detail: str | None = None
    usage: dict[str, object] | None = None
    # The model that ran this step, read from its own session when it reported.
    # Measurement, not a guard: a session that names no model records none, and
    # nothing here can refuse a dispatch or block a pass.
    model: str | None = None
    provider: str | None = None
    # The step's cost class: none, read, suite, install, browser or model. It is the
    # one place a step says what it will take from the box, and the class gate
    # compares its footprint with the machine's headroom before the step sends.
    # Empty means the record was written before classes existed, so `heavy` says it.
    cost: str = ""
    # The old one-boolean spelling, kept so a state file written by this version is
    # still read by one that only knows `heavy`. It is true for a suite, which is
    # what `--heavy` always meant.
    heavy: bool = False
    # Fields a newer copy wrote that this code does not know. Kept, never dropped,
    # so a newer copy can still read them.
    extra: dict[str, object] = field(default_factory=dict, repr=False, compare=False)

    @property
    def decision_is_open(self) -> bool:
        return bool(self.open_decision) and not self.decision_answer

    @property
    def is_open(self) -> bool:
        return self.status == DISPATCHED

    @property
    def is_abandoned(self) -> bool:
        return self.status == ABANDONED

    @property
    def is_closed(self) -> bool:
        return self.status == CLOSED

    @property
    def age_seconds(self) -> float:
        return elapsed_seconds(self.dispatched_at or self.created_at, self.reported_at)

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> Task:
        known = {f for f in cls.__dataclass_fields__ if f != "extra"}  # type: ignore[attr-defined]
        extra = {key: value for key, value in data.items() if key not in known}
        clean = {key: value for key, value in data.items() if key in known}
        try:
            task = cls(**clean)  # type: ignore[arg-type]
        except TypeError as exc:
            raise StateError(f"task record is malformed: {exc}") from exc
        task.extra = extra
        return task

    def to_dict(self) -> dict[str, object]:
        return _with_extra(self)


@dataclass
class Job:
    """One line of work: a branch inside an agent's worktree.

    A job is not a checkout of its own. It is a branch switched inside the
    worktree of the agent that serves the repo, so the expensive part - the
    install - is paid once per agent instead of once per job.
    """

    id: str
    label: str
    repo: str
    repo_path: str
    worktree: str
    branch: str
    base: str
    agent: str
    # The change named in the owner's words, so he can follow it without a handle.
    # `label` stays the short machine-ish name used for the branch; `title` is
    # what he reads ("the page-context fix"). `effect` is one line on what it
    # changes for him. Both fall back to the label when not given.
    title: str | None = None
    effect: str | None = None
    # What the change does, in the owner's words, taken from the "For the owner:" line
    # of the review step's own report when it closes. The board renders it under the
    # waiting row, so he can decide without asking the front door what the item is.
    # None means no review has reported a usable line yet, and the row says so.
    owner_line: str | None = None
    # Reserved tag families the board colours by prefix: `sev:` (severity) and
    # `phase:` (lifecycle). One list, set with a repeatable flag, so a new family
    # needs no new field.
    labels: list[str] = field(default_factory=list)
    # The commit the branch forked from, recorded at `job open`. A history rewrite
    # replaces it; the publish gate tests that it is still in `origin/<base>`.
    base_commit: str | None = None
    status: str = OPEN
    created_at: str = field(default_factory=now_iso)
    closed_at: str | None = None
    commit: str | None = None
    reviewer: str | None = None
    review_commit: str | None = None
    handed_over_at: str | None = None
    # The review's verdict, recorded by the front door when the review reports, and
    # the detail the owner reads on the board. `review_detail` is what changes for
    # him and the evidence in one line, written to be read cold; the row states what
    # passing means itself, so the detail is not asked to repeat it. None means the
    # front door has not recorded it, and the board says so rather than filling the
    # gap with the existence of a review.
    review_verdict: str | None = None
    review_detail: str | None = None
    # Set when `job reopen` sends the change back. The review stays on the record -
    # the verdict and its detail are the reviewer's findings, and a later reader needs
    # them - but it is no longer live: the job reads in progress and the owner is not
    # invited to act on it. A new handover clears it.
    review_superseded_at: str | None = None
    released_at: str | None = None
    held_ref: str | None = None
    # The owner's recorded words. A pass lets the branch be published; a merge
    # word lets it be merged. They are separate on purpose: one is not the other.
    pass_shown: str | None = None
    pass_answer: str | None = None
    pass_at: str | None = None
    pass_by: str | None = None
    # The commit the owner's pass is bound to: the reviewed commit at the time of
    # the pass. A forward base merge keeps it an ancestor of the branch; a new
    # writer commit breaks it, so the pass is stale and the new work is re-walked.
    pass_commit: str | None = None
    merge_word: str | None = None
    merge_word_at: str | None = None
    merge_word_by: str | None = None
    published_at: str | None = None
    merged_at: str | None = None
    # The pull request the job's merge was aimed at, and the last attempt that did not
    # merge. `job close` reads them: closing the record beside an open pull request is
    # the defect d-0199, and a failed merge used to leave nothing behind to refuse on.
    pr: str | None = None
    merge_failed_at: str | None = None
    merge_failed_why: str | None = None
    # A published job, waiting only on the owner's merge word, parks its branch:
    # the space goes back to the base and is free for the next job, while the
    # branch and the commit the owner's word was for stay on the record. Parking
    # is the release the record already understands (`released_at`); these two
    # fields say why it was released and which commit must still be the one merged.
    parked_at: str | None = None
    park_commit: str | None = None
    # Fields a newer copy wrote that this code does not know; kept, never dropped.
    extra: dict[str, object] = field(default_factory=dict, repr=False, compare=False)

    @property
    def is_open(self) -> bool:
        return self.status == OPEN

    @property
    def is_parked(self) -> bool:
        return bool(self.parked_at)

    @property
    def name_in_words(self) -> str:
        """The change named the way the owner would name it, title or label."""
        return (self.title or "").strip() or self.label

    @property
    def effect_in_words(self) -> str:
        """One line on what the change does, or the branch when none was given."""
        return (self.effect or "").strip() or self.branch

    @property
    def state_in_words(self) -> str:
        """Where the change is, in words, derived from what the record holds.

        Derived, never stored, so it cannot drift from the pass and merge word
        the owner actually gave:
          merged -> closed -> waiting on the merge word -> passed
          -> changes requested | waiting on the walkthrough -> in progress

        The review's verdict decides between those last two. A review step that has
        reported is not a pass: without a recorded verdict the word says so, and the
        owner is not invited to answer.

        A closed job says so. Closing is a step in a change's history, and the
        owner reads this to learn the history; hiding a closed change, or
        calling it "in progress" after it stopped, tells him the wrong thing.
        """
        if self.merged_at:
            return "merged"
        if self.closed_at:
            return "closed"
        if self.published_at and not self.has_merge_word:
            return "waiting on your merge word"
        if self.has_pass:
            return "passed"
        if (
            self.reviewer
            and (self.review_commit or self.handed_over_at)
            and not self.review_superseded_at
        ):
            if self.review_verdict == CHANGES_REQUESTED:
                return "changes requested"
            if self.review_verdict == PASSED:
                return "waiting on a walkthrough"
            return "review verdict not recorded"
        return "in progress"

    def needs_rereview(self, tip: str | None) -> bool:
        """Has the job's work moved since the reviewer checked it?

        `tip` is the commit the job's branch or held ref points at now. When it is
        not the recorded review commit, the reviewer checked an older commit, so
        the owner must not be invited to walk the stale one.
        """
        return bool(
            self.is_open
            and self.reviewer
            and self.review_commit
            and not self.review_superseded_at
            and not self.has_pass
            and tip
            and tip != self.review_commit
        )

    def state_in_words_at(self, tip: str | None, *, unreadable: bool = False) -> str:
        """The state word, with a re-review state when the tip is not the check.

        `unreadable` means the tip could not be read at all, so the reviewed commit
        cannot be confirmed as the current one. That must not read as "held".
        """
        if self.needs_rereview(tip):
            return "needs re-review"
        if (
            unreadable
            and self.is_open
            and self.reviewer
            and self.review_commit
            and not self.review_superseded_at
            and not self.has_pass
        ):
            return "review unconfirmed"
        return self.state_in_words

    @property
    def has_pass(self) -> bool:
        return bool(self.pass_at)

    @property
    def has_merge_word(self) -> bool:
        return bool(self.merge_word_at)

    @property
    def age_seconds(self) -> float:
        return elapsed_seconds(self.created_at, self.closed_at)

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> Job:
        known = {f for f in cls.__dataclass_fields__ if f != "extra"}  # type: ignore[attr-defined]
        extra = {key: value for key, value in data.items() if key not in known}
        clean = {key: value for key, value in data.items() if key in known}
        try:
            job = cls(**clean)  # type: ignore[arg-type]
        except TypeError as exc:
            raise StateError(f"job record is malformed: {exc}") from exc
        job.extra = extra
        return job

    def to_dict(self) -> dict[str, object]:
        return _with_extra(self)


# The state words a step still running on the job makes premature: the ones that
# invite the owner to walk or merge, and the two review states a running review or
# fix step is about to settle. Until it does, the board says "under review".
OWNER_GATE_WORDS = (
    "waiting on a walkthrough",
    "needs re-review",
    "review unconfirmed",
    "waiting on your merge word",
    "changes requested",
    "review verdict not recorded",
)


def step_in_flight(job: Job, tasks: Sequence[Task]) -> bool:
    """Is a step on this job still running, so the owner is not invited yet?

    A review or walkthrough step sent to the reviewer is the usual case, but a
    writer's fix step counts too: either way the work is not settled, so the
    owner-facing gate word is premature. The caller applies this only to the
    words in `OWNER_GATE_WORDS`.
    """
    return any(task.job == job.id and task.is_open for task in tasks)


@dataclass
class Queued:
    """A decided-but-unsent piece of work.

    It is not a task: nothing has been sent and no agent has seen it. It exists so
    a block that clears later does not take the decision with it when the front
    door's context is refreshed.
    """

    id: str
    brief: str
    repo: str
    why: str
    agent: str | None = None
    role: str | None = None
    shape: str = "ship"
    question: str | None = None
    job: str | None = None
    # The cost class, as a Task's. It travels to the task on send, so the class gate
    # applies to a queued step too. `heavy` is the old spelling, kept for the same
    # reason as on a Task.
    cost: str = ""
    heavy: bool = False
    # Reserved tag families the board colours by prefix: `sev:` and `phase:`.
    labels: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=now_iso)
    # Fields a newer copy wrote that this code does not know; kept, never dropped.
    extra: dict[str, object] = field(default_factory=dict, repr=False, compare=False)

    @property
    def target(self) -> str:
        """Who it is for: a named agent, or the role a send must resolve."""
        return self.agent or self.role or "?"

    @property
    def age_seconds(self) -> float:
        return elapsed_seconds(self.created_at, None)

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> Queued:
        known = {f for f in cls.__dataclass_fields__ if f != "extra"}  # type: ignore[attr-defined]
        extra = {key: value for key, value in data.items() if key not in known}
        clean = {key: value for key, value in data.items() if key in known}
        try:
            item = cls(**clean)  # type: ignore[arg-type]
        except TypeError as exc:
            raise StateError(f"queued record is malformed: {exc}") from exc
        item.extra = extra
        return item

    def to_dict(self) -> dict[str, object]:
        return _with_extra(self)


def _with_extra(record: Any) -> dict[str, object]:
    """A record as a dict, with any unknown fields a newer copy wrote kept on top."""
    fields = asdict(record)
    extra = fields.pop("extra", {})
    merged: dict[str, object] = dict(extra)  # type: ignore[arg-type]
    merged.update(fields)
    return merged


def _same_path(value: object, path: str | Path) -> bool:
    """Compare two folder paths the way the filesystem does, or False."""
    if not isinstance(value, str) or not value:
        return False
    try:
        left = os.path.normcase(os.path.abspath(value))
        right = os.path.normcase(os.path.abspath(str(path)))
    except OSError:
        return False
    return left == right


# How long a state writer waits for another command's lock, and the first retry pause.
# msvcrt's blocking LK_LOCK retries for about ten seconds and then raises errno 36
# ("Resource deadlock avoided"), which crashed commands mid-way instead of waiting.
# The wait is now a bounded non-blocking retry with backoff; a holder that dies has
# its OS lock released and a save never leaves a half-written file (temp + replace).
LOCK_TIMEOUT_S = 60.0
LOCK_POLL_S = 0.05
LOCK_POLL_MAX_S = 0.5
_LOCK_HELD = threading.local()


def _lock_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _try_lock(handle: object) -> None:
    """Try one non-blocking lock of the first byte; raise OSError when held."""
    if os.name == "nt":
        import msvcrt

        handle.seek(0)  # type: ignore[attr-defined]
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]


def _unlock(handle: object) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)  # type: ignore[attr-defined]
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]


@contextlib.contextmanager
def file_lock(
    path: Path,
    *,
    timeout_s: float = LOCK_TIMEOUT_S,
    poll_s: float = LOCK_POLL_S,
) -> Iterator[None]:
    """One writer at a time across processes. The OS releases it on exit.

    Public because the defects file sits beside the state file and needs the same
    guarantee: two commands that read, change and write must not interleave.

    Acquisition retries non-blockingly with backoff until the holder releases it or
    `timeout_s` passes. A lock already held by this thread is re-entered (counted),
    so a nested save inside a command cannot deadlock itself. On timeout it raises
    StateError with a clear message instead of an OS traceback or a crash mid-save.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    key = _lock_key(path)
    held = getattr(_LOCK_HELD, "counts", None)
    if held is None:
        held = {}
        _LOCK_HELD.counts = held
    if held.get(key, 0) > 0:
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return

    handle = open(path, "a+b")
    locked = False
    try:
        deadline = time.monotonic() + max(0.0, timeout_s)
        delay = max(0.005, poll_s)
        while True:
            try:
                _try_lock(handle)
                locked = True
                break
            except OSError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise StateError(
                        f"{path}: another clowder command is holding the lock; "
                        f"waited {timeout_s:g}s. Nothing was changed - try again."
                    ) from None
                time.sleep(min(delay, remaining))
                delay = min(delay * 2, LOCK_POLL_MAX_S)
        held[key] = 1
        yield
    finally:
        if locked:
            try:
                _unlock(handle)
            except OSError:
                pass
        held.pop(key, None)
        handle.close()


@dataclass(frozen=True)
class Reservation:
    """The step counter before this command took the lock, and after.

    `moved` means another command minted a step id while this one was working, so
    the id this command would have taken was already spent. Only the step counter
    can say that: the file's revision also moves for a write that mints no id, such
    as a board read, and a revision that moved on its own is not a collision.
    """

    seq_before: int
    seq_after: int

    @property
    def moved(self) -> bool:
        return self.seq_after != self.seq_before

    @property
    def would_have_been(self) -> str:
        """The task id this command would have taken without the locked read."""
        return f"t-{self.seq_before + 1:04d}"


@dataclass
class Decision:
    """One question put to the owner, as its own record.

    The question is one line in his words; the options each carry a label and a
    one-line effect; the recommendation and source say what the front door thinks and
    where the question came from. Answering records the owner's word and the date.
    """

    id: str
    question: str
    options: list[dict[str, str]] = field(default_factory=list)
    created_at: str = field(default_factory=now_iso)
    status: str = OPEN
    recommendation: str | None = None
    source: str | None = None
    job: str | None = None
    task: str | None = None
    created_by: str | None = None
    answered_at: str | None = None
    answer: str | None = None
    answered_by: str | None = None
    extra: dict[str, object] = field(default_factory=dict, repr=False, compare=False)

    @property
    def is_open(self) -> bool:
        return self.status == OPEN and not self.answer

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> Decision:
        known = {f for f in cls.__dataclass_fields__ if f != "extra"}  # type: ignore[attr-defined]
        extra = {key: value for key, value in data.items() if key not in known}
        clean = {key: value for key, value in data.items() if key in known}
        try:
            decision = cls(**clean)  # type: ignore[arg-type]
        except TypeError as exc:
            raise StateError(f"decision record is malformed: {exc}") from exc
        decision.extra = extra
        return decision

    def to_dict(self) -> dict[str, object]:
        return _with_extra(self)


class StateStore:
    """Read and write the state file. One instance per command run."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._seq = 0
        self._job_seq = 0
        self._queue_seq = 0
        self._decision_seq = 0
        self._tasks: dict[str, Task] = {}
        self._jobs: dict[str, Job] = {}
        self._queued: dict[str, Queued] = {}
        self._decisions: dict[str, Decision] = {}
        # Agent readiness records, keyed by the live agent name.
        self._agents: dict[str, dict[str, object]] = {}
        # What the owner has already been shown: item key -> the moment it carried when
        # it was read. `catchup` writes it; every view reads it. It lives in this file
        # because the record is one file, and a second store is a second truth.
        self._seen: dict[str, str] = {}
        self._catchup_at: str | None = None
        # Top-level keys this copy does not know, kept and written back. A newer copy
        # may store something here; a save that rebuilt the payload without them would
        # delete its field as surely as a lost record. Same rule as `extra` on a task.
        self._extras: dict[str, object] = {}
        self._loaded = False
        # A revision of the file, and the records we loaded. A save that finds a
        # newer revision folds the other writer's records in, or refuses loudly.
        self._base_rev = 0
        self._base_tasks: dict[str, dict[str, object]] = {}
        self._base_jobs: dict[str, dict[str, object]] = {}
        self._base_queued: dict[str, dict[str, object]] = {}
        self._base_decisions: dict[str, dict[str, object]] = {}
        self._base_agents: dict[str, dict[str, object]] = {}
        self._thread_lock = threading.Lock()
        # True while `reserved()` holds the file lock, so a save inside that block
        # writes without taking it a second time.
        self._in_file_lock = False
        # The function that builds the page after every save, set by the CLI where the
        # config lives. None means the record-only page, which is what a bare store
        # gets: it still writes, so no caller can forget the board.
        self.board_page: Callable[[StateStore], object] | None = None

    # -- io ----------------------------------------------------------------

    def load(self) -> StateStore:
        if self._loaded:
            return self
        raw = self._read_payload()
        if raw is None:
            self._loaded = True
            return self
        version = raw.get("schema")
        if version != SCHEMA_VERSION:
            raise StateError(
                f"{self.path}: schema {version!r}, this build writes "
                f"{SCHEMA_VERSION}. Refusing to guess."
            )
        self._seq = self._int_field(raw, "seq")
        self._job_seq = self._int_field(raw, "job_seq")
        self._queue_seq = self._int_field(raw, "queue_seq")
        self._decision_seq = self._int_field(raw, "decision_seq")
        self._base_rev = self._int_field(raw, "rev")
        seen = raw.get("seen")
        self._seen = (
            {str(key): str(moment) for key, moment in seen.items()}
            if isinstance(seen, dict)
            else {}
        )
        moment = raw.get("catchup_at")
        self._catchup_at = str(moment) if isinstance(moment, str) and moment else None
        self._extras = {key: value for key, value in raw.items() if key not in KNOWN_KEYS}

        self._jobs = {
            str(key): Job.from_dict(self._record(record, key, "job"))
            for key, record in self._records(raw, "jobs").items()
        }
        self._tasks = {
            str(key): Task.from_dict(self._record(record, key, "task"))
            for key, record in self._records(raw, "tasks").items()
        }
        self._queued = {
            str(key): Queued.from_dict(self._record(record, key, "queued item"))
            for key, record in self._records(raw, "queued").items()
        }
        self._decisions = {
            str(key): Decision.from_dict(self._record(record, key, "decision"))
            for key, record in self._records(raw, "decisions").items()
        }
        agents = raw.get("agents", {})
        self._agents = (
            {str(key): dict(value) for key, value in agents.items() if isinstance(value, dict)}
            if isinstance(agents, dict)
            else {}
        )
        # A field this code does not know is a later copy's business. Say which one
        # was skipped, once, instead of refusing the whole file.
        for key, job in self._jobs.items():
            self._note_extra("job", key, job.extra)
        for key, task in self._tasks.items():
            self._note_extra("task", key, task.extra)
        for key, item in self._queued.items():
            self._note_extra("queued item", key, item.extra)
        for key, decision in self._decisions.items():
            self._note_extra("decision", key, decision.extra)
        self._snapshot_base()
        self._loaded = True
        return self

    def _read_payload(self) -> dict[str, object] | None:
        if not self.path.exists():
            return None
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise StateError(f"{self.path}: cannot read: {exc}") from exc
        if not text.strip():
            return None
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise StateError(f"{self.path}: not valid JSON: {exc}") from exc
        if not isinstance(raw, dict):
            raise StateError(f"{self.path}: expected a JSON object at the top level")
        return raw

    def _records(self, raw: dict[str, object], name: str) -> dict[str, object]:
        records = raw.get(name, {})
        if not isinstance(records, dict):
            raise StateError(f"{self.path}: {name} must be an object")
        return records

    def _int_field(self, raw: dict[str, object], name: str) -> int:
        value = raw.get(name, 0)
        if not isinstance(value, int):
            raise StateError(f"{self.path}: {name} must be an integer")
        return value

    def _record(self, record: object, key: object, label: str) -> dict[str, object]:
        if not isinstance(record, dict):
            raise StateError(f"{self.path}: {label} {key} is not an object")
        copy = dict(record)
        copy.setdefault("id", key)
        return copy

    def _snapshot_base(self) -> None:
        self._base_tasks = {key: task.to_dict() for key, task in self._tasks.items()}
        self._base_jobs = {key: job.to_dict() for key, job in self._jobs.items()}
        self._base_queued = {key: item.to_dict() for key, item in self._queued.items()}
        self._base_decisions = {
            key: decision.to_dict() for key, decision in self._decisions.items()
        }
        self._base_agents = {key: dict(value) for key, value in self._agents.items()}

    def _note_extra(self, label: str, key: object, extra: dict[str, object]) -> None:
        """One line for a field this code does not know, so the reader can tell."""
        if not extra:
            return
        names = ", ".join(sorted(str(name) for name in extra))
        print(
            f"{self.path}: {label} {key}: ignored unknown field(s) {names}; "
            "kept for a newer copy",
            file=sys.stderr,
        )

    def save(self) -> None:
        self.load()
        if self._in_file_lock:
            # A reservation already holds the lock and read the file inside it, so
            # there is nothing to fold in and nothing to wait for.
            self._write_locked()
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._thread_lock, file_lock(self._lock_file()):
                self._fold_in_other_writers()
                self._write_locked()
        self._write_page()

    def _write_page(self) -> None:
        """Rewrite the board page from this record. Never raises.

        Every state change goes through `save`, so this is the one place the page can
        be kept current and no caller has to remember a command. It reads the record
        and the files beside it and never asks the multiplexer, so a save pays for a
        page and not for a probe. A page that cannot be written is one warning: the
        record is saved, and a failed board must never fail the command that changed
        it.
        """
        from . import board, liveboard

        try:
            build = self.board_page if self.board_page is not None else liveboard.build
            data = build(self)
            board.write_board(data, liveboard.page_path(self.path))  # type: ignore[arg-type]
        except Exception as exc:  # the page must never fail the command it follows
            print(
                f"clowder: the board could not be written ({exc}); "
                "the record is saved and the page is older than it",
                file=sys.stderr,
            )

    @contextlib.contextmanager
    def reserved(self) -> Iterator[Reservation]:
        """Hold the state lock while a command mints an id and writes its record.

        A command reads the file when it starts and writes it when it finishes, and
        two commands that start together would both mint the same next id. Inside
        this block the file is read again under the lock, so the second command
        mints from what the first one wrote. Nothing is sent inside the block: it
        holds the lock, and a send can take seconds.
        """
        self.load()
        before_seq = self._seq
        with self._thread_lock, file_lock(self._lock_file()):
            self._reload()
            self._in_file_lock = True
            try:
                yield Reservation(seq_before=before_seq, seq_after=self._seq)
            finally:
                self._in_file_lock = False

    def _reload(self) -> None:
        """Read the file again, dropping what this command had in memory.

        Only a reservation calls this, and only before the command has changed
        anything: its job is to see the file as the last writer left it.
        """
        self._loaded = False
        self._tasks.clear()
        self._jobs.clear()
        self._queued.clear()
        self._decisions.clear()
        self._agents.clear()
        self._seen.clear()
        self._catchup_at = None
        self._extras.clear()
        self._seq = 0
        self._job_seq = 0
        self._queue_seq = 0
        self._decision_seq = 0
        self._base_rev = 0
        self.load()

    def _write_locked(self) -> None:
        """Write the payload. The caller holds the file lock."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": SCHEMA_VERSION,
            "rev": self._base_rev + 1,
            "seq": self._seq,
            "job_seq": self._job_seq,
            "queue_seq": self._queue_seq,
            "decision_seq": self._decision_seq,
            "decisions": {did: dec.to_dict() for did, dec in self._decisions.items()},
            "tasks": {tid: task.to_dict() for tid, task in self._tasks.items()},
            "jobs": {jid: job.to_dict() for jid, job in self._jobs.items()},
            "queued": {qid: item.to_dict() for qid, item in self._queued.items()},
            "agents": {key: dict(value) for key, value in self._agents.items()},
            "seen": dict(self._seen),
            "catchup_at": self._catchup_at,
        }
        # A key a newer copy wrote is carried through untouched, never dropped by a
        # save that only knows this much.
        for key, value in self._extras.items():
            payload.setdefault(key, value)
        text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        temp = self._temp_path()
        try:
            temp.write_text(text, encoding="utf-8")
            os.replace(temp, self.path)
        except OSError as exc:
            raise StateError(f"{self.path}: cannot write: {exc}") from exc
        finally:
            if temp.exists() and temp != self.path:
                try:
                    temp.unlink()
                except OSError:
                    pass
        self._base_rev += 1
        self._snapshot_base()

    def _lock_file(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    def _temp_path(self) -> Path:
        """A path no other writer can share, so nobody truncates another's file."""
        token = os.urandom(4).hex()
        return self.path.with_name(
            f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.{token}.tmp"
        )

    def _fold_in_other_writers(self) -> None:
        """Merge a newer file into memory, or refuse a clashing edit.

        A lost update is never silent. A record another writer changed while this
        store held it is refused; anything else is folded in.
        """
        raw = self._read_payload()
        if raw is None:
            return
        version = raw.get("schema")
        if version != SCHEMA_VERSION:
            raise StateError(
                f"{self.path}: schema {version!r}, this build writes "
                f"{SCHEMA_VERSION}. Refusing to guess."
            )
        disk_rev = self._int_field(raw, "rev")
        if disk_rev == self._base_rev:
            return
        self._tasks = self._merge_records(
            "task", self._tasks, self._base_tasks, self._records(raw, "tasks"), Task.from_dict
        )
        self._jobs = self._merge_records(
            "job", self._jobs, self._base_jobs, self._records(raw, "jobs"), Job.from_dict
        )
        self._queued = self._merge_records(
            "queued item",
            self._queued,
            self._base_queued,
            self._records(raw, "queued"),
            Queued.from_dict,
        )
        self._decisions = self._merge_records(
            "decision",
            self._decisions,
            self._base_decisions,
            self._records(raw, "decisions"),
            Decision.from_dict,
        )
        self._agents = self._merge_agents(raw)
        self._seq = max(self._seq, self._int_field(raw, "seq"))
        self._job_seq = max(self._job_seq, self._int_field(raw, "job_seq"))
        self._queue_seq = max(self._queue_seq, self._int_field(raw, "queue_seq"))
        self._decision_seq = max(self._decision_seq, self._int_field(raw, "decision_seq"))
        # A read is a snapshot of what he has seen, so the later read wins whole: two
        # panes reading at once must not merge into a picture neither of them was
        # shown.
        seen = raw.get("seen")
        moment = raw.get("catchup_at")
        if isinstance(moment, str) and (self._catchup_at is None or moment > self._catchup_at):
            if isinstance(seen, dict):
                self._seen = {str(key): str(value) for key, value in seen.items()}
            self._catchup_at = moment
        for key, value in raw.items():
            if key not in KNOWN_KEYS:
                self._extras[key] = value
        self._base_rev = disk_rev
        self._snapshot_base()

    def _merge_records(
        self,
        label: str,
        current: dict[str, Any],
        base: dict[str, dict[str, object]],
        disk: dict[str, object],
        make: Any,
    ) -> dict[str, Any]:
        now = {key: obj.to_dict() for key, obj in current.items()}
        merged: dict[str, dict[str, object]] = {}
        for key, record in disk.items():
            disk_record = self._record(record, key, label)
            if key not in now:
                was = base.get(key)
                if was is not None:
                    if was != disk_record:
                        raise self._clash(label, key)
                    continue  # our delete wins; nobody else touched it
                merged[key] = disk_record
                continue
            was = base.get(key)
            if was is not None and now[key] == was:
                merged[key] = disk_record  # we did not touch it; theirs wins
            elif was == disk_record:
                merged[key] = now[key]  # they did not touch it; ours wins
            elif now[key] == disk_record:
                merged[key] = now[key]  # both made the same record
            else:
                raise self._clash(label, key)
        for key, record in now.items():
            if key not in disk:
                merged[key] = record
        return {key: make(record) for key, record in merged.items()}

    def _clash(self, label: str, key: str) -> StateError:
        return StateError(
            f"{self.path}: {label} {key} was changed by another command; "
            "refusing a stale save. Re-run the command on the current file."
        )

    def _merge_agents(self, raw: dict[str, object]) -> dict[str, dict[str, object]]:
        disk = raw.get("agents", {})
        if not isinstance(disk, dict):
            return dict(self._agents)
        disk_agents = {
            str(key): dict(value) for key, value in disk.items() if isinstance(value, dict)
        }
        merged: dict[str, dict[str, object]] = {}
        for key, record in disk_agents.items():
            now = self._agents.get(key)
            was = self._base_agents.get(key)
            if now is None:
                if was is not None and was != record:
                    raise self._clash("agent", key)
                if was is None:
                    merged[key] = record
                continue
            if was is not None and now == was:
                merged[key] = record
            elif was == record:
                merged[key] = now
            elif now == record:
                merged[key] = now
            else:
                raise self._clash("agent", key)
        for key, record in self._agents.items():
            if key not in disk_agents:
                merged[key] = record
        return merged

    # -- agents ------------------------------------------------------------

    def agent_record(self, name: str) -> dict[str, object] | None:
        """The readiness record for one live agent name, or None if never recorded."""
        self.load()
        record = self._agents.get(name)
        return dict(record) if record is not None else None

    def set_agent_record(self, name: str, record: dict[str, object]) -> None:
        """Record an agent's readiness. Caller saves."""
        self.load()
        self._agents[name] = dict(record)

    def all_agent_records(self) -> dict[str, dict[str, object]]:
        self.load()
        return {name: dict(record) for name, record in self._agents.items()}

    # -- tasks -------------------------------------------------------------

    def next_id(self) -> str:
        self.load()  # the counter lives in the file, so read it before using it
        self._seq += 1
        return f"t-{self._seq:04d}"

    def next_job_id(self) -> str:
        self.load()
        self._job_seq += 1
        return f"j-{self._job_seq:04d}"

    def next_queue_id(self) -> str:
        self.load()
        self._queue_seq += 1
        return f"q-{self._queue_seq:04d}"

    def add_queued(self, item: Queued) -> Queued:
        self.load()
        if item.id in self._queued:
            raise StateError(f"queued item {item.id} already exists")
        self._queued[item.id] = item
        return item

    def get_queued(self, item_id: str) -> Queued:
        self.load()
        item = self._queued.get(item_id)
        if item is None:
            raise StateError(f"no queued item {item_id!r} in {self.path}")
        return item

    def all_queued(self) -> list[Queued]:
        self.load()
        return sorted(self._queued.values(), key=lambda item: item.created_at)

    # -- decisions ---------------------------------------------------------

    def next_decision_id(self) -> str:
        self.load()
        self._decision_seq += 1
        return f"dec-{self._decision_seq:04d}"

    def add_decision(self, decision: Decision) -> Decision:
        self.load()
        if decision.id in self._decisions:
            raise StateError(f"decision {decision.id} already exists")
        self._decisions[decision.id] = decision
        return decision

    def get_decision(self, decision_id: str) -> Decision:
        self.load()
        decision = self._decisions.get(decision_id)
        if decision is None:
            raise StateError(f"no decision {decision_id!r} in {self.path}")
        return decision

    def all_decisions(self) -> list[Decision]:
        self.load()
        return sorted(self._decisions.values(), key=lambda d: (d.created_at, d.id))

    def open_decisions(self) -> list[Decision]:
        return [decision for decision in self.all_decisions() if decision.is_open]

    @property
    def catchup_at(self) -> str | None:
        """When the owner last read the catch-up, or None if he never has."""
        self.load()
        return self._catchup_at

    def seen(self) -> dict[str, str]:
        """What he has already been shown: item key -> the moment it carried then."""
        self.load()
        return dict(self._seen)

    def record_read(self, picture: dict[str, str], *, at: str) -> None:
        """Record the picture he was just shown, in full. Caller saves.

        It replaces the last picture rather than growing it: an item that leaves and
        comes back is not something he has already read, and a set that only grew could
        never say so.
        """
        self.load()
        self._seen = dict(picture)
        self._catchup_at = at

    def mark_seen(self, moments: dict[str, str], *, at: str) -> None:
        """Record that he has now been shown these items. Kept for one caller."""
        self.record_read(moments, at=at)

    def remove_queued(self, item_id: str) -> Queued:
        self.load()
        item = self._queued.pop(item_id, None)
        if item is None:
            raise StateError(f"no queued item {item_id!r} in {self.path}")
        return item

    def add_job(self, job: Job) -> Job:
        self.load()
        if job.id in self._jobs:
            raise StateError(f"job {job.id} already exists")
        self._jobs[job.id] = job
        return job

    def get_job(self, job_id: str) -> Job:
        self.load()
        job = self._jobs.get(job_id)
        if job is None:
            raise StateError(f"no job {job_id!r} in {self.path}")
        return job

    def all_jobs(self) -> list[Job]:
        self.load()
        return sorted(self._jobs.values(), key=lambda j: j.created_at)

    def open_jobs(self) -> list[Job]:
        return [job for job in self.all_jobs() if job.is_open]

    def job_for_branch(self, branch: str) -> Job | None:
        for job in self.open_jobs():
            if job.branch == branch:
                return job
        return None

    def add(self, task: Task) -> Task:
        self.load()
        if task.id in self._tasks:
            raise StateError(f"task {task.id} already exists")
        self._tasks[task.id] = task
        return task

    def remove_task(self, task_id: str) -> Task:
        """Drop a row a command wrote and then could not use.

        Only a step that was reserved and never reached a pane is removed. The id
        stays spent: a sequence that went backwards could be minted again by the
        next command.
        """
        self.load()
        task = self._tasks.pop(task_id, None)
        if task is None:
            raise StateError(f"no task {task_id!r} in {self.path}")
        return task

    def get(self, task_id: str) -> Task:
        self.load()
        task = self._tasks.get(task_id)
        if task is None:
            raise StateError(f"no task {task_id!r} in {self.path}")
        return task

    def all(self) -> list[Task]:
        self.load()
        return sorted(self._tasks.values(), key=lambda t: t.created_at)

    def select(
        self,
        status: str | None = None,
        agent: str | None = None,
        repo: str | None = None,
        open_only: bool = False,
    ) -> list[Task]:
        tasks = self.all()
        if open_only:
            tasks = [t for t in tasks if t.is_open]
        if status:
            tasks = [t for t in tasks if t.status == status]
        if agent:
            tasks = [t for t in tasks if t.agent == agent]
        if repo:
            tasks = [t for t in tasks if t.repo == repo]
        return tasks

    def __len__(self) -> int:
        self.load()
        return len(self._tasks)

    def drop_unknown_fields(self, field: str) -> dict[str, int]:
        """Remove one unknown field from every record that carries it.

        Returns how many were dropped, per record type. Only the in-memory
        records change; the caller takes a backup first and then calls `save`.
        """
        self.load()
        removed = {"task": 0, "job": 0, "queued": 0}
        groups = (("task", self._tasks), ("job", self._jobs), ("queued", self._queued))
        for label, records in groups:
            for record in records.values():
                if field in record.extra:
                    del record.extra[field]
                    removed[label] += 1
        return removed

    def rename_agent(
        self,
        old: str,
        new: str,
        *,
        old_path: str | Path | None = None,
        new_path: str | Path | None = None,
    ) -> dict[str, int]:
        """Point every record that names one agent, or its folder, at the new name.

        Only the in-memory records change; the caller saves once, after every
        other place the name lives has changed. A task's `agent` and `worktree`, a
        job's `agent`, `reviewer` and `worktree`, and a queued item's `agent` all
        carry the name or the folder.

        `old_path` and `new_path` are the space folder before and after a move. A
        record whose `worktree` is that exact folder is repointed, so a stored
        path never names a folder that no longer exists. The agent's own ready
        record is renamed too; its `cwd` is repointed only when the folder really
        moved, so a rename that keeps the folder records the real path.
        """
        self.load()
        changed = {"tasks": 0, "jobs": 0, "queued": 0, "worktrees": 0}
        if old in self._agents:
            record = dict(self._agents.pop(old))
            record["name"] = new
            if (
                old_path is not None
                and new_path is not None
                and _same_path(record.get("cwd"), old_path)
            ):
                record["cwd"] = str(new_path)
            self._agents[new] = record
        repoint = old_path is not None and new_path is not None
        for task in self._tasks.values():
            if task.agent == old:
                task.agent = new
                changed["tasks"] += 1
            if repoint and _same_path(task.worktree, old_path):  # type: ignore[arg-type]
                task.worktree = str(new_path)
                changed["worktrees"] += 1
        for job in self._jobs.values():
            hit = False
            if job.agent == old:
                job.agent = new
                hit = True
            if job.reviewer == old:
                job.reviewer = new
                hit = True
            if hit:
                changed["jobs"] += 1
            if repoint and _same_path(job.worktree, old_path):  # type: ignore[arg-type]
                job.worktree = str(new_path)
                changed["worktrees"] += 1
        for item in self._queued.values():
            if item.agent == old:
                item.agent = new
                changed["queued"] += 1
        return changed

    def __iter__(self) -> Iterator[Task]:
        return iter(self.all())
