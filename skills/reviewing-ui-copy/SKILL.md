---
name: reviewing-ui-copy
description: Screen read. Use when a change touches what a user reads or sees (rendered UI, CLI, docs, landing/help copy): a separate reviewer judges the real surface before any pass.
---

# The screen read

A separate reviewer does the screen read; the maker never clears their own copy. `/skill:crew`
holds the role rules. The reviewer judges only the product a person sees on screen. Code, tests,
AppTest assertions and docs screenshots are NOT a UI review.

## Render the screen

Render the real UI at default desktop width with fresh/temp data - never the owner's home folder
or data. Cover both Free and Pro states where relevant, every section/expander/tab, and
empty/zero/error states. For CLI or docs/landing copy, render the real help/menu or page. Save
screenshots and read every visible line verbatim: headings, descriptors, captions, labels,
buttons, placeholders, status, errors, tooltips/help, empty states, docs/landing copy.

Done when every surface, state and visible line is in screenshots and excerpts.

## Blocking checklist

Done when each item has a yes/no and its evidence.

1. **Plain meaning.** Every sentence is complete, concrete and tells the user something; no
   filler or meaningless sentence.
2. **Terms.** Define a term at first use; no undefined state/artefact/run/results-database/
   environment-variable/air-gapped/CLI jargon in a normal view. Raw paths/env vars appear only
   when actionable or inside an Advanced area, in plain words. Group info by user task, not
   implementation storage.
3. **No repetition.** One idea once; no two labels for one thing; no mechanical repeated
   subheading/explanation template; question every `What this changes:` label; no empty/accordion
   explainers unless needed.
4. **Truth.** Counts match the real data, including bundled examples; Free/Pro states are
   accurate with no Pro fields on Free; no false/misleading claim.
5. **Readability.** No clipping/overflow; clear order; the screen answers what this is, what I can
   do, and why.
6. **Docs screenshots/landing are UI too.** They match the product, are readable, and show
   generic data only.

## Fresh-eyes test

Read only the rendered screen. Without reading code or specs, state what each block means and
what the page is for. Any "I do not know" or "why is this here" is a finding.

Done when every block has a stated meaning or a finding.

## Artifact and hand-off

Write `<code>/_reports/t-XXXX-copy-review.md` (task id for `XXXX`). It holds screen-by-screen
verbatim excerpts, screenshot paths under `<code>/_reports/extracts/t-XXXX/`, findings tagged
BLOCKER/SHOULD-FIX/NIT with exact plain replacement, states checked, checklist result and
fresh-eyes notes.

Done when the artifact quotes every visible line, every finding has a tag and replacement, and
the reviewer has given the owner the screenshots and every BLOCKER before any pass.

No verdict pass with a BLOCKER. Never say the copy looks fine without quoting the visible copy.
A copy fix needs a fresh pass.
