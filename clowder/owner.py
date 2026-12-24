"""What waits on the owner: one list, two views.

Seen 2026-10-26: `clowder start` printed "decisions waiting on you: 0" while a change had
been waiting for a walkthrough for a day. The board showed it, so the two views disagreed,
and the owner stopped trusting either - "anything waiting on me as i can't trust the board
at the moment".

So the list is built once, here, and both views render it. A count can no longer say zero
while a line is on the page.

Three kinds count as waiting on him:

- **decision** - a question recorded on a task: `clowder owner --item`, or an open
  decision on a report. He answers it, and the front door records his words.
- **merge** - a change that is passed, published, and waiting only for his merge word.
- **walkthrough** - a change whose review is finished and which now waits for him to be
  walked through it.

A fourth kind is honest but not his: a change that is passed and not yet published (the
front door publishes it and CI runs), or one whose merge word is recorded and is waiting
for CI before the front door merges it. It is returned separately, so a view can show it
as "not yours" without counting it.

Nothing here runs git or reads a file: it takes the tasks and jobs it is given. The board
passes its re-review notes in; `start` passes none, because it does not read the refs. The
count is the same either way - only a note differs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from .state import CHANGES_REQUESTED, PASSED, Decision, Job, Task
from .timeutil import elapsed_seconds, human_age

# A change waiting for a walkthrough past this long is flagged, so a change cannot sit
# unnoticed for days. It is the second quiet bound in the crew's pages: a step is quiet
# after an hour, a held change after a day.
HELD_QUIET_AFTER_SECONDS = 86400.0

DECISION = "decision"
MERGE = "merge"
WALKTHROUGH = "walkthrough"

# The word that answers each kind, in his terms. The front door reads this list, so the
# action has to stand alone without the crew's vocabulary. A decision used to be answered
# "type 1", by its place in the list; that number moves whenever an item clears, so on
# 2026-12-10 he answered one after it had come to mean a different change. Each line now
# carries the change's own name (see `change_name`), and that is what he replies with.
ACTIONS = {
    DECISION: "reply with your answer",
    MERGE: "reply merge",
    WALKTHROUGH: "reply pass, or what to change",
}

# The second line of a change's body: what his answer does. Stable per kind, so it is
# written once here and not typed by the front door. The first line is the reviewer's
# own "For the owner:" report, stored on the job; when there is none the row says so
# rather than looking complete.
CONSEQUENCE = {
    # The word fact is in the row's note; this line says the one thing the note must not
    # duplicate, and says it as a condition, which is what is true of a waiting row.
    MERGE: "The checks must pass before the merge.",
    WALKTHROUGH: "Your answer is the walkthrough: pass it so it can be published, or say "
    "what to change. A pass lets it be published and the checks then run; merging is a "
    "separate word from you.",
}
NO_SUMMARY = (
    "The review-ready detail was not recorded. Ask the front door what changes for you "
    "before you answer."
)
SENT_BACK = (
    "the reviewer sent it back with changes requested; the writer fixes it and the "
    "reviewer checks it again"
)
VERDICT_MISSING = (
    "the review reported, but its verdict was not recorded; the front door records it "
    "before the change is put in front of you"
)
# The row also knows when the job moved past the checked commit, or when the current
# commit could not be read. The summary on the job was written for the earlier check, so
# showing it under this commit is exactly how he would read it as describing the code in
# front of him. The old words are withheld and each case says what it knows: the moved
# case says the check is old, and the unreadable one says only what the note already
# says - the current commit could not be read.
MOVED_SUMMARY = (
    "The summary on record was written for an earlier check. Ask the front door what "
    "changed, or wait for the reviewer's next look."
)
UNREAD_SUMMARY = (
    "The summary on record was written at the last check, but the current commit could "
    "not be read. Ask the front door what changed, or wait for the reviewer's next look."
)


def _change_body(job: Job, kind: str, *, stale: str | None = None) -> str:
    """What the change does, then what his answer decides: two short wrapped lines.

    `stale` is "moved" when the branch went past the checked commit, "unread" when
    the current commit could not be read, and None when the summary matches what is
    in front of him.
    """
    detail = (job.review_detail or "").strip()
    if stale == "moved":
        summary = MOVED_SUMMARY
    elif stale == "unread":
        summary = UNREAD_SUMMARY
    elif detail:
        # The front door wrote this to be read cold: what changes, what passing
        # means, the evidence. Rendered as written, newlines included.
        summary = detail
    else:
        summary = NO_SUMMARY
        reviewer_line = " ".join((job.owner_line or "").split())
        if reviewer_line:
            summary += " What the reviewer said: " + reviewer_line
    return summary + "\n" + CONSEQUENCE[kind]


def change_name(job: Job) -> str:
    """The change's own name, the one he replies with.

    Its pull request number once one is recorded, otherwise its job number. Both are
    stable for the life of the change; the page's line numbers are not, and that is
    what cost a wrong exchange on 2026-12-10.
    """
    return f"PR {job.pr}" if job.pr else job.id


@dataclass(frozen=True)
class Waiting:
    """One thing in his queue.

    `name` is what he replies with. `heading` is the thing, in his words. `job` is the
    change this row belongs to, if any, and `id` is the row's own record - the task id,
    or the job id for a change-derived row - which is the stable fallback when another
    row on the same change has already taken the change's name.
    """

    kind: str
    name: str
    heading: str
    note: str
    action: str
    since: str
    id: str
    job: str | None = None
    detail: str | None = None
    detail_label: str | None = None

    @property
    def waited(self) -> str:
        return human_age(elapsed_seconds(self.since, None))


@dataclass(frozen=True)
class NotYours:
    """A change he might ask about, which is the front door's to move, not his."""

    heading: str
    note: str
    since: str
    id: str

    @property
    def waited(self) -> str:
        return human_age(elapsed_seconds(self.since, None))


def names_the_walkthrough(text: str) -> bool:
    """Does an owner item name the walkthrough, so it is that decision already?

    The page's own words: "reply pass" or "walkthrough". A bare "pass" is not
    enough - "should the eval pass threshold be 0.8 or 0.9?" is a different
    question, and hiding the change he is asked to pass is the failure this rule
    must not cause.
    """
    flat = " ".join(text.split()).lower()
    return "walkthrough" in flat or "reply pass" in flat


def names_the_merge(text: str) -> bool:
    """Does an owner item name the merge word, so it is the merge decision itself?

    The board derives a merge line for a job that waits on the word, and an owner item can
    be the same decision in the front door's words. That would be one decision shown
    twice, and the item is the one he answers. A word check is the narrowest rule that can
    tell that apart from an item about something else on the same job: a miss shows a
    duplicate (noise), a false hit could hide a decision, so only the explicit word counts.
    """
    return "merge" in " ".join(text.split()).lower()


def decision_detail(decision: Decision) -> str | None:
    """The body of a Decision row: each option with its cost, then the rest.

    One line per option, in the order the front door gave them; then the
    recommendation and the source, when either was recorded. Nothing is invented and
    nothing is clipped.
    """
    lines: list[str] = []
    for option in decision.options:
        if not isinstance(option, dict):
            continue
        label = str(option.get("label") or "").strip()
        effect = str(option.get("effect") or "").strip()
        if label and effect:
            lines.append(f"- {label}: {effect}")
        elif label or effect:
            lines.append(f"- {label or effect}")
    if decision.recommendation:
        lines.append(f"Recommendation: {decision.recommendation}")
    if decision.source:
        lines.append(f"Source: {decision.source}")
    return "\n".join(lines) or None


def _open_steps(tasks: Iterable[Task]) -> dict[str, int]:
    """How many steps are open on each job."""
    counts: dict[str, int] = {}
    for task in tasks:
        if task.is_open and task.job:
            counts[task.job] = counts.get(task.job, 0) + 1
    return counts


def _one_name_per_change(his: list[Waiting]) -> list[Waiting]:
    """Make the pair a reply carries - the name and the word - name exactly one row.

    A reply is the row's name plus the word that answers it ("PR 116 merge", "PR 116:
    14 days"). Two open decisions can live on one job - a decision outlives the step
    that made it, so a closed step's decision and a later step's decision on the same
    job both stand - and both rows rendered the change's name with the same word, so a
    reply by that name named neither (the review of j-0379 built it and saw two "PR 116"
    rows). The first row to carry a pair, oldest first because that is the order this
    list is built in, keeps the change's name; a later row with the same name and the
    same word answers to its own id, which is stable for the life of that row.

    An owner item and a merge line on one change keep the shared name on purpose: their
    words differ, and the pair is what he replies with, so the word is enough. Giving the
    second row the job id would name one change twice at once.

    The trade: when the row holding the change's name clears, the next row with the same
    word takes the name over, so a reply must use the name the row shows at the time.
    Every row is reachable, and no pair names two rows.
    """
    named: set[tuple[str, str]] = set()
    resolved: list[Waiting] = []
    for item in his:
        if item.job is None:
            resolved.append(item)
            continue
        pair = (item.job, item.action)
        if pair in named:
            resolved.append(replace(item, name=item.id))
        else:
            named.add(pair)
            resolved.append(item)
    return resolved


def waiting_on_owner(
    tasks: Iterable[Task],
    jobs: Iterable[Job],
    *,
    decisions: Iterable[Decision] = (),
    rereview: Mapping[str, str] | None = None,
    review_unconfirmed: Iterable[str] = (),
) -> tuple[list[Waiting], list[NotYours]]:
    """What waits on him, and what does not, from the state records alone.

    Returns `(his, not_his)`: the first list is the three kinds, oldest first; the second
    is work the front door is moving. Both are ordered oldest first, so the thing that has
    waited longest is answered first.
    """
    task_list = list(tasks)
    job_list = list(jobs)
    open_on_job = _open_steps(task_list)
    unconfirmed = set(review_unconfirmed)
    jobs_by_id = {job.id: job for job in job_list}

    def belongs_to(task: Task) -> str:
        """The change a recorded decision sits on, or the task itself when it has none."""
        job = jobs_by_id.get(task.job or "")
        return change_name(job) if job is not None else task.id

    def job_of(task: Task) -> str | None:
        """The change this task sits on, when that change is on the record."""
        return task.job if task.job in jobs_by_id else None

    his: list[Waiting] = []
    named_by_item: set[str] = set()
    pass_item_on_job: set[str] = set()
    tasks_by_id = {task.id: task for task in task_list}
    for decision in decisions:
        # A Decision record is a question in its own right. Only an unanswered one
        # stands; a chat-only question that was never recorded is not in this list.
        if not decision.is_open:
            continue
        job = jobs_by_id.get(decision.job or "")
        task = tasks_by_id.get(decision.task or "")
        if job is not None:
            name = change_name(job)
            job_id: str | None = job.id
        elif task is not None:
            name = belongs_to(task)
            job_id = job_of(task)
        else:
            name = decision.id
            job_id = None
        his.append(
            Waiting(
                kind=DECISION,
                name=name,
                heading=" ".join(decision.question.split()),
                note="your move",
                action=ACTIONS[DECISION],
                since=decision.created_at,
                id=decision.id,
                job=job_id,
                detail=decision_detail(decision),
                detail_label="options, recommendation and source"
                if decision.recommendation
                else "options and source",
            )
        )
    for task in task_list:
        # A recorded question waits on him until it is cleared or answered, whatever
        # happened to the step that carried it. Seen 2026-10-27: three owner items sat
        # on closed steps and vanished from both views the moment the step closed.
        if task.owner_item:
            if task.job and names_the_merge(task.owner_item):
                named_by_item.add(task.job)
            if task.job and names_the_walkthrough(task.owner_item):
                pass_item_on_job.add(task.job)
            his.append(
                Waiting(
                    kind=DECISION,
                    name=belongs_to(task),
                    heading=" ".join(task.owner_item.split()),
                    note="your move",
                    action=ACTIONS[DECISION],
                    since=task.owner_item_at or task.created_at,
                    id=task.id,
                    job=job_of(task),
                    detail=(task.owner_detail or "").strip() or None,
                )
            )
        if task.open_decision and task.decision_is_open:
            his.append(
                Waiting(
                    kind=DECISION,
                    name=belongs_to(task),
                    heading=" ".join(task.open_decision.split()),
                    note=(
                        f"decision, asked by {task.agent} about "
                        f"{' '.join(task.question.split())}"
                    ),
                    action=ACTIONS[DECISION],
                    since=task.created_at,
                    id=task.id,
                    job=job_of(task),
                )
            )

    not_his: list[NotYours] = []
    notes = rereview or {}
    for job in job_list:
        if not job.is_open:
            continue
        busy = open_on_job.get(job.id, 0) > 0
        if job.has_pass and not job.has_merge_word:
            if not job.published_at:
                not_his.append(
                    NotYours(
                        heading=job.name_in_words,
                        note="passed; the front door publishes it and CI runs there",
                        since=job.pass_at or job.created_at,
                        id=job.id,
                    )
                )
            elif not busy and job.id not in named_by_item:
                reviewed = f" reviewed by {job.reviewer}" if job.reviewer else ""
                his.append(
                    Waiting(
                        kind=MERGE,
                        name=change_name(job),
                        heading=job.name_in_words,
                        note=f"passed{reviewed}; the front door merges it once you give "
                        "your word",
                        action=ACTIONS[MERGE],
                        since=job.published_at or job.created_at,
                        id=job.id,
                        job=job.id,
                        detail=_change_body(job, MERGE),
                    )
                )
            continue
        if job.has_merge_word:
            if not job.merged_at:
                not_his.append(
                    NotYours(
                        heading=job.name_in_words,
                        note="your word is recorded; the front door merges it when CI is green",
                        since=job.merge_word_at or job.created_at,
                        id=job.id,
                    )
                )
            continue
        if job.reviewer and job.review_commit and not job.review_superseded_at and not busy:
            stale = (
                "moved" if job.id in notes else ("unread" if job.id in unconfirmed else None)
            )
            if job.id in notes:
                note = (
                    f"checked at {(job.review_commit or '')[:7]} but moved to "
                    f"{notes[job.id][:7]}; the reviewer must check it again"
                )
            elif job.id in unconfirmed:
                note = (
                    f"checked at {(job.review_commit or '')[:7]}, and its current commit "
                    "could not be read"
                )
            else:
                note = (
                    f"checked by {job.reviewer} at {(job.review_commit or '')[:7]}; "
                    "waiting for your walkthrough"
                )
            seconds = elapsed_seconds(job.handed_over_at, None)
            if seconds >= HELD_QUIET_AFTER_SECONDS:
                note += " - gone quiet"
            if job.review_verdict == CHANGES_REQUESTED:
                # Not his: the writer fixes it. The board names the state plainly and
                # the change is not offered as a pass (d-0145).
                not_his.append(
                    NotYours(
                        heading=job.name_in_words,
                        note=SENT_BACK,
                        since=job.handed_over_at or job.created_at,
                        id=job.id,
                    )
                )
            elif job.review_verdict == PASSED and job.id not in pass_item_on_job:
                his.append(
                    Waiting(
                        kind=WALKTHROUGH,
                        name=change_name(job),
                        heading=job.name_in_words,
                        note=note,
                        action=ACTIONS[WALKTHROUGH],
                        since=job.handed_over_at or job.created_at,
                        id=job.id,
                        job=job.id,
                        detail=_change_body(job, WALKTHROUGH, stale=stale),
                    )
                )
            elif job.review_verdict not in (PASSED, CHANGES_REQUESTED):
                not_his.append(
                    NotYours(
                        heading=job.name_in_words,
                        note=VERDICT_MISSING,
                        since=job.handed_over_at or job.created_at,
                        id=job.id,
                    )
                )

    his.sort(key=lambda item: (item.since, item.kind, item.id))
    his = _one_name_per_change(his)
    not_his.sort(key=lambda item: (item.since, item.id))
    return his, not_his
