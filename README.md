# clowder

**One front door for a crew of coding agents.**

You talk to one agent. It dispatches to the others, keeps the state, and brings answers back
with their question attached.

---

## The problem

Running one coding agent is easy. Running four is where it goes wrong, and not for the reason
people expect.

The agents are fine. What breaks is *you*. You become the integration layer: you carry who is
on what, which question is still unanswered, which pane you spoke to last, and which repo each
task belongs to. The moment two tasks run in parallel you are tab-juggling, and an answer
arrives forty minutes later with nothing to say which question it belongs to.

That is not a model problem. It is a bookkeeping problem, and bookkeeping should not live in
your head or in a conversation.

## What this does

You talk to one agent - a *clowder* is a group of cats, so let us call the crew that. Your
front door takes the request, works out which agent and which repo it belongs to, sends it,
records it, and reports back:

```
Re: does the site need a refund policy before the review?
    verifier | <repo> | worktree feature/refund-policy | 14s | 8.2k | $0.001
    Yes - the terms page is a placeholder with no refund window.
    Open decision: accept a 14-day policy, or wait?
```

The question comes first, so a late answer still knows what it answers. Every task runs in its
own git worktree, so parallel changes to one repo cannot collide.

### Checkouts and branches

Each agent gets a space of its own, `<repo>/.worktrees/<agent>`, which keeps its install and its
caches. A space is free (no branch on it, sitting on the base) or in use (on one job's branch).
A job is one branch, so a dependency install is paid once per agent instead of once per job.

The tool refuses a job on a dirty space, refuses to switch branches in the main checkout, and
keeps the branch when a job closes. One job is a whole chain - research, spec, change, tests,
eval, docs - with one step open at a time. A step states what it costs the box (`--cost none`,
`read`, `suite`, `install`, `browser`, `model`), and a step starts only when the machine has
that much free after the steps already running, so two cheap runs may overlap and a model leg
never does. `clowder box` prints what the machine has and what the gate would decide now.

Every agent gets a space of its own that keeps its install, so it is reused instead of rebuilt.
`clowder agents` shows what each space holds, so you can tell them apart, and it compares each
pane's MCP servers - what that session actually loaded - with what the config names now, so a
pane that started before a server was added says so instead of quietly lacking it. When a writer
has saved, hand the save to a reviewer, which checks that exact commit in its own space; if the
writer's folder is on another branch, the command says which branch it is on and the one line
that puts it back. Nothing is pushed between agents; pushing is publishing, and it happens at
the end. The tool never commits, pushes or merges for you.

Add `.worktrees/` to each repo's `.gitignore`.

Herdr does not keep pane and agent names across a machine restart. The state file keeps each
agent's name with its pane id and folder, so `clowder agents --repair` puts the names back:
it reads the live herdr panes, matches state records by pane id first and by a unique matching
folder second, renames a pane whose label is missing or differs, reports what it fixed, and
never uses a name another live pane still holds. A pane with no detected agent is left alone.
`clowder ensure` and `clowder start` run the same repair automatically first; plain
`clowder agents` stays read-only. The state file is not changed by the repair.

### Context cleanup

Long-lived Pi sessions resend their whole context on every turn, so a session that grows to
hundreds of thousands of tokens costs money every time it moves. Clowder cleans up at a
boundary, never in the middle of a task:

- A worker compacted only after the work at hand is settled: a step report or handover is
  complete, a job is merged, published or passed and handed back, the pane is idle with no open
  step, or the agent is about to pick up a new dispatch. The worktree must be clean and no step
  may be open; if any of that cannot be confirmed, the cleanup waits.
- The front door has no job boundary. Its settled exchange is the boundary: after a run settles
  and the pane is idle with no queued prompt, a large context is compacted quietly.
- Size only decides whether a boundary is worth acting on. The threshold is tunable; a small
  session is left alone.

`extensions/context.ts` is the Pi extension that runs in every pane. It reads the live context
with `ctx.getContextUsage()` and calls `ctx.compact()` from the final `agent_settled` event,
never from `agent_end`, and only while idle with no pending message. It also writes the last
reading to `<state dir>/context/<session-id>.usage.json`, which `clowder agent compact` prefers
when the extension is not there to answer; the session JSONL (last assistant usage, or an
estimate after compaction) is the fallback. A failed automatic compaction leaves the session
untouched and says so in one line. The roster and the board show the latest one-line context
notice for each agent.

`clowder agent compact NAME` does the same cleanup by hand and reports the before and after
token counts. It refuses while the pane is working, a step is open, or the worktree has
uncommitted work (the front door may keep the owner's own changes in its checkout). If the
compaction itself fails, the manual command may fall back to a fresh session, only while that
boundary still holds; it then tries to restore the pane's model and thinking level and reports
what actually landed. Pass `--no-reset` to leave the session alone instead.
`clowder agent whoami --json` is the read-only query the extension calls before it
acts; it returns the pane's agent, role, threshold and whether the boundary is safe.

Tune it in `clowder.config.toml`:

```toml
[context]
enabled = true
threshold_tokens = 250000   # workers; a boundary below this is left alone
front_door_threshold_tokens = 250000  # optional; defaults to threshold_tokens
timeout_seconds = 120        # manual compaction wait
```

Optional Pi backstop for the long-window model: Pi's own auto-compaction triggers at
`contextWindow - reserveTokens`. For `opencode-go/deepseek-v4.1-flash` (context window
1,000,000 tokens) the default reserve of 16,384 waits until about 983,600 tokens. Adding this
to `~/.pi/agent/settings.json` makes Pi compact at about 250,000 tokens too, leaving 750,000 for
the summary and the next turn:

```json
{
  "compaction": {
    "modelOverrides": {
      "opencode-go/deepseek-v4.1-flash": { "reserveTokens": 750000 }
    }
  }
}
```

This backstop is optional: clowder's boundary cleanup already acts on settled sessions, and the
Pi setting is only a second net for a session that keeps going without a safe boundary.

### The board

`clowder board --open` writes one HTML file next to the state file and opens it. Every state
change rewrites that page from inside the state write, and a browser tab re-reads it every 15
seconds only while a step is open; there is no server, no port and nothing to press. A save or a
plain `board` draws from the state file only and never asks the multiplexer; `clowder board
--live` adds the live roster once. An as-of strip names when the record changed, when the page
was drawn, when the live roster was read and when GitHub was read, or says "not checked".

It leads with the catch-up band: what waits on you (one line each, newest first, the change's
own reply name, the reply word and age - a Decision record, a held change or a merge word),
dependency pull requests (or one status line when none are open), what is running now, and what
landed since you last looked. Below that: Upcoming (summary plus the oldest few, the rest behind
a click), In Progress (compact cards: title, state, one line, age; brief, timeline and questions
behind a click) and Done for the last 24 hours as compact rows. All records holds filters, older
done, full changed history, agents and answers; the audit-like history (front-door warnings,
dropped queue items, model rollup, full older done) is written beside it as
`board-history.html`. Unknown is said as "unknown", never "fine". Opening the page does not
record a look: the front door's catchup or `board --looked` does.

While a step is open, `clowder board --watch` starts a small keeper process that redraws the page
live every `--interval` seconds (default 30), so worker status stays current without a server or
port; the GitHub stamp keeps its true cache read time, because a keeper draw never fetches it. Its files sit beside the state file: `board-keeper.pid`,
`board-keeper.log`, `board-keeper.lock` and `board-keeper.stop`. A second watch refuses to start
while one is held; `clowder board --stop` asks it to stop cleanly; it stops by itself when no step
is open; a crashed keeper's pid file is cleaned on the next run. The keeper redraws only while a
step is open and waits between redraws, so it does not churn; it never records a look.

## What this is not

- **Not a new agent runtime.** The agents are [Pi](https://github.com/earendil-works/pi)
  sessions. You keep Pi's tools, skills, context files and model switching.
- **Not a new terminal.** It drives the terminal multiplexer you already use, addressing panes
  by name. [herdr](https://herdr.dev) is the current target.
- **Not an agent framework.** LangGraph, CrewAI and AutoGen orchestrate LLM calls inside one
  process, so an "agent" becomes an LLM loop you wrote. You lose your harness. Those tools
  replace the agent; this wraps it.
- **Not a reimplementation of [Firstmate](https://github.com/kunchenguid/firstmate).** That is
  an excellent project and the clearest statement of the one-liaison idea, and it is where the
  thinking here started. It supports eight harnesses on macOS and Linux. This is Pi, on
  Windows, and small.

## Status

**Steps 1 to 4 are built: the CLI, the dispatching-work skill, spaces and jobs, and the board.** 1312
tests, no dependencies. `/calm` is not built yet. The design, the decisions and the reasoning are
in [DESIGN.md](DESIGN.md).

### Use it

Needs Python 3.15. Nothing to install:

```
py -3.15 -m clowder --help
py -3.15 -m clowder config          # what the tool resolved
py -3.15 -m clowder agents          # the live roster, from the multiplexer
py -3.15 -m clowder ensure myrepo --role verifier   # or make one there
py -3.15 -m clowder job open myrepo --label refund --role maker
py -3.15 -m clowder job handover j-0001 --to verifier
py -3.15 -m clowder job list
py -3.15 -m clowder job close j-0001
py -3.15 -m clowder tasks           # what is queued, underway, unanswered
py -3.15 -m clowder board --open    # the page: what is waiting on you
py -3.15 -m clowder board --watch   # live keeper while a step is open; --stop to stop it
py -3.15 -m clowder dispatch myrepo-maker myrepo "ship: add the refund page" --job j-0001
py -3.15 -m clowder report t-0001
py -3.15 -m clowder agent compact myrepo-maker  # compact one idle agent now
```

Copy [clowder.example.toml](clowder.example.toml) to `~/.clowder/clowder.config.toml` first,
and set the workspace root. The tool ships no repo name, no path and no agent name.

Tests, also nothing to install:

```
py -3.15 -m unittest discover -s tests -t .
```

### Developing clowder

One command runs every gate, locally and in CI, so the list cannot drift between what you run
and what the robot runs:

```
py -3.15 scripts/check.py          # every gate
py -3.15 scripts/check.py --list   # what they are
```

The gates are **smoke** (the CLI runs with no multiplexer), **lint** (`ruff check`), **format**
(`ruff format --check`), **type** (`mypy clowder`) and **tests** (the whole suite). `ruff` and
`mypy` are fetched with `uvx`, so nothing needs installing first. Both are pinned to exact
versions in `scripts/check.py`, so the formatter and the type checker are the same on a
developer's machine and on the runner; bumping a pin means running the gate and committing what
it then asks for, in the same commit.

The flow for a change: run the gates, commit, push to `main`. CI runs the same five gates as
separate checks (`.github/workflows/ci.yml`), so a red one names itself. The tool never commits,
pushes or merges anything on your behalf - delivery is `local-only`, and the merge is yours.

### The dispatching-work skill

[`skills/dispatching-work/SKILL.md`](skills/dispatching-work/SKILL.md) tells one agent how to act
as the front door: when to dispatch, how to write a brief, and how to report an answer back. Install it
as a Pi package, pointing at the **repo root**:

```
cd C:\path\to\clowder
pi install .
```

Then `/reload` in any open Pi session. The trait to avoid: `pi install ./clowder` from inside the
repo resolves to the Python package, not the repo, and that folder holds no `package.json` and no
skills. Pi accepts it silently and loads nothing. The repo root is the folder holding
`package.json` and `skills/`.

The reviewer's skills are in `skills/reviewing-changes/` (the senior check, the finish chain and
the walkthrough) and `skills/reviewing-ui-copy/` (the required screen-and-copy review for any
change touching user-visible text, layout, UI states, CLI menu copy, public docs screenshots, or
landing/help copy). A separate reviewer runs the UI copy review, and the `t-XXXX-copy-review.md`
artifact carries the screenshots, findings and checklist result.

## Licence

MIT. See [LICENSE](LICENSE).
