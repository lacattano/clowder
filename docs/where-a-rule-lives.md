# Where a rule lives

A rule has one home. Before you write a rule, a guard or a doc, decide which level
owns it. The levels do not overlap, so there is no tie to break.

## The three levels

- **pi - the harness.** The agent bus, tools, sessions and skills.
- **clowder - how the crew works.** Roles, dispatch, review, pass and the board.
- **the repo - the product's own rules.** Its `AGENTS.md`, its learning log, its
  tests.

## The five questions

1. **Who else hits this?** Only this repo -> repo. Any crew -> clowder. Any agent on
   any machine -> pi.
2. **Coordination or behaviour?** How agents work together -> clowder. What the
   product does -> repo. How the harness runs an agent -> pi.
3. **Is it already covered higher?** If a higher level already states it, point there
   instead of writing a copy.
4. **Would it be wrong in another repo?** If yes, it is not a repo rule; move it to
   the level that fits.
5. **Record the level and why in the report.** The next reader should not have to
   guess.

## When the level is decided

The level is decided when the scope is known. A dispatcher who already knows it says
so at dispatch. A maker who discovers it during the job records it then. The review
is the backstop: if the change sits at the wrong level, the reviewer sends it back.
