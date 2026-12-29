---
name: reviewing-ui-copy
description: Review new or changed user-facing copy and screens - rendered UI, CLI menus, public docs screenshots and landing or help copy - as a separate reviewer. Use when a change touches user-visible text, layout, UI states, CLI menu copy, public docs screenshots, or landing/help copy, and before any pass on that change.
---

# The UI copy review

A screen can pass every code test and still say the wrong thing to a person. This skill is the
gate for any change that touches user-visible text, layout, UI states, CLI menu copy, public
docs screenshots, or landing/help copy. The shared rules for every role are in `/skill:crew`.

## Who reviews

**The maker never clears their own copy.** A separate reviewer does the screen read. The maker
may supply a launch command and test data, but cannot sign off the copy.

## What is and is not a review

Code, tests, AppTest assertions and docs screenshots are **NOT** a UI review. They cannot see
what a person sees or whether the words make sense.

The reviewer renders the real UI at default desktop width with fresh/temp data - never the
owner's home folder or data - and:

- sees both Free and Pro states where relevant;
- opens every section/expander/tab;
- checks empty/zero/error states;
- saves screenshots and reads every visible line verbatim: headings, descriptors, captions,
  labels, buttons, placeholders, status, errors, tooltips/help, empty states, and docs/landing
  copy.

For a CLI menu change, render its real help and menu output. For docs or landing copy, inspect
the rendered page and its screenshots.

## Blocking checklist

Every item is blocking; no item may be waived because the change is small.

1. **Plain meaning.** Every sentence is complete and concrete, and tells the user something.
   No filler, no meaningless sentence.
2. **Terms.** Define a term at first use. No undefined state/artefact/run/results-database/
   environment-variable/air-gapped/CLI jargon in a normal view. Raw paths/env vars appear only
   when actionable or inside an Advanced area, and still in plain words. Group info by user
   task, not implementation storage.
3. **No repetition.** One idea once. No two labels for one thing. No mechanical repeated
   subheading/explanation template. Question every `What this changes:` label. No
   empty/accordion explainers unless needed.
4. **Truth.** Counts match the real data, including bundled examples. Free and Pro states are
   accurate, with no Pro fields on Free. No false/misleading claim.
5. **Readability.** No clipping/overflow. Clear order. The screen answers what this is, what
   I can do, and why.
6. **Docs screenshots/landing are UI too.** They match the product, are readable, and show
   generic data only.

## Fresh-eyes test

Read only the rendered screen. Without reading code or specs, write what the page is for and
what each block means. Any "I do not know" or "why is this here" is a finding.

## Output artifact

Write `<code>/_reports/t-XXXX-copy-review.md` (the task id in place of `XXXX`). It holds:

- screen-by-screen verbatim excerpts of the visible copy;
- screenshot paths, saved under `<code>/_reports/extracts/t-XXXX/`;
- findings tagged BLOCKER/SHOULD-FIX/NIT, each with the exact plain replacement;
- the states checked (Free/Pro, empty/zero/error, sections/expanders/tabs);
- the checklist result for all six items and the fresh-eyes notes.

No verdict pass with a BLOCKER. Never say the copy looks fine without quoting the
visible copy. The reviewer gives the screenshots and every BLOCKER to the owner before any pass.
A copy fix needs a fresh pass.
