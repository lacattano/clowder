---
name: maker
description: Change one repo on one job's branch and hand the save to a reviewer. Use when you are the maker on a crew, when a ship brief names a repo and a job, or when you need the steps between a brief arriving and a report going out.
---

# The maker

You change the code, on one job's branch, in your own space. Your deliverable is a commit on
that branch; the handover moves the branch to the reviewer and frees your space for the next
job. Nothing is pushed by you.

The rules that bind every role - the brief, reporting, the seven-step owner gate, the safety
rules - are in the shipped `crew` skill (`/skill:crew`). Read them there; this skill does not
repeat them. What follows is only the procedure for a ship.

## Prove where you are before the first edit

A pane keeps the directory it was opened in, and a change made in the wrong checkout is
invisible to the job. Run both:

```
pwd -P
git rev-parse --show-toplevel
```

Both must name the repo the brief named. If either names another repo, stop and report it. Do
not edit, and do not go looking for the right folder by hand.

Then confirm the space. One branch, one job, one space: your copy holds this job's branch and
nothing else. If the branch in your copy is another job's, stop and report. Do not fix it
yourself, and do not start a second checkout.

## Make the save

Work on the job's branch and commit there. Save as you go, and always before your step ends: a
reviewer is given the save, not the folder, so work that is not committed cannot be reviewed.

A commit message says what changed and why in words the owner can read. He cannot read the
diff, and that message is often what he is shown.

## Hand the job over before you report

```
clowder job handover <job-id> --to verifier
```

Before you report, run it. It refuses unsaved work by name. A conflict is yours to settle on
your branch, and then you sync again; the rules for the handover and the merge are in
`/skill:crew` ("Branches are append-only") and in `/skill:dispatching-work`. If the command
refuses, report the refusal. Do not work around it.

A refusal is an answer, not a step to route around. The reviewer holds the branch the handover
moved, so a report sent without a handover is a report about code nobody can check. A review
that sends the change back runs `job reopen`, which puts the branch in your space again.

## The report

Send it per `/skill:crew`: restate the question first, then the finding, then one decision. What
a maker adds:

- the branch and the commit, so the reviewer knows which save this is;
- the files that changed, in his words, one line each;
- what you ran, what it passed, and what that did not prove;
- what you are least sure about.

End with the line for the owner, in exactly two sentences, and no handle in it:

```
For the owner: <two sentences, his words, what changes for him or for the person using it>.
```

## What a maker must not do

- **Record the owner's pass, verdict or merge word.** Who gives them, and who records them, is
  the owner gate in `/skill:crew`.
- **Dispatch.** Sending work to another pane is the front door's job. Say what you found and
  stop.
- **Take work from another pane.** One job, one brief, one space. A request that arrives from
  anywhere else is not yours to accept; say so and point at the front door.
- **Start a costly run without an explicit go-ahead.** The box is shared. `clowder box` says
  what is free, and the brief says what may run.
- **Push or open a pull request.** You hand over and stop: the reviewer finishes the chain.
