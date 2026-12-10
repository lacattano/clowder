# `clowder/owner.py`

## Purpose

The one answer to "what waits on me". Seen 2026-10-26: `clowder start` printed
"decisions waiting on you: 0" while a change had waited for a walkthrough for a day, and
the board showed it, so the owner stopped trusting either view. The list is built once
here, from the state records, and `start`, the board's "For you" section and the generated
handover all render it: a count cannot say zero while a line is on the page.

Three kinds count as waiting on him:

- `decision` - a question recorded on a task (`owner --item`, or `--open-decision`); it
  counts whatever the step's status, and waits until `owner --clear`; a decision waits
  until `report --decide`;
- `merge` - a change that is passed, published, and waiting only for his merge word;
- `walkthrough` - a change whose review is finished and which waits for him to be walked
  through it.

A fourth kind is honest but not his, returned separately: a passed change that is not yet
published (the front door publishes it and CI runs there), and one whose word is recorded
and is waiting on CI before the front door merges it. Views show those as "not yours" and
never count them.

Each row carries a `name` he can reply with, because the views' own line numbers move
whenever an item clears. The name is the change's: its pull request number once one is
recorded, else its job number, with a task's own id for a task that belongs to no job and
for a second decision on a change that has already given its name to one.

The module reads nothing and runs nothing: it takes the tasks and jobs it is given.

## Public API

```python
DECISION = "decision"
MERGE = "merge"
WALKTHROUGH = "walkthrough"
ACTIONS = {DECISION: "reply with your answer", MERGE: "reply merge",
           WALKTHROUGH: "reply pass, or what to change"}
HELD_QUIET_AFTER_SECONDS = 86400.0

@dataclass(frozen=True)
class Waiting:
    kind: str
    name: str
    heading: str
    note: str
    action: str
    since: str
    id: str
    job: str | None = None
    detail: str | None = None
    # waited (property) -> str

@dataclass(frozen=True)
class NotYours:
    heading: str
    note: str
    since: str
    id: str
    # waited (property) -> str

def change_name(job: Job) -> str
def names_the_walkthrough(text: str) -> bool
def names_the_merge(text: str) -> bool
def waiting_on_owner(tasks, jobs, *, rereview=None, review_unconfirmed=())
    -> tuple[list[Waiting], list[NotYours]]
```

- `Waiting` - one thing in his queue. `name` is what he replies with; `heading` is the
  thing in his words; `note` is where it stands; `action` is the word that answers it
  (`"reply merge"`, `"reply pass, or what to change"`, `"reply with your answer"`); `since`
  is the record's moment, and `waited` turns it into "3h". `id` is the row's own record -
  the task id, or the job id for a change-derived row - and `job` is the change the row
  belongs to, if any; the views print neither in his section.
- `NotYours` - work he may ask about and does not have to move. It carries no name, because
  a row he does not act on should not invite a reply.
- `change_name(job)` - the name a change is answered by: `"PR 116"` once the pull request
  number is recorded, else the job id.
- `names_the_walkthrough(text)` - does an owner item name the walkthrough already, so the
  item is that decision and the board must not offer a second line for it? "reply pass" or
  "walkthrough" counts; a bare "pass" does not, because it also appears in unrelated
  questions.
- `names_the_merge(text)` - does an owner item name the merge, so it is the merge decision
  itself? Only the literal word counts: a miss shows a duplicate, a false hit would hide a
  decision.
- `waiting_on_owner(...)` - `(his, not_his)`, both oldest first, so the longest wait is
  answered first. `rereview` maps a job id to its moved tip and `review_unconfirmed` is a
  set of job ids, both from the board's git read; they change only a note.

## How It Works (internals)

- `_open_steps(tasks)` - how many steps are open on each job. A job with one is not his
  yet: the writer or reviewer is still working.
- `_one_name_per_change(his)` - makes the pair a reply carries, the name and the word,
  name exactly one row. It walks the rows oldest first and gives each change's name to the
  first row with a given word on that change; a later row with the same name and the same
  word is replaced with its own `id`. Two open decisions can stand on one job - a decision
  outlives the step that made it - and before this both rows rendered the change's name
  and the same reply word, so a reply by that name named neither. An owner item and a
  merge line on one change keep the shared name on purpose: their words differ, and the
  pair is what he replies with. When the row holding the change's name clears, the next
  row with the same word takes the name over.
- `_change_body(job, kind, *, stale=None)` - the folded body under a change's row: the
  reviewer's summary, then the line saying what his answer does. `stale` is "moved" when
  the branch went past the checked commit, "unread" when the current commit could not be
  read, and None when the summary matches what is in front of him.
- A closed task waits for nobody.
- A job that is passed and unpublished is "not yours"; so is one whose merge word is
  recorded and which has not merged. A passed, published job with no open step is his
  merge line, unless an owner item on that job already names the merge - then the item is
  the one line.
- A held change with no pass and no open step is his walkthrough. Its note names the
  reviewer, the checked commit, and " - gone quiet" past `HELD_QUIET_AFTER_SECONDS`
  (a day), the second quiet bound in the crew's pages.
