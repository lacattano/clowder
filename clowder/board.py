"""The board: a generated HTML page of what is happening.

A file, not a panel. It survives a fresh context, it holds far more than a
terminal can, and it needs no server and no network.

Everything here is a pure function of what it is handed, so it can be tested
without a browser and rendered without a multiplexer running. The filterable
columns are declared once, in FILTERABLE_FIELDS, and both the controls and the
rows' data come from that list.

THE ORDER RULES. The page is read top to bottom, so the order of each list is a
decision, not an accident. Each section states its own rule in its docstring; this
is the whole set, so no section can drift without the others being checked:

    Waiting on you    newest first - the question he has just been asked is the one
                      he is looking for. Each line names the change it is about, so
                      his reply survives the order changing under him.
    Dependency PRs   oldest first - the red dependency bump that has waited longest
                      is the one most likely to be missed.
    Running now       newest first - the step that just started is the one he wants
                      to know about.
    Queued            oldest first - the item that has waited longest is the one the
                      front door should send next, so it is at the top.
    Finished today    newest first - the most recent finish is the interesting one.
    History, older    newest first.
    What landed       newest first.

A moment can repeat: a command writes two records inside one second. String and
stable sorts then fall back to the store's order, which is oldest first - that is
how the same second was once numbered backwards against the heading. Every list
that is ordered by a moment breaks a tie on the record id, descending for newest
first, because an id is minted when the work arrives. `_newest_first` holds that
rule in one place.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from pathlib import Path

from . import catchup as catchup_mod
from . import owner as owner_mod
from .box import COST_NONE, cost_of
from .defects import Defect, short_date
from .dependencies import DependencyReport
from .report import format_cost, format_tokens
from .state import (
    FAILED,
    OWNER_GATE_WORDS,
    REPORTED,
    Decision,
    Job,
    Queued,
    Task,
    step_in_flight,
)
from .timeutil import elapsed_seconds, human_age, human_duration, to_epoch

# An open step that has recorded nothing for this long is worth a flag when the roster
# was not read live. Sixty minutes: this crew's steps run 10 to 40 minutes routinely
# (2026-10-26: 5, 7, 20, 38, 57 and 73 minutes; the review step itself took 35), so a
# two-minute flag fired on every healthy step and was a flag nobody would read by the
# second day. It sits above any healthy step and below the 24-hour held-change figure
# below, which is the other quiet bound in this file.
QUIET_AFTER_SECONDS = 3600.0

TITLE = "clowder board"

# The section he reads to catch up on landed work. Its name is the one the front-door
# skill uses, and both take it from here so they cannot drift.
CHANGED_HEADING = "What landed since you last looked"

# The page's draw stamp and the newest record moment it was drawn from, both in the
# head so the next draw can read them back. A page on disk has no server, so this is
# the only way a redraw can tell whether anything moved while the page it replaces was
# in his browser. The comparison is record with record: a command that writes and draws
# inside one second leaves two equal draw and record stamps, and comparing those would
# report a change that did not happen (the same-second false alarm, j-0266).
DRAWN_META = "clowder-drawn"
RECORD_META = "clowder-record"
# When the live roster was read for this page, or empty when the page came from the
# state record alone. The keeper reads this to tell a live page from a state-only one.
LIVE_META = "clowder-live"

# A readable line saying what a look is: recorded by the front door's catchup or board
# --looked, not by a browser open (a file on disk cannot see one).
LOOK_RULE = (
    "A look is marked by the front door's catchup or `board --looked`; "
    "opening a file on disk is not seen."
)

# The reload is only for work in flight. An open tab re-reads the file every 15s while
# a step runs, and on return from a hidden tab; idle, it does not spin on a huge file.
REFRESH_SECONDS = 15

# How many items the page shows at their full length before folding the rest.
OLDER_DONE_CAP = 50
UPCOMING_FACE = 3

# The separate history file beside the default board: full older done, dropped items,
# the front door's warnings and the model rollup live there, not in the default DOM.
HISTORY_NAME = "board-history.html"

# The detail key prefix for the card's single disclosure.
DETAIL_ATTR = "data-detail-key"
DETAIL_OPEN_KEY = "clowder-open-details"
FILTER_OPEN_KEY = "clowder-filters"
# How many landed changes the "Changed" section prints. His complaint was a wall of
# text, and the first draw of an old record can hold months of merges; the newest few
# are what he can act on, and the count is named so the cut is never hidden.
CHANGED_CAP = 12

# The window the page calls "finished": everything newer than this is on the page, and
# everything older is behind the history toggle. One day, because that is the span he
# can act on - an old step is history, not work.
RECENT_HOURS = 24.0

# How long a page may sit without the record changing before the "last updated" line
# says so in a warning colour. The page is rewritten by every state change, so an age
# beyond this is a fact about the record: nothing has happened, and the page is as
# current as the record. It is not silently fresh.
STALE_MINUTES = 10

STYLE = """
:root {
  --ink: #1c1c20; --muted: #5f5f69; --line: #e4e4e9; --bg: #f6f6f7;
  --card: #ffffff; --ink-soft: #f0f0f2;
  --wait: #8a5300; --wait-bg: #fff7e8; --wait-line: #e3b56b;
  --live: #1f6f43; --live-bg: #eef7f1;
  --bad: #b3261e; --bad-bg: #fdeeee;
  --focus: #2f5fd0;
}
@media (prefers-color-scheme: dark) {
  :root {
    --ink: #ececf1; --muted: #a2a2ad; --line: #2e2e36; --bg: #121215;
    --card: #1a1a1f; --ink-soft: #222228;
    --wait: #e7b969; --wait-bg: #2a2316; --wait-line: #7a5a24;
    --live: #7fc39b; --live-bg: #17261e;
    --bad: #f28b82; --bad-bg: #2c1918;
    --focus: #8fb0ff;
  }
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  margin: 0; padding: 1.5rem 1.25rem 4rem; background: var(--bg); color: var(--ink);
  font: 15px/1.55 "Segoe UI", system-ui, -apple-system, sans-serif;
}
main { max-width: 1080px; margin: 0 auto; }
h1 { font-size: 1.25rem; font-weight: 700; letter-spacing: -.01em; margin: 0; }
h2 {
  font-size: .8rem; font-weight: 650; margin: 0 0 .75rem; text-transform: uppercase;
  letter-spacing: .08em; color: var(--muted);
}
a { color: inherit; }
a:focus-visible, summary:focus-visible, select:focus-visible, input:focus-visible {
  outline: 2px solid var(--focus); outline-offset: 2px;
}
code, .id { font-family: Consolas, "Cascadia Mono", monospace; font-size: .82em; }
.asof {
  display: flex; flex-wrap: wrap; gap: .35rem 1.25rem; margin: 0 0 .35rem; padding: 0;
  list-style: none; font-size: .78rem; color: var(--muted);
}
.asof b { font-weight: 600; color: var(--ink); }
.asof .missing { color: var(--muted); font-style: italic; }
#changed h2 { color: var(--live); }
.meta { color: var(--muted); margin: 0 0 .35rem; font-size: .78rem; }
.meta:last-of-type { margin-bottom: 1rem; }
.moved { color: var(--wait); font-weight: 600; }
#updated.stale { color: var(--wait); }
.why { display: block; color: var(--muted); font-size: .82rem; }
.statusline { margin: 0 0 1rem; font-size: .82rem; color: var(--muted); }
.statusline .bad { color: var(--bad); }
section {
  background: var(--card); border: 1px solid var(--line); border-radius: 10px;
  padding: 1.1rem 1.15rem; margin: 0 0 1rem;
}
section.needs { background: var(--wait-bg); border-color: var(--wait-line); }
section.needs h2 { color: var(--wait); }
.count { color: var(--muted); font-weight: 500; margin-left: .25rem; }
table { width: 100%; border-collapse: collapse; }
th, td {
  text-align: left; padding: .45rem .5rem; border-bottom: 1px solid var(--line);
  vertical-align: top;
}
th {
  color: var(--muted); font-weight: 600; font-size: .72rem; text-transform: uppercase;
  letter-spacing: .06em;
}
tbody tr:last-child td { border-bottom: 0; }
.pill {
  display: inline-block; font-size: .78rem; color: var(--muted); white-space: nowrap;
}
.pill.state { font-weight: 600; color: var(--ink); }
.pill.bad { color: var(--bad); }
.pill.sev-blocker { color: var(--bad); font-weight: 600; }
.pill.sev-high { color: var(--wait); font-weight: 600; }
.pill.sev-normal, .pill.sev-low, .pill.phase-pre-launch, .pill.phase-post-launch {
  color: var(--muted);
}
.nothing { color: var(--muted); margin: 0; }
.owner-title { font-weight: 600; overflow-wrap: anywhere; }
.owner-name { font-weight: 600; white-space: nowrap; }
.owner-detail {
  white-space: pre-wrap; overflow-wrap: anywhere; margin: .35rem 0 0;
  color: var(--ink); font-size: .9rem;
}
.type {
  display: inline-block; margin-left: .35rem; color: var(--wait); font-weight: 600;
  font-size: .8rem;
}
.age { color: var(--muted); font-size: .78rem; margin-left: .35rem; }
ul { margin: 0; padding-left: 1.1rem; }
li { margin: .3rem 0; }
footer { color: var(--muted); font-size: .76rem; margin-top: 1.5rem; overflow-wrap: anywhere; }
details > summary { cursor: pointer; }
details.history { margin: 0 0 1rem; }
details.history > summary {
  cursor: pointer; color: var(--muted); padding: .55rem .85rem; margin: 0 0 1rem;
  border: 1px solid var(--line); border-radius: 8px; background: var(--card);
  font-size: .85rem;
}
details.history[open] > summary { margin-bottom: 1rem; }
section.needs li { margin: .45rem 0; }
.controls { display: flex; flex-wrap: wrap; gap: .65rem 1rem; align-items: center; }
.controls label { display: flex; gap: .3rem; align-items: baseline; font-size: .78rem; }
.controls label span { color: var(--muted); }
.controls select, .controls input {
  font: inherit; font-size: .8rem; padding: .2rem .35rem;
  border: 1px solid var(--line); border-radius: 6px;
  background: var(--bg); color: var(--ink);
}
.empty { color: var(--muted); margin: .6rem 0 0; }
details.more { margin: .3rem 0 0; }
details.more > summary { color: var(--muted); font-size: .82rem; }
details.more[open] > summary { color: var(--ink); }
details.more .full { margin-top: .25rem; }
.kanban { display: block; }
.column { margin: 0 0 1rem; }
.colhead {
  font-size: .8rem; font-weight: 650; text-transform: uppercase; letter-spacing: .08em;
  color: var(--muted);
}
.cards { border-collapse: separate; border-spacing: 0; }
.cards td.card-cell { padding: 0; border: 0; }
.card {
  background: var(--card); border: 1px solid var(--line); border-radius: 8px;
  padding: .7rem .85rem; margin: 0 0 .55rem;
}
.card-face {
  display: flex; flex-wrap: wrap; gap: .25rem .6rem; align-items: baseline;
  justify-content: space-between;
}
.card-title { font-weight: 650; font-size: 1rem; line-height: 1.35; overflow-wrap: anywhere; }
.card-line {
  display: flex; flex-wrap: wrap; gap: .35rem; align-items: baseline; margin-top: .1rem;
}
.card-one { margin: .3rem 0 0; color: var(--ink); font-size: .92rem; overflow-wrap: anywhere; }
.card-detail { margin-top: .45rem; }
.card-detail > summary { color: var(--muted); font-size: .8rem; }
.card-detail-body { margin-top: .45rem; }
.card-meta { display: flex; flex-wrap: wrap; gap: .4rem; margin-bottom: .35rem; }
.summary { color: var(--muted); font-size: .85rem; margin: 0 0 .5rem; }
.done-row {
  display: flex; flex-wrap: wrap; gap: .35rem .6rem; align-items: baseline;
  padding: .45rem .1rem; border-bottom: 1px solid var(--line);
}
tr:last-child .done-row { border-bottom: 0; }
.done-title { font-weight: 600; overflow-wrap: anywhere; }
.dep-line { margin: 0; }
.card-brief, .timeline, .questions { margin-top: .45rem; }
.brief-question, .step-question { margin: .2rem 0; overflow-wrap: anywhere; }
.brief-meta, .step-meta, .q-refs { color: var(--muted); font-size: .78rem; }
.timeline { list-style: none; padding: 0; margin: .5rem 0 0; }
.timeline-step { border-top: 1px solid var(--line); padding: .4rem 0; }
.step-head { display: flex; flex-wrap: wrap; gap: .35rem; align-items: baseline; }
.step-answer {
  margin-top: .3rem; padding: .4rem .5rem; background: var(--ink-soft); border-radius: 6px;
}
.step-answer .label, .questions-head {
  font-weight: 650; font-size: .72rem; color: var(--muted); text-transform: uppercase;
  letter-spacing: .06em;
}
.answer-text { margin-top: .15rem; overflow-wrap: anywhere; }
.questions { border-top: 1px solid var(--wait-line); padding-top: .45rem; }
.question {
  margin: .4rem 0; padding: .45rem .5rem; border: 1px solid var(--line); border-radius: 6px;
}
.question.answered { background: var(--ink-soft); }
.q-line { overflow-wrap: anywhere; }
.q-answer { margin-top: .2rem; font-weight: 600; }
.q-source, .card-brief-full { margin-top: .25rem; }
.older-done > summary { cursor: pointer; color: var(--muted); }
"""

# The attribute an owner row is keyed by, and the sessionStorage key its open state is
# kept under. The script and the markup must name the same two strings - a rename on one
# side alone is a silent loss of the open state - so they live here and the page test
# holds the script to them.
OWNER_ROW_ATTR = "data-owner-row"
OWNER_OPEN_KEY = "clowder-open-owner-rows"

# Client-side filtering over the data already on the page: no server, no store, no query
# engine. Each filter reads `data-<name>` off a row, using the column names in
# FILTERABLE_FIELDS; an age is computed from the row's `created` timestamp rather than
# stored anywhere.
FILTER_SCRIPT = """
(function () {
  // The page is one file on disk, rewritten by a state change; no server, no network.
  // A tab reloads only while a step is running (the meta refresh in the head), or when
  // it comes back from a hidden tab. This keeps the place he was reading, his filters,
  // and every opened detail (owner rows and ordinary disclosures) across that reload.
  var place = 'clowder-scroll';
  try {
    var saved = window.sessionStorage.getItem(place);
    if (saved !== null && !window.location.hash) { window.scrollTo(0, Number(saved)); }
  } catch (err) { /* private mode: the page still works, it just loses the place */ }
  window.addEventListener('pagehide', function () {
    try { window.sessionStorage.setItem(place, String(window.scrollY)); } catch (err) {}
  });

  // An owner row he opened stays open across the reload (d-0236). The file is rewritten
  // by every state change and the browser re-reads it, which used to close the detail
  // while he was reading it. Each row is remembered by its own key - the change's name
  // and the row's kind - never by its place in the list: the list renumbers, and a row
  // can leave it, so a position would open whatever came next.
  var ownerRowsPlace = 'clowder-open-owner-rows';
  var openOwnerRows = {};
  try {
    var remembered = JSON.parse(window.sessionStorage.getItem(ownerRowsPlace) || '[]');
    for (var r = 0; r < remembered.length; r++) { openOwnerRows[remembered[r]] = true; }
  } catch (err) { openOwnerRows = {}; }
  function rememberOwnerRows() {
    try {
      window.sessionStorage.setItem(ownerRowsPlace, JSON.stringify(Object.keys(openOwnerRows)));
    } catch (err) {}
  }
  var ownerDetails = document.querySelectorAll('details[data-owner-row]');
  for (var o = 0; o < ownerDetails.length; o++) {
    var row = ownerDetails[o];
    if (openOwnerRows[row.getAttribute('data-owner-row')]) { row.open = true; }
    row.addEventListener('toggle', function () {
      var key = this.getAttribute('data-owner-row');
      if (this.open) { openOwnerRows[key] = true; } else { delete openOwnerRows[key]; }
      rememberOwnerRows();
    });
  }

  // Every other disclosure also keeps its open state: a card's details, a brief,
  // a timeline answer. A detail with no explicit key gets one from the record it sits
  // in (card, question, step or section), its summary, and its ordinal under that same
  // label - never its absolute place on the page.
  var detailsPlace = 'clowder-open-details';
  var openDetails = {};
  try {
    var kept = JSON.parse(window.sessionStorage.getItem(detailsPlace) || '[]');
    for (var k = 0; k < kept.length; k++) { openDetails[kept[k]] = true; }
  } catch (err) { openDetails = {}; }
  function rememberDetails() {
    try {
      window.sessionStorage.setItem(detailsPlace, JSON.stringify(Object.keys(openDetails)));
    } catch (err) {}
  }
  function summaryText(el) {
    for (var s = 0; s < el.children.length; s++) {
      if (el.children[s].tagName === 'SUMMARY') { return el.children[s].textContent.trim(); }
    }
    return '';
  }
  function identityOf(el) {
    var p = el;
    while (p && p !== document.body) {
      if (p.getAttribute) {
        var own = p.getAttribute('data-card') || p.getAttribute('data-question') ||
          p.getAttribute('data-step');
        if (own) { return own; }
      }
      if (p.id) { return p.id; }
      p = p.parentElement;
    }
    return 'page';
  }
  function detailKey(el) {
    var own = el.getAttribute('data-detail-key');
    if (own) { return own; }
    return identityOf(el) + ':' + summaryText(el);
  }
  var allDetails = document.querySelectorAll('details');
  var seenDetail = {};
  for (var d = 0; d < allDetails.length; d++) {
    var detail = allDetails[d];
    var key = detailKey(detail);
    if (!detail.hasAttribute('data-detail-key')) {
      var n = seenDetail[key] || 0;
      seenDetail[key] = n + 1;
      if (n > 0) { key = key + '#' + n; }
      detail.setAttribute('data-detail-key', key);
    }
    if (openDetails[key]) { detail.open = true; }
    detail.addEventListener('toggle', function () {
      var one = this.getAttribute('data-detail-key');
      if (this.open) { openDetails[one] = true; } else { delete openDetails[one]; }
      rememberDetails();
    });
  }

  // A page older than a few minutes says so, and says what each source was: the record
  // has not changed, and the live roster and GitHub are only as fresh as the read times
  // printed above. It never claims the whole page matches the newest record.
  var updated = document.getElementById('updated');
  if (updated) {
    var drawn = Date.parse(updated.getAttribute('data-drawn'));
    var staleAfter = Number(updated.getAttribute('data-stale') || '10');
    if (!isNaN(drawn)) {
      var minutes = Math.floor((Date.now() - drawn) / 60000);
      var age = document.createElement('span');
      age.className = 'age';
      var unit = minutes === 1 ? ' minute' : ' minutes';
      age.textContent = minutes < 1 ? ' just now' : ' (' + minutes + unit + ' ago)';
      updated.appendChild(age);
      if (minutes >= staleAfter) {
        updated.classList.add('stale');
        var why = document.createElement('span');
        why.className = 'why';
        why.textContent = 'No state record has changed in ' + minutes +
          ' minutes. The live roster and GitHub are only as fresh as their read times ' +
          'above; reload if you expected work.';
        updated.appendChild(why);
      }
    }
  }

  // A tab that was hidden refreshes when it comes back: that is when an old copy
  // would be read. While a step runs the meta refresh already does it every 15s.
  var wasHidden = false;
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) { wasHidden = true; }
    else if (wasHidden) { wasHidden = false; window.location.reload(); }
  });

  var bar = document.querySelector('[data-filters]');
  if (!bar) { return; }
  var bodies = document.querySelectorAll('tbody[data-rows]');
  var controls = bar.querySelectorAll('[data-filter]');
  var sort = bar.querySelector('[data-sort]');
  var filtersPlace = 'clowder-filters';

  // A filter he set is his, not the timer's: keep it across the reload too.
  try {
    var keptFilters = JSON.parse(window.sessionStorage.getItem(filtersPlace) || '{}');
    for (var fc = 0; fc < controls.length; fc++) {
      var name = controls[fc].getAttribute('data-filter');
      if (Object.prototype.hasOwnProperty.call(keptFilters, name)) {
        controls[fc].value = keptFilters[name];
      }
    }
    if (sort && Object.prototype.hasOwnProperty.call(keptFilters, 'sort')) {
      sort.value = keptFilters['sort'];
    }
  } catch (err) { /* private mode */ }
  function saveFilters() {
    try {
      var values = {};
      for (var fi = 0; fi < controls.length; fi++) {
        values[controls[fi].getAttribute('data-filter')] = controls[fi].value || '';
      }
      if (sort) { values['sort'] = sort.value || ''; }
      window.sessionStorage.setItem(filtersPlace, JSON.stringify(values));
    } catch (err) {}
  }

  function cell(row, name) {
    return (row.getAttribute('data-' + name) || '').toLowerCase();
  }
  function keep(row) {
    for (var i = 0; i < controls.length; i++) {
      var name = controls[i].getAttribute('data-filter');
      var wanted = (controls[i].value || '').toLowerCase();
      if (!wanted) { continue; }
      var have = cell(row, name);
      if (name === 'age') {
        if (Number(have) < Number(wanted)) { return false; }
      } else if (have !== wanted) {
        return false;
      }
    }
    return true;
  }

  function filtering() {
    for (var i = 0; i < controls.length; i++) {
      if ((controls[i].value || '').toLowerCase()) { return true; }
    }
    return false;
  }
  function newestFirst(body) {
    var wanted = body.getAttribute('data-order');
    if (wanted) { return wanted === 'newest'; }
    return sort && sort.value === 'newest';
  }
  function capOf(body) {
    var value = Number(body.getAttribute('data-cap') || '0');
    return value > 0 ? value : 0;
  }

  function apply() {
    // A filter is never capped: it reaches every card, including the rest of Done.
    var narrowed = filtering();
    for (var b = 0; b < bodies.length; b++) {
      var body = bodies[b];
      var flip = newestFirst(body);
      var rows = body.querySelectorAll('tr');
      var ordered = [];
      for (var k = 0; k < rows.length; k++) { ordered.push(rows[k]); }
      ordered.sort(function (a, b) {
        var one = Date.parse(cell(a, 'created')) || 0;
        var two = Date.parse(cell(b, 'created')) || 0;
        if (one === two) { return 0; }
        return (one < two ? -1 : 1) * (flip ? -1 : 1);
      });
      var cap = narrowed ? 0 : capOf(body);
      var matched = 0;
      for (var j = 0; j < ordered.length; j++) {
        var row = ordered[j];
        var on = keep(row);
        var show = on && (cap === 0 || matched < cap);
        row.hidden = !show;
        if (on) { matched++; }
      }
      for (var m = 0; m < ordered.length; m++) { body.appendChild(ordered[m]); }
      var empty = document.querySelector('[data-empty][data-for="' + body.id + '"]');
      if (empty) { empty.hidden = matched !== 0; }
    }
  }

  for (var c = 0; c < controls.length; c++) { controls[c].addEventListener('change', apply); }
  if (sort) { sort.addEventListener('change', apply); }
  for (var cc = 0; cc < controls.length; cc++) {
    controls[cc].addEventListener('change', saveFilters);
  }
  if (sort) { sort.addEventListener('change', saveFilters); }
  apply();
})();
"""


@dataclass(frozen=True)
class BoardAgent:
    """One live agent or unlabelled pane, as the board shows it."""

    name: str | None
    pane_id: str | None = None
    status: str | None = None
    space: str | None = None
    branch: str | None = None
    commit: str | None = None
    # None means the state file does not say: the roster was not read live. The page
    # shows "-", never a guess.
    saved: bool | None = None
    main_checkout: bool = False
    detached: bool = False
    # One plain line about the last context cleanup for this agent, or None.
    context: str | None = None

    @property
    def space_label(self) -> str:
        if not self.space:
            return "(unreported)"
        return self.space

    @property
    def place_label(self) -> str:
        if not self.space:
            return "unknown"
        if self.main_checkout:
            return "the main checkout"
        if self.branch:
            return f"{self.branch} @ {self.commit or 'no commit'}"
        if self.detached:
            return f"free, on {self.commit or 'no commit'}"
        return f"{self.branch or 'free'} @ {self.commit or 'no commit'}"


@dataclass(frozen=True)
class FilterField:
    """One filterable column of the board.

    The name is what a filter control uses and what a row carries as `data-<name>`.
    The control says what kind of input it wants. Every value is read from a field the
    record already holds; nothing here is derived state kept for filtering. The two date
    columns are the sort and age keys, and take no control: the page computes an age from
    `created` rather than being handed one.
    """

    name: str
    label: str
    control: str  # "text", "choice", "bool", or "date"
    values: tuple[str, ...] = ()  # the choices for a "choice" or "bool" control
    note: str = ""


# The column set, declared once. Both the filter controls and every row's data attributes
# are generated from this list, so a filter cannot name a field the rows do not carry, and
# a column is never typed twice. When the store moves to SQL this list is the column set.
FILTERABLE_FIELDS: tuple[FilterField, ...] = (
    FilterField("repo", "repo", "text", note="the record's repo"),
    FilterField(
        "title",
        "title",
        "text",
        note="the change in the owner's words, title or label",
    ),
    FilterField(
        "state",
        "state",
        "choice",
        # Every word a row can carry, job or step, so the control can reach each
        # one. A value a row produces but the control cannot name is a filter
        # that silently matches nothing - the defect this list exists to stop.
        (
            "in progress",
            "failed",
            "waiting on a walkthrough",
            "under review",
            "needs re-review",
            "review unconfirmed",
            "changes requested",
            "review verdict not recorded",
            "passed",
            "waiting on your merge word",
            "merged",
            "closed",
            "answered",
            "abandoned, no answer came",
            "closed, no answer came",
        ),
        "derived from the pass and merge word the owner gave, never stored",
    ),
    FilterField("kind", "kind", "choice", ("scout", "ship"), "the record's shape"),
    FilterField("status", "status", "choice", (), "the record's status"),
    FilterField("agent", "agent", "choice", (), "the record's agent"),
    FilterField("job", "job", "text", note="the task's job, or a job's own id"),
    FilterField(
        "waiting-on-you",
        "waiting on you",
        "bool",
        ("yes", "no"),
        "a task with an owner item, or a job with no pass or no merge word",
    ),
    FilterField(
        "blocked",
        "blocked",
        "bool",
        ("yes", "no"),
        "blocked_by - the field is not recorded yet, so this reads empty until it lands",
    ),
    FilterField(
        "severity",
        "severity",
        "choice",
        ("blocker", "high", "normal", "low"),
        "the sev: label on a queued item or job; empty when none is set",
    ),
    FilterField(
        "phase",
        "phase",
        "choice",
        ("pre-launch", "post-launch"),
        "the phase: label on a queued item or job; empty when none is set",
    ),
    FilterField("created", "created", "date", (), "created_at, ISO-8601"),
    FilterField("updated", "updated", "date", (), "the newest recorded timestamp, ISO-8601"),
    FilterField(
        "age",
        "older than",
        "age",
        (),
        "seconds since created, computed at render time from that recorded field",
    ),
)

# The queue-triage work (t-0327) adds a `verdict` to queued items and a `blocked_by` to jobs.
# When those fields are recorded, add them here and as one column each - nothing else moves:
#
#     FilterField("verdict", "verdict", "choice", ("do", "skip", "done")),
#     FilterField("blocked", "blocked", "choice", (), "the record's blocked_by"),
#
# The `blocked` column is already above, waiting on its field.

# The two reserved label families. A label is `<family>:<value>`; the board colours
# it by family and exposes the value as its own filter column (severity, phase). One
# list, so a new family is one entry here and one column above.
LABEL_FAMILIES: dict[str, tuple[str, ...]] = {
    "sev": ("blocker", "high", "normal", "low"),
    "phase": ("pre-launch", "post-launch"),
}


def label_value(labels: Sequence[str] | None, family: str) -> str:
    """The value of a `family:` label, or empty when the record carries none."""
    prefix = f"{family}:"
    for label in labels or ():
        text = str(label)
        if text.startswith(prefix):
            return text[len(prefix) :]
    return ""


@dataclass
class BoardData:
    """Everything the page is drawn from."""

    tasks: list[Task] = field(default_factory=list)
    jobs: list[Job] = field(default_factory=list)
    queued: list[Queued] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    agents: list[BoardAgent] = field(default_factory=list)
    state_path: str = ""
    # `generated_at` is the local stamp a person reads, and the page's own age for the
    # footer. It is not the reference point for the catch-up: a draw is not a look.
    generated_at: str = ""
    # The same moment at whole seconds (ISO), written into the head so the next draw can
    # read it back and say what moved since this page. `generated_at` is for reading.
    drawn_at: str = ""
    # When the owner last looked, as an ISO timestamp, or None if he never has. This
    # is the reference point for the landed-work section. Drawing the page never moves
    # it; opening the page does. Read from the state file's `catchup_at`.
    last_looked: str | None = None
    # The newest moment any record was touched, as a display stamp. This is the honest
    # clock for "nothing has changed since": a page redrawn at 13:10 with no new record
    # says 12:40, not 13:10. `last_change_at` is the same moment at whole seconds, written
    # in the head beside the draw stamp so the next draw can compare record with record.
    last_change: str | None = None
    last_change_at: str | None = None
    live_ok: bool = True
    # When the live roster was read, as an ISO stamp; None means it was not checked.
    roster_read_at: str | None = None
    # When GitHub dependency PRs were read, as an ISO stamp; None means not checked.
    github_read_at: str | None = None
    note: str | None = None
    # The front door's own name, for text that means it and not the owner.
    front_door_name: str | None = None
    # Task ids whose commit is on no branch, so the work exists only in one folder.
    stranded: set[str] = field(default_factory=set)
    # Task id -> the full sha the builder resolved for it. A command printed for a
    # person to run uses this and never a short form: seven characters can be
    # ambiguous, and the command then fails (d-0174). A task with no entry gets no
    # command, because this page cannot vouch for a commit it did not resolve.
    full_commits: dict[str, str] = field(default_factory=dict)
    # Task ids whose commit is on no branch and whose content could not be judged,
    # keyed to why: `merge`, `empty`, or `unknown` (a real read failure).
    risk_notes: dict[str, str] = field(default_factory=dict)
    # Job id -> the commit its branch or held ref points at now, for a held change
    # whose tip moved after the reviewer checked it. The owner needs a re-review,
    # not an invitation to walk the stale commit.
    rereview: dict[str, str] = field(default_factory=dict)
    # Job ids whose reviewed commit cannot be confirmed: no ref could be read. They
    # must not be shown as held, which is the stale-walk claim this exists to stop.
    review_unconfirmed: set[str] = field(default_factory=set)
    # Queue items a command dropped, oldest first, read from the audit file. This is
    # the page's history of leaving the queue: what was dropped, why, and by whom.
    dropped: list[dict[str, object]] = field(default_factory=list)
    # Defects seen twice or more with no open job. They wait for the front door, not
    # for the owner: opening the job is its act. One line and an id; never restated.
    repeated_defects: list[Defect] = field(default_factory=list)
    # Why the defects record could not be read, when it could not. The page still
    # draws: one malformed file must not take away what tells the owner what is
    # happening. The line in the worker section names the file and the fault.
    defects_note: str | None = None
    # What the box has left, in one line, with what a suite and a model step would do
    # right now. Filled by whoever builds this data; an empty page draws without it
    # rather than reading a machine from inside a render.
    capacity: str | None = None
    # The catch-up, in his words: one line per thing he has not read yet, and the
    # sentence over them. The builder fills it from the record; drawing never marks a
    # line read - only `clowder catchup` does that.
    catchup: list[str] = field(default_factory=list)
    catchup_note: str | None = None
    # Open Dependabot pull requests, read once by the builder for this draw. The
    # renderer never asks GitHub itself, so a draw pays for one read and no section
    # can trigger a second. None means the builder did not read GitHub.
    dependency_prs: DependencyReport | None = None
    # Optional PR URLs keyed by job id, filled by a caller that read the repo remote.
    pr_urls: dict[str, str] = field(default_factory=dict)


def _e(value: object) -> str:
    """Every piece of text on this page came from a file or an agent. Escape it."""
    return escape(str(value if value is not None else ""), quote=True)


def now_stamp() -> str:
    """A readable local time for the page header."""
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def stamp_of(moment: datetime) -> str:
    """A recorded moment as the local stamp the page shows."""
    local = moment.astimezone() if moment.tzinfo else moment
    return local.strftime("%Y-%m-%d %H:%M")


def _moment_key[Record](
    items: Sequence[Record],
    when: Callable[[Record], object],
    ident: Callable[[Record], str],
) -> list[tuple[tuple[float, str], Record]]:
    """Every record with its ordering key: the moment first, then the id."""
    return [((to_epoch(when(item)) or -1.0, ident(item)), item) for item in items]


def _newest_first[Record](
    items: Sequence[Record],
    when: Callable[[Record], object],
    ident: Callable[[Record], str] | None = None,
) -> list[Record]:
    """Order records by a recorded moment, newest first, with the id breaking ties.

    Two records can carry the same second - a command writes them in a loop - and a
    sort on an equal key keeps the store's order, which is oldest first. That is how
    the same second came to be numbered backwards against a heading that says "newest
    first". On a tie the later id is the newer record, because an id is minted when
    the work arrives.
    """
    keyed = _moment_key(items, when, ident or _id_of)
    return [item for _, item in sorted(keyed, key=lambda pair: pair[0], reverse=True)]


def _oldest_first[Record](
    items: Sequence[Record],
    when: Callable[[Record], object],
    ident: Callable[[Record], str] | None = None,
) -> list[Record]:
    """The same ordering, the other way up: earliest first, id breaking ties."""
    keyed = _moment_key(items, when, ident or _id_of)
    return [item for _, item in sorted(keyed, key=lambda pair: pair[0])]


def _id_of(record: object) -> str:
    """A record's id, for the tie-break on a moment two records share."""
    return str(getattr(record, "id", "") or "")


def _flat(text: str) -> str:
    """One line: the whitespace runs in recorded text collapsed."""
    return " ".join(text.split())


def _clip(text: str, limit: int = 160) -> str:
    flat = _flat(text)
    return flat if len(flat) <= limit else flat[: limit - 1] + "..."


def _full(text: str) -> str:
    """The whole text, escaped and flattened. Use where every word matters."""
    return _e(_flat(text))


def _more(text: str, limit: int = 160) -> str:
    """The whole text, escaped, folded behind a click when it is long.

    A cell keeps a short preview and opens the rest on click. `<details>` is plain
    HTML, so the page stays one self-contained file with no extra script. Nothing
    written by an agent or the owner is dropped, only folded.
    """
    flat = _flat(text)
    if len(flat) <= limit:
        return _e(flat)
    return (
        f"<details class='more'><summary>{_e(_clip(flat, limit))}</summary>"
        f"<div class='full'>{_e(flat)}</div></details>"
    )


def open_tasks(tasks: Sequence[Task]) -> list[Task]:
    return [task for task in tasks if task.is_open]


def recent_answers(tasks: Sequence[Task], limit: int = 12) -> list[Task]:
    answered = [task for task in tasks if task.answer]
    return list(reversed(answered))[:limit]


def dropped_items(data: BoardData) -> list[dict[str, object]]:
    """The dropped queue items, newest first. A view, so a missing field is blank."""
    return list(reversed(data.dropped))


def _drop_when(record: dict[str, object]) -> float:
    at = record.get("at")
    return elapsed_seconds(str(at), None) if at else 0.0


def model_rollup(data: BoardData) -> list[tuple[str, int, int]]:
    """Per model: changes passed first time, and changes the verifier sent back.

    A change is counted under the model recorded on the writer's last reported step -
    the one that finished it. "Sent back" is the recorded trace of it: the job's
    reviewer ran more than one review step on it, which is what the walkthrough chain
    does when he asks for a change and the walkthrough happens again. A change still
    waiting for his pass is counted in neither column: it has no verdict yet.

    This is a figure to read, never a gate.
    """
    steps_by_job: dict[str, list[Task]] = {}
    for task in data.tasks:
        if task.job:
            steps_by_job.setdefault(task.job, []).append(task)

    counts: dict[str, list[int]] = {}
    for job in data.jobs:
        steps = steps_by_job.get(job.id, [])
        review_steps = sum(1 for task in steps if job.reviewer and task.agent == job.reviewer)
        sent_back = review_steps > 1
        if not sent_back and not job.has_pass:
            continue
        writer_steps = [task for task in steps if task.agent == job.agent and task.model]
        if writer_steps:
            finished = max(
                writer_steps,
                key=lambda task: task.reported_at or task.dispatched_at or "",
            )
            model = finished.model or "not recorded"
        else:
            model = "not recorded"
        row = counts.setdefault(model, [0, 0])
        row[1 if sent_back else 0] += 1
    return sorted((model, values[0], values[1]) for model, values in counts.items())


def front_door_label(data: BoardData) -> str:
    """The front door's own name, or a plain phrase when none is configured."""
    return data.front_door_name or "the front door"


def _owner_row_key(item: owner_mod.Waiting) -> str:
    """What an opened owner row is remembered by, across a reload (d-0236).

    The row's own record and its kind: the task id for a decision, the job id for a
    change row, with the kind keeping an owner item apart from a merge line on one
    change. Never the name he replies with, and never the row's place in the list: a
    name moves when a decision on the same change clears and the survivor takes it over,
    which would hand one record's open state to another (the review of j-0383 built
    exactly that). The id does not move, and it does not change when a job gains its pull
    request number, so an opened row stays open through a rename.
    """
    return f"{item.kind}:{item.id}"


def _waiting_card_key(item: owner_mod.Waiting) -> str:
    """The card a Waiting row belongs to: job:<id> when it names a job, else task:<id>."""
    return f"job:{item.job}" if item.job else f"task:{item.id}"


def _card_anchor(kind: str, ident: str) -> str:
    """The page anchor for one card, stable because it names the record."""
    return f"card-{kind}-{ident}"


def _card_key(kind: str, ident: str) -> str:
    return f"{kind}:{ident}"


def _owner_waiting(data: BoardData) -> list[owner_mod.Waiting]:
    """The owner-facing questions, from the one owner function every view calls."""
    his, _ = owner_mod.waiting_on_owner(
        data.tasks,
        data.jobs,
        decisions=data.decisions,
        rereview=data.rereview,
        review_unconfirmed=data.review_unconfirmed,
    )
    return his


def dependency_pull_requests(data: BoardData) -> tuple[int | None, str]:
    """The board's dependency pull request line: count and inner HTML.

    This is where red dependency bumps stay visible without anyone remembering to
    check GitHub. Oldest first is the report's own order. When GitHub could not be
    read the one sentence says so; the section is never silently blank.
    """
    report = data.dependency_prs
    if report is None:
        return None, _nothing("Dependency pull requests were not read for this draw.")
    if report.error:
        return None, _nothing(report.error)
    if not report.pull_requests:
        inner = _nothing("No open dependency pull requests.")
        if report.note:
            inner += _nothing(report.note)
        return 0, inner
    parts: list[str] = []
    for pr in report.pull_requests:
        if pr.failing_check:
            check = (
                f"<span class='pill bad'>{_e(pr.failing_check)}</span> failing, "
                f"red for {_e(pr.red_age())}"
            )
        else:
            check = "<span class='why'>no check is failing</span>"
        parts.append(
            f"<span class='dep-pr'><b>PR #{_e(pr.number)}</b> in {_e(pr.repo)} - "
            f"{_e(_clip(pr.title, 140))} - {check}</span>"
        )
    inner = "<p class='dep-line'>" + " | ".join(parts) + "</p>"
    if report.note:
        inner += f"<p class='why'>{_e(report.note)}</p>"
    return report.count, inner


def waiting_on_you(data: BoardData) -> list[str]:
    """Only what the owner must do, from the one list both views render.

    Order: NEWEST FIRST, on his instruction of 2026-11-19, so the last thing he was
    asked about is the first line he reads. The lines come from
    `owner.waiting_on_owner`, the same function `clowder start` uses, so the section
    and the count cannot disagree with it.

    One line each, in the shape he asked for on 2026-12-10: "PR 110 - <what it is> -
    reply pass". The name is the change's own - its pull request number once one is
    recorded, else its job number - and it is what he replies with. The page's own
    line numbers are gone: they move whenever an item clears, and one cost him a wrong
    exchange.
    """
    his = _owner_waiting(data)
    lines: list[str] = []
    ordered = _newest_first(his, lambda item: item.since)
    for item in ordered:
        # One line by rule: the name he replies with, the thing in his words, and the
        # word that answers it, then how long it waited. The body he was shown before -
        # the options and what each costs - is folded behind a click, never printed on
        # the page by default.
        # The row's key is what the page remembers an opened detail by across a reload:
        # the change's own name and the row's kind, never its place in the list.
        detail_label = item.detail_label or "the detail"
        detail = (
            f"<details class='more' {OWNER_ROW_ATTR}=\"{_e(_owner_row_key(item))}\">"
            f"<summary>{_e(detail_label)}</summary>"
            f"<div class='owner-detail'>{_e(item.detail)}</div></details>"
            if item.detail
            else ""
        )
        key = _waiting_card_key(item)
        kind, _, ident = key.partition(":")
        anchor = _card_anchor(kind, ident)
        lines.append(
            f"<a class='card-link' href='#{_e(anchor)}'>"
            f"<b class='owner-name'>{_e(item.name)}</b></a> - "
            f"<span class='owner-title'>{_e(item.heading)}</span> - "
            f"<span class='type'>{_e(item.action)}</span>"
            f"<span class='age'>waited {_e(item.waited)}</span> "
            f"<span class='why'>{_e(item.note)}</span>{detail}"
        )
    return lines


def waiting_for_worker(data: BoardData) -> list[str]:
    """Warnings for the front door: a defect that needs a job, a step gone quiet,
    or a commit on no branch.

    The queued pile is not here any more - it is the To Do column, and the live
    status of a running step is on its In Progress card. What stays is the warning
    a card cannot carry: an agent that vanished, a commit whose change cannot be
    judged, and a defect seen twice with no job. None of these needs the owner.
    """
    lines: list[str] = []

    # What he may ask about but does not have to move, and a commit on no branch.
    # Both are the front door's act, so they are here, not in his queue: "not yours"
    # is a different claim from "waiting on you", and the count must not confuse them.
    _, not_his = owner_mod.waiting_on_owner(
        data.tasks,
        data.jobs,
        decisions=data.decisions,
        rereview=data.rereview,
        review_unconfirmed=data.review_unconfirmed,
    )
    for item in not_his:
        lines.append(
            f"<b>not yours</b> {_e(item.heading)} "
            f"<span class='why'>{_e(item.note)}; waiting {_e(item.waited)}</span>"
        )
    jobs_by_id = {job.id: job for job in data.jobs}
    for task in data.tasks:
        if task.id not in data.stranded:
            continue
        job = jobs_by_id.get(task.job or "")
        belongs = (
            f"the change {_e(job.name_in_words)}"
            if job is not None
            else "a step with no change"
        )
        full = data.full_commits.get(task.id)
        keep = (
            f'git -C "{_e(task.worktree)}" branch keep-{_e(task.id)} {_e(full)}'
            if full
            else None
        )
        guidance = (
            f"The front door keeps it with <code>{keep}</code>."
            if keep
            else "No command can keep it from here: the commit is not in this clone."
        )
        lines.append(
            f"<b>work at risk</b> {belongs} <span class='id'>{_e(task.id)}</span> "
            f"<span class='why'>commit {_e((task.commit or '')[:7])} is on no branch, and "
            f"no later commit supersedes it. It lives only in {_e(task.worktree)}. "
            f"{guidance}</span>"
        )

    if data.defects_note:
        lines.append(
            "<b>defects record unreadable</b> "
            f"<span class='why'>{_e(data.defects_note)}. The repeated list is not "
            "shown until it is fixed; `clowder defects list` prints the error, and the "
            "rest of this page is drawn from everything else.</span>"
        )

    # A second sighting of a defect is not cleared by its count going up. Opening the
    # job is the front door's act, so this list is here and not in the owner's
    # section. One line and an id: the detail stays in `clowder defects show`.
    for defect in data.repeated_defects:
        lines.append(
            f"<b>seen twice, no job</b> <span class='id'>{_e(defect.id)}</span> "
            f"{_e(defect.line)} "
            f"<span class='why'>seen {_e(str(defect.count))} times, last "
            f"{_e(short_date(defect.last_seen))}. A second sighting opens a job or "
            "records an accepted workaround with the reason; bumping the count is "
            "not enough.</span>"
        )

    for task in open_tasks(data.tasks):
        if task.age_seconds < QUIET_AFTER_SECONDS:
            continue
        if not data.live_ok:
            # No live read, so a quiet step is judged on the record's own age: this is
            # the only evidence there is, and it is enough to say "nothing recorded
            # since". It is a different claim from "the worker is idle", and it is the
            # one the page can stand behind.
            lines.append(
                f"<b>not checked live</b> <span class='id'>{_e(task.id)}</span> "
                f"{_e(task.agent)} shipped nothing to the record for "
                f"{_e(human_age(task.age_seconds))}; confirm the worker is still on it "
                f"<span class='why'>{_more(task.question, 120)}</span>"
            )
            continue
        agent = next((a for a in data.agents if a.name == task.agent), None)
        if agent is None:
            # Only an answer when the live list was actually readable. Otherwise the
            # page would cry wolf every time the multiplexer was down.
            if data.live_ok:
                lines.append(
                    f"<b>gone quiet</b> <span class='id'>{_e(task.id)}</span> "
                    f"{_e(task.agent)} is not in the live agent list at all "
                    f"<span class='why'>{_more(task.question, 120)}</span>"
                )
            continue
        if (agent.status or "idle") != "working":
            lines.append(
                f"<b>no answer</b> <span class='id'>{_e(task.id)}</span> "
                f"{_e(task.agent)} is {_e(agent.status or 'idle')} and has said nothing "
                f"for {_e(human_age(task.age_seconds))} "
                f"<span class='why'>{_more(task.question, 120)}</span>"
            )

    for task in data.tasks:
        risk = data.risk_notes.get(task.id)
        if risk is None:
            continue
        if risk == "merge":
            lines.append(
                f"<b>merge commit</b> <span class='id'>{_e(task.id)}</span> "
                f"commit {_e(task.commit)} is on no branch but carries its parents' "
                f"content <span class='why'>held in {_e(task.worktree)}</span>"
            )
        elif risk == "empty":
            lines.append(
                f"<b>empty change</b> <span class='id'>{_e(task.id)}</span> "
                f"commit {_e(task.commit)} is on no branch but changes nothing "
                f"<span class='why'>nothing is lost in {_e(task.worktree)}</span>"
            )
        else:
            lines.append(
                f"<b>could not check</b> <span class='id'>{_e(task.id)}</span> "
                f"commit {_e(task.commit)} is on no branch, and it could not be told "
                "whether its change is already on one "
                f"<span class='why'>held in {_e(task.worktree)}</span>"
            )

    return lines


def running_now(data: BoardData) -> list[str]:
    """What each worker is on, how long, and what the step costs the box.

    Without a live read this is "open steps", not "busy workers": the record cannot say
    whether the pane is working, so a step that has recorded nothing for a while is
    marked. The owner must be able to tell a running step from one that was dispatched
    hours ago, and this page must not call the second one running in silence.

    The class is shown rather than "heavy" because it is the thing the gate compares:
    `read` says why nothing was refused, and `model` says why a second step waits.

    Order: NEWEST FIRST, by dispatch, a tie on the same second breaking on the step id
    descending. The step that just started is the one he wants to know about.
    """
    lines: list[str] = []
    for task in _newest_first(
        open_tasks(data.tasks),
        lambda task: task.dispatched_at or task.created_at,
        lambda task: task.id,
    ):
        cost = cost_of(task)
        klass = "" if cost == COST_NONE else f" <span class='pill'>{_e(cost)}</span>"
        quiet = ""
        if not data.live_ok and task.age_seconds >= QUIET_AFTER_SECONDS:
            quiet = (
                f" <span class='pill bad'>unknown for {_e(human_age(task.age_seconds))}</span>"
            )
        lines.append(
            f"<b>{_e(task.agent)}</b> {_id(task.id)} on {_more(task.question, 140)}"
            f"{klass}{quiet} "
            f"<span class='age'>{_e(human_age(task.age_seconds))}</span>"
        )
    return lines


def worker_queue(data: BoardData) -> list[str]:
    """The front door's queue, decided but not sent.

    Order: OLDEST FIRST, a tie on the same second breaking on the item id ascending.
    The item that has waited longest is the one to send next, so it is at the top -
    the opposite rule to the owner's list, and for the opposite reason.
    """
    lines: list[str] = []
    for item in _oldest_first(data.queued, lambda item: item.created_at):
        who = item.agent or item.role or "unassigned"
        lines.append(
            f"<b>{_e(who)}</b> {_id(item.id)} - {_more(item.question or item.brief, 140)} "
            f"<span class='why'>waiting {_e(human_age(item.age_seconds))}; "
            f"why: {_e(item.why)}</span>"
        )
    return lines


def changed_for_owner(data: BoardData, *, since: float | None) -> list[str]:
    """What changed for him, one sentence each, newest first.

    Only work that landed, in his words: the change's effect line, or its title. No
    id, no state word, no branch - this is the section he reads without the crew's
    dialect. Uses the catch-up module's landed items so the two views cannot drift.
    """
    lines: list[str] = []
    for item in catchup_mod.landed(data.jobs):
        moment = to_epoch(item.at)
        if moment is None or (since is not None and moment < since):
            continue
        lines.append(f"Now live: {_e(item.text.removeprefix('Now live: '))}")
    return lines


def _display_stamp(value: str | None) -> str:
    """A recorded moment as the stamp a person reads, whatever shape it arrived in."""
    if not value:
        return "the first draw"
    try:
        return stamp_of(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return value


def _field_names() -> tuple[str, ...]:
    return tuple(field.name for field in FILTERABLE_FIELDS)


def _row_attrs(values: dict[str, str]) -> str:
    """Every filterable field on a row, generated from FILTERABLE_FIELDS.

    One source of truth: the controls read these names, the controls are generated from
    the same list, and a filter cannot name a field no row carries.
    """
    return "".join(f' data-{name}="{_e(values.get(name, ""))}"' for name in _field_names())


def _state_of(data: BoardData, job: Job) -> str:
    """The job's state word, with the re-review states from the tip check.

    One source for both the pill the owner reads and the row's data-state, so the
    state filter can never name a value the row does not carry. While a step on the
    job is still running, an owner-facing gate word is premature: the reviewer or
    writer has not finished, so the row says "under review" instead.
    """
    state = job.state_in_words_at(
        data.rereview.get(job.id),
        unreadable=job.id in data.review_unconfirmed,
    )
    if state in OWNER_GATE_WORDS and step_in_flight(job, data.tasks):
        return "under review"
    return state


def _job_is_done(job: Job) -> bool:
    """A job is finished once merged or closed, whatever its stored status says."""
    return not job.is_open or bool(job.merged_at or job.closed_at)


def _job_fields(job: Job, state: str, *, shape: str = "") -> dict[str, str]:
    """A job's filterable values, each read from a field the job records."""
    updated = _newest(job.merged_at, job.closed_at, job.published_at, job.released_at)
    waiting = not job.has_pass or not job.has_merge_word
    return {
        "repo": job.repo,
        "title": job.name_in_words,
        "state": state,
        "kind": shape,
        "status": job.status,
        "agent": job.agent,
        "job": job.id,
        "waiting-on-you": "yes" if waiting else "no",
        "blocked": getattr(job, "blocked_by", "") or "",
        "severity": label_value(job.labels, "sev"),
        "phase": label_value(job.labels, "phase"),
        "created": job.created_at or "",
        "updated": updated,
        "age": str(int(job.age_seconds)),
    }


def _step_state_in_words(task: Task) -> str:
    """Where a step is, in words, derived from what it holds. Never stored."""
    if task.status == REPORTED or (task.is_closed and task.answer):
        # A step that reported and closed itself on that report still answered. The
        # answer is on the record, so it is not "closed, no answer came".
        return "answered"
    if task.status == FAILED:
        # A dispatch whose send failed. It stopped, so it is never called in
        # progress; it never reported, so it is not answered either.
        return "failed"
    if task.is_abandoned:
        return "abandoned, no answer came"
    if task.is_closed:
        return "closed, no answer came"
    return "in progress"


def _finished_when(task: Task) -> float | None:
    """When a step finished, as an epoch, or None when the record does not say.

    A finished step carries one of these three moments, and the newest is when it
    stopped being work. A step with none of them cannot be placed in time, so it is
    not put in "the last 24 hours"; it is history, labelled unknown.
    """
    moments = [
        to_epoch(value) for value in (task.reported_at, task.closed_at, task.abandoned_at)
    ]
    stamped = [moment for moment in moments if moment is not None]
    return max(stamped) if stamped else None


def finished_tasks(
    data: BoardData, *, now: float | None = None
) -> tuple[list[Task], list[Task]]:
    """Finished steps split at the last day: (the last 24 hours, everything older).

    Order: NEWEST FIRST in both lists, by when the step finished, a tie on the same
    second breaking on the step id descending. A step the record cannot place in time
    is history: the page must not claim it finished in the last day when nothing says
    it did.
    """
    moment = now if now is not None else time.time()
    recent: list[Task] = []
    older: list[Task] = []
    for task in data.tasks:
        if task.is_open:
            continue
        when = _finished_when(task)
        if when is not None and moment - when <= RECENT_HOURS * 3600:
            recent.append(task)
        else:
            older.append(task)
    return (
        _newest_first(recent, _finished_when),
        _newest_first(older, _finished_when),
    )


def finished_line(task: Task) -> str:
    """One line for a finished step: who, which step, what it was, and how long ago."""
    when = _finished_when(task)
    age = human_age(_time_since(when)) if when is not None else "unknown when"
    state = _step_state_in_words(task)
    return (
        f"<b>{_e(task.agent)}</b> {_id(task.id)} {_more(task.question, 110)} "
        f"<span class='pill'>{_e(state)}</span>"
        f"<span class='age'>{_e(age)}</span>"
    )


def _time_since(moment: float) -> float:
    """Seconds since an epoch, never negative: a clock skew is not a future event."""
    return max(0.0, time.time() - moment)


def _job_by_id(data: BoardData) -> dict[str, Job]:
    return {job.id: job for job in data.jobs}


def _task_fields(task: Task, jobs: dict[str, Job] | None = None) -> dict[str, str]:
    """A step's filterable values, each read from a field the step records.

    A step has no title of its own: it inherits the words from the job it is a
    step of, and falls back to its own branch when it has no job.
    """
    updated = _newest(task.reported_at, task.abandoned_at, task.closed_at)
    waiting = bool(task.owner_item) or bool(task.decision_is_open)
    job = (jobs or {}).get(task.job or "")
    title = job.name_in_words if job else (task.question or task.branch or "")
    state = job.state_in_words if job else _step_state_in_words(task)
    return {
        "repo": task.repo,
        "title": title,
        "state": state,
        "kind": task.shape,
        "status": task.status,
        "agent": task.agent,
        "job": task.job or "",
        "waiting-on-you": "yes" if waiting else "no",
        "blocked": getattr(task, "blocked_by", "") or "",
        # A step carries no labels yet; its job's labels are on the job's card.
        "severity": "",
        "phase": "",
        "created": task.dispatched_at or task.created_at or "",
        "updated": updated,
        "age": str(int(task.age_seconds)),
    }


def _queued_fields(item: Queued) -> dict[str, str]:
    """A queued item's filterable values, each read from a field it records."""
    return {
        "repo": item.repo,
        "title": item.question or item.brief,
        "state": "queued",
        "kind": item.shape,
        "status": "queued",
        "agent": item.target,
        "job": item.job or "",
        "waiting-on-you": "no",
        "blocked": "",
        "severity": label_value(item.labels, "sev"),
        "phase": label_value(item.labels, "phase"),
        "created": item.created_at or "",
        "updated": item.created_at or "",
        "age": str(int(item.age_seconds)),
    }


def _newest(*moments: str | None) -> str:
    """The newest of several recorded timestamps, as one ISO-8601 string."""
    stamped = [moment for moment in moments if moment]
    return max(stamped) if stamped else ""


def _filter_controls() -> str:
    """The filter bar, generated from FILTERABLE_FIELDS.

    The fields with a date control are the sort and age keys; they carry data, not a
    control, so the owner is not asked to type a timestamp.
    """
    controls: list[str] = []
    for column in FILTERABLE_FIELDS:
        if column.control == "date":
            continue
        if column.control == "choice" and column.values:
            options = ["<option value=''>any</option>"] + [
                f"<option value='{_e(value)}'>{_e(value)}</option>" for value in column.values
            ]
            control = f'<select data-filter="{_e(column.name)}">{"".join(options)}</select>'
        elif column.control == "bool":
            options = [
                "<option value=''>any</option>",
                "<option value='yes'>yes</option>",
                "<option value='no'>no</option>",
            ]
            control = f'<select data-filter="{_e(column.name)}">{"".join(options)}</select>'
        elif column.control == "age":
            options = [
                "<option value=''>any</option>",
                "<option value='3600'>1 hour</option>",
                "<option value='28800'>8 hours</option>",
                "<option value='86400'>1 day</option>",
                "<option value='259200'>3 days</option>",
                "<option value='604800'>7 days</option>",
            ]
            control = f'<select data-filter="{_e(column.name)}">{"".join(options)}</select>'
        else:
            control = (
                f'<input data-filter="{_e(column.name)}" type="text" '
                f'placeholder="{_e(column.label)}" size="10">'
            )
        controls.append(f"<label><span>{_e(column.label)}</span>{control}</label>")
    controls.append(
        "<label><span>sort</span><select data-sort>"
        "<option value='oldest'>oldest first</option>"
        "<option value='newest'>newest first</option>"
        "</select></label>"
    )
    return "<div class='controls'>" + "".join(controls) + "</div>"


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    head = "".join(f"<th>{_e(name)}</th>" for name in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _card_table(
    table_id: str,
    rows: Sequence[tuple[str, dict[str, str]]],
    *,
    extra: str = "",
) -> str:
    """One column of cards: one row per card, each carrying the filterable fields.

    The row is a table row, so the page's own filter script reaches the cards with
    no change to the filter loop. `extra` carries the Done column's cap and its
    newest-first order.
    """
    body = "".join(
        f"<tr{_row_attrs(fields)}><td class='card-cell'>{card}</td></tr>"
        for card, fields in rows
    )
    empty = (
        f"<p class='empty' data-empty data-for=\"{_e(table_id)}\" hidden>"
        "Nothing matches those filters.</p>"
    )
    return (
        "<table class='cards'><tbody "
        f'id="{_e(table_id)}" data-rows{extra}>{body}</tbody></table>{empty}'
    )


def _id(value: str | None) -> str:
    return f"<span class='id'>{_e(value or '-')}</span>"


def _section(title: str, count: int | None, inner: str, css: str = "", ident: str = "") -> str:
    """One titled block. `ident` is a stable anchor, so a test can name the block
    rather than search for its heading, and a heading can be reworded without
    breaking everything that reads the page."""
    suffix = f" <span class='count'>{count}</span>" if count is not None else ""
    anchor = f" id='{ident}'" if ident else ""
    return f"<section{anchor} class='{css}'><h2>{_e(title)}{suffix}</h2>{inner}</section>"


def _nothing(what: str) -> str:
    return f"<p class='nothing'>{_e(what)}</p>"


DONE_CAP = 20


def _label_pills(labels: Sequence[str] | None) -> str:
    """A pill per label, coloured by its reserved family; other labels plain."""
    pills: list[str] = []
    for raw in labels or ():
        text = str(raw)
        family, _, value = text.partition(":")
        css = f" {family} {family}-{value}" if family in LABEL_FAMILIES and value else ""
        pills.append(f"<span class='pill{css}'>{_e(text)}</span>")
    return "".join(pills)


@dataclass(frozen=True)
class _CardContext:
    """The indexed record the card builders share for one draw."""

    jobs_by_id: dict[str, Job]
    tasks_by_job: dict[str, list[Task]]
    tasks_by_id: dict[str, Task]
    waiting_by_key: dict[str, list[owner_mod.Waiting]]
    answered_by_key: dict[str, list[Task]]


def _moment_of(record: object) -> float:
    """The newest recorded moment on a task or job, as epoch seconds."""
    to_dict = getattr(record, "to_dict", None)
    data = to_dict() if callable(to_dict) else {}
    moments: list[float] = []
    if isinstance(data, dict):
        for key, value in data.items():
            if key != "created_at" and not key.endswith("_at"):
                continue
            epoch = to_epoch(value)
            if epoch is not None:
                moments.append(epoch)
    return max(moments) if moments else 0.0


def _card_context(
    data: BoardData, waiting: Sequence[owner_mod.Waiting] | None = None
) -> _CardContext:
    jobs_by_id = _job_by_id(data)
    tasks_by_job: dict[str, list[Task]] = {}
    tasks_by_id: dict[str, Task] = {}
    for task in data.tasks:
        tasks_by_id[task.id] = task
        if task.job and task.job in jobs_by_id:
            tasks_by_job.setdefault(task.job, []).append(task)
    his = list(waiting) if waiting is not None else _owner_waiting(data)
    waiting_by_key: dict[str, list[owner_mod.Waiting]] = {}
    for item in his:
        waiting_by_key.setdefault(_waiting_card_key(item), []).append(item)
    answered_by_key: dict[str, list[Task]] = {}
    for task in data.tasks:
        if task.open_decision and task.decision_answer:
            key = f"job:{task.job}" if task.job in jobs_by_id else f"task:{task.id}"
            answered_by_key.setdefault(key, []).append(task)
    return _CardContext(
        jobs_by_id=jobs_by_id,
        tasks_by_job=tasks_by_job,
        tasks_by_id=tasks_by_id,
        waiting_by_key=waiting_by_key,
        answered_by_key=answered_by_key,
    )


def _pr_href(data: BoardData, job: Job) -> str | None:
    url = data.pr_urls.get(job.id)
    if isinstance(url, str) and url:
        return url
    stored = job.extra.get("pr_url")
    return str(stored) if stored else None


def _card(
    title: str,
    ident: str,
    state: str,
    reason: str,
    *,
    age: str = "",
    repo: str = "",
    kind: str = "",
    labels: Sequence[str] | None = None,
    details: str = "",
    body: str = "",
    anchor_id: str = "",
    card_key: str = "",
    ident_href: str | None = None,
) -> str:
    """One card: title, state, one line and age on the face; the rest behind a click.

    The face carries only what he scans: the change in his words, the state word, one
    line (the effect or the reason), and the age. The id, kind, labels, brief,
    timeline and questions live in the card's one disclosure, keyed by the record so an
    opened card stays open across a reload.
    """
    pills: list[str] = []
    if repo:
        pills.append(f"<span class='pill'>{_e(repo)}</span>")
    if kind:
        pills.append(f"<span class='pill'>{_e(kind)}</span>")
    label_html = _label_pills(labels)
    if label_html:
        pills.append(label_html)
    meta = f"<div class='card-meta'>{' '.join(pills)}</div>" if pills else ""
    reason_html = f"<p class='card-one'>{_e(reason)}</p>" if reason else ""
    ident_html = f"<a href='{_e(ident_href)}'>{_e(ident)}</a>" if ident_href else _e(ident)
    age_html = f"<span class='age'>{_e(age)}</span>" if age else ""
    attrs = ""
    if anchor_id:
        attrs += f" id='{_e(anchor_id)}'"
    if card_key:
        attrs += f" data-card='{_e(card_key)}'"
    key = card_key or anchor_id or ident
    inner = ""
    if meta or details or body:
        inner = (
            f"<details class='card-detail more' {DETAIL_ATTR}='{_e(key)}:detail'>"
            "<summary>details</summary>"
            f"<div class='card-detail-body'>{meta}{details}{body}</div>"
            "</details>"
        )
    return (
        f"<div class='card'{attrs}>"
        f"<div class='card-face'><span class='card-title'>{_e(title)}</span>"
        f"<span class='pill state'>{_e(state)}</span></div>"
        f"<div class='card-line'><span class='id'>{ident_html}</span>"
        f"{age_html}</div>"
        f"{reason_html}{inner}"
        "</div>"
    )


def _agent_reason(data: BoardData, name: str, reviewer: str | None = None) -> str:
    """Why a card waits: the live agent and its status, or the reviewer holding it."""
    if reviewer:
        return f"{reviewer} is checking it"
    agent = next((item for item in data.agents if item.name == name), None)
    if agent is None:
        if data.live_ok:
            return f"{name} is not in the live agent list"
        return f"{name} is not running"
    if agent.status is None:
        # The roster was not read live, so its state is unknown. Saying "idle" here
        # would be a guess, and the page must not guess.
        return f"{name} - its state was not read live"
    return f"{name} is {agent.status or 'idle'}"


def _job_details(job: Job) -> str:
    """The handles and gate record kept off the card face, folded so nothing is lost."""
    bits: list[str] = []
    if job.effect:
        bits.append(f"effect {job.effect}")
    if job.pr:
        bits.append(f"PR {job.pr}")
    # A job with no branch cannot be placed: it is unknown, not "fine".
    bits.append(f"branch {job.branch or 'unknown'}")
    if job.commit:
        bits.append(f"commit {job.commit}")
    elif not job.branch:
        bits.append("commit unknown")
    if job.reviewer:
        bits.append(f"reviewer {job.reviewer}")
    if job.review_commit:
        bits.append(f"reviewed commit {job.review_commit}")
    if job.handed_over_at:
        bits.append(f"handed over {_display_stamp(job.handed_over_at)}")
    if job.review_verdict:
        bits.append(f"verdict {job.review_verdict}")
    if job.review_detail:
        bits.append(f"review detail {job.review_detail}")
    if job.owner_line:
        bits.append(f"reviewer said {job.owner_line}")
    bits.append(f"pass {'yes' if job.has_pass else 'no'}")
    if job.has_pass:
        if job.pass_answer:
            bits.append(f"pass answer {job.pass_answer}")
        if job.pass_by:
            bits.append(f"pass by {job.pass_by}")
        if job.pass_at:
            bits.append(f"passed at {_display_stamp(job.pass_at)}")
        if job.pass_commit:
            bits.append(f"pass commit {job.pass_commit}")
    bits.append(f"word {'yes' if job.has_merge_word else 'no'}")
    if job.merge_word:
        bits.append(f"merge word {job.merge_word}")
    if job.merge_word_by:
        bits.append(f"merge word by {job.merge_word_by}")
    if job.merge_word_at:
        bits.append(f"merge word at {_display_stamp(job.merge_word_at)}")
    if job.published_at:
        bits.append(f"published {_display_stamp(job.published_at)}")
    if job.merged_at:
        bits.append(f"merged {_display_stamp(job.merged_at)}")
    if job.closed_at:
        bits.append(f"closed {_display_stamp(job.closed_at)}")
    if job.merge_failed_at:
        why = f" ({job.merge_failed_why})" if job.merge_failed_why else ""
        bits.append(f"merge failed {_display_stamp(job.merge_failed_at)}{why}")
    if job.parked_at:
        bits.append(f"parked at {(job.park_commit or job.commit or '')[:7]}")
    return (
        "<details class='more'><summary>details</summary>"
        f"<div class='full'>{_e(' | '.join(bits))}</div></details>"
    )


def _timeline_html(tasks: Sequence[Task]) -> str:
    """The story timeline: every step newest first, with its answers attached.

    Newest first is still time order, and puts the latest research or ship answer
    first with its date and agent. Every step keeps its brief and answer behind a
    click; nothing is dropped.
    """
    if not tasks:
        return ""
    ordered = _newest_first(list(tasks), lambda task: task.dispatched_at or task.created_at)
    entries: list[str] = []
    for task in ordered:
        shape = task.shape or "step"
        state = _step_state_in_words(task)
        when = task.dispatched_at or task.created_at
        date = _display_stamp(when) if when else "unknown date"
        meta: list[str] = []
        if task.dispatched_at:
            meta.append(f"dispatched {_display_stamp(task.dispatched_at)}")
        if task.reported_at:
            meta.append(f"reported {_display_stamp(task.reported_at)}")
        if task.closed_at:
            meta.append(f"closed {_display_stamp(task.closed_at)}")
        if task.abandoned_at:
            meta.append(f"abandoned {_display_stamp(task.abandoned_at)}")
        if task.cost:
            meta.append(f"cost {task.cost}")
        if task.model:
            meta.append(f"model {task.model}")
        if task.branch:
            meta.append(f"branch {task.branch}")
        if task.commit:
            meta.append(f"commit {task.commit}")
        meta_html = f"<div class='step-meta'>{_e(' | '.join(meta))}</div>" if meta else ""
        brief_html = (
            "<details class='more step-brief'><summary>brief</summary>"
            f"<div class='full'>{_e(task.brief)}</div></details>"
            if task.brief
            else ""
        )
        answer_html = ""
        if task.answer:
            answered = task.reported_at or task.closed_at or task.abandoned_at
            label = "Research answer" if shape.lower() == "scout" else "Worker result"
            stamp = f", {_display_stamp(answered)}" if answered else ""
            answer_html = (
                f"<div class='step-answer'><span class='label'>{label}</span> "
                f"<span class='why'>{_e(task.agent)}{_e(stamp)}</span>"
                f"<div class='answer-text'>{_more(task.answer, 240)}</div></div>"
            )
        entries.append(
            f"<li class='timeline-step' data-step='{_e(task.id)}'>"
            f"<div class='step-head'><span class='pill'>{_e(shape)}</span> "
            f"<b>{_e(task.agent)}</b> <span class='id'>{_e(task.id)}</span> "
            f"<span class='pill'>{_e(state)}</span> "
            f"<span class='age'>{_e(date)}</span></div>"
            f"<div class='step-question'>{_more(task.question, 200)}</div>"
            f"{brief_html}{meta_html}{answer_html}</li>"
        )
    return "<ol class='timeline'>" + "".join(entries) + "</ol>"


def _brief_html(task: Task) -> str:
    brief_html = (
        "<details class='more card-brief-full'><summary>brief</summary>"
        f"<div class='full'>{_e(task.brief)}</div></details>"
        if task.brief
        else ""
    )
    return (
        "<div class='card-brief'>"
        f"<div class='brief-question'>{_more(task.question, 180)}</div>"
        f"{brief_html}"
        f"<div class='brief-meta'>step {_e(task.id)} | {_e(task.agent)} | "
        f"{_e(task.shape)}</div></div>"
    )


def _job_brief_html(linked: Sequence[Task]) -> str:
    if not linked:
        return ""
    earliest = min(
        linked,
        key=lambda task: (
            to_epoch(task.created_at or task.dispatched_at) or 0.0,
            task.id,
        ),
    )
    return _brief_html(earliest)


def _queued_brief_html(item: Queued) -> str:
    target = item.agent or item.role or "unassigned"
    created = _display_stamp(item.created_at) if item.created_at else "unknown date"
    brief = item.brief or ""
    return (
        "<div class='card-brief'>"
        f"<div class='brief-question'>{_more(item.question or brief, 180)}</div>"
        f"<details class='more card-brief-full'><summary>brief</summary>"
        f"<div class='full'>{_e(brief)}</div></details>"
        f"<div class='brief-meta'>agent {_e(target)} | shape {_e(item.shape)} | "
        f"cost {_e(item.cost or 'none')} | created {_e(created)}</div></div>"
    )


def _question_refs_html(
    task: Task | None,
    job: Job | None,
    since: str | None,
    *,
    detail: str | None = None,
) -> str:
    short: list[str] = []
    full: list[str] = []
    if task is not None:
        short.append(f"task {task.id}")
        full.append(f"step question: {task.question}")
        if task.brief:
            full.append(f"step brief: {task.brief}")
        if task.answer:
            full.append(f"report: {task.answer}")
    if job is not None:
        short.append(f"change {owner_mod.change_name(job)}")
        if job.effect:
            full.append(f"effect: {job.effect}")
    if task is not None:
        short.append(f"{task.agent}, {task.shape}")
    elif job is not None:
        short.append(f"agent {job.agent}")
    repo = job.repo if job is not None else (task.repo if task is not None else "")
    if repo:
        short.append(f"repo {repo}")
    branch = (task.branch if task is not None else None) or (
        job.branch if job is not None else None
    )
    commit = (task.commit if task is not None else None) or (
        job.commit if job is not None else None
    )
    if branch:
        short.append(f"branch {branch}")
    if commit:
        short.append(f"commit {commit}")
    if since:
        short.append(f"since {_display_stamp(since)}")
    if detail:
        full.append(f"owner detail: {detail}")
    folded = (
        "<details class='more q-source'><summary>references</summary>"
        f"<div class='full'>{_e(' | '.join(full))}</div></details>"
        if full
        else ""
    )
    return f"<div class='q-refs'>{_e(' | '.join(short))}</div>{folded}"


def _questions_html(
    key: str,
    ctx: _CardContext,
    *,
    job: Job | None = None,
    linked: Sequence[Task] = (),
) -> str:
    waiting = ctx.waiting_by_key.get(key, [])
    answered = ctx.answered_by_key.get(key, [])
    if not waiting and not answered:
        return ""
    parts: list[str] = []
    for item in waiting:
        task = ctx.tasks_by_id.get(item.id)
        if task is None and job is not None and linked:
            ordered = _newest_first(
                list(linked), lambda one: one.dispatched_at or one.created_at
            )
            if item.kind == owner_mod.WALKTHROUGH:
                task = next((one for one in ordered if one.agent == job.reviewer), None)
            if task is None:
                task = ordered[0]
        detail = (
            f"<details class='more'><summary>the detail</summary>"
            f"<div class='owner-detail'>{_e(item.detail)}</div></details>"
            if item.detail
            else ""
        )
        refs = _question_refs_html(task, job, item.since, detail=item.detail)
        parts.append(
            f"<div class='question' data-question='{_e(item.id)}'>"
            f"<div class='q-line'><b class='owner-name'>{_e(item.name)}</b> - "
            f"<span class='owner-title'>{_e(item.heading)}</span> - "
            f"<span class='type'>{_e(item.action)}</span>"
            f"<span class='age'>waited {_e(item.waited)}</span> "
            f"<span class='why'>{_e(item.note)}</span></div>"
            f"{refs}{detail}</div>"
        )
    for task in answered:
        job_for = job or ctx.jobs_by_id.get(task.job or "")
        name = owner_mod.change_name(job_for) if job_for else task.id
        when = task.decision_answered_at or task.reported_at
        stamp = _display_stamp(when) if when else "date unknown"
        refs = _question_refs_html(task, job_for, task.created_at)
        parts.append(
            f"<div class='question answered' data-question='{_e(task.id)}'>"
            f"<div class='q-line'><b class='owner-name'>{_e(name)}</b> - "
            f"<span class='owner-title'>{_e(task.open_decision)}</span> - "
            f"<span class='type'>answered</span>"
            f"<span class='age'>{_e(stamp)}</span></div>"
            f"<div class='q-answer'>Answer: {_e(task.decision_answer)}</div>"
            f"{refs}</div>"
        )
    return (
        "<div class='questions'><div class='questions-head'>Questions</div>"
        + "".join(parts)
        + "</div>"
    )


def _queued_card(item: Queued) -> tuple[str, dict[str, str]]:
    key = _card_key("queued", item.id)
    card = _card(
        _clip(item.question or item.brief, 160),
        item.id,
        "queued",
        f"why: {item.why}",
        age=human_age(item.age_seconds),
        repo=item.repo,
        kind=item.shape,
        labels=item.labels,
        body=_queued_brief_html(item),
        anchor_id=_card_anchor("queued", item.id),
        card_key=key,
    )
    return card, _queued_fields(item)


def _job_card(
    data: BoardData,
    job: Job,
    state: str,
    shape: str,
    ctx: _CardContext | None = None,
    *,
    planned: bool = False,
) -> tuple[str, dict[str, str]]:
    context = ctx or _card_context(data)
    linked = context.tasks_by_job.get(job.id, [])
    holding = state in ("waiting on a walkthrough", "needs re-review", "review unconfirmed")
    reviewer = job.reviewer if holding else None
    if job.is_open and not _job_is_done(job):
        reason = (
            "planned; no step dispatched yet"
            if planned or not linked
            else _agent_reason(data, job.agent, reviewer)
        )
    else:
        reason = ""
    effect = (job.effect or "").strip()
    parts: list[str] = []
    brief = _job_brief_html(linked)
    if brief:
        parts.append(brief)
    timeline = _timeline_html(linked)
    if timeline:
        parts.append(timeline)
    key = _card_key("job", job.id)
    questions = _questions_html(key, context, job=job, linked=linked)
    if questions:
        parts.append(questions)
    card = _card(
        _clip(job.name_in_words, 160),
        owner_mod.change_name(job),
        state,
        effect or reason,
        age=human_age(job.age_seconds),
        repo=job.repo,
        kind=shape,
        labels=job.labels,
        details=_job_details(job),
        body="".join(parts),
        anchor_id=_card_anchor("job", job.id),
        card_key=key,
        ident_href=_pr_href(data, job),
    )
    return card, _job_fields(job, state, shape=shape)


def _step_card(
    data: BoardData,
    task: Task,
    state: str,
    ctx: _CardContext | None = None,
) -> tuple[str, dict[str, str]]:
    context = ctx or _card_context(data)
    reason = _agent_reason(data, task.agent) if task.is_open else ""
    job = context.jobs_by_id.get(task.job or "")
    key = _card_key("task", task.id)
    parts = [_brief_html(task), _timeline_html([task])]
    questions = _questions_html(key, context, job=job, linked=[task])
    if questions:
        parts.append(questions)
    card = _card(
        _clip(task.question, 160),
        task.id,
        state,
        reason,
        age=human_age(task.age_seconds),
        repo=task.repo,
        kind=task.shape,
        body="".join(parts),
        anchor_id=_card_anchor("task", task.id),
        card_key=key,
    )
    return card, _task_fields(task, context.jobs_by_id)


def _column(
    css: str,
    heading: str,
    count: int,
    table_id: str,
    rows: Sequence[tuple[str, dict[str, str]]],
    *,
    ident: str = "",
    note: str = "",
    extra_html: str = "",
    before: str = "",
    table_html: str | None = None,
) -> str:
    anchor = f" id='{_e(ident)}'" if ident else ""
    note_html = f"<p class='why'>{_e(note)}</p>" if note else ""
    table = _card_table(table_id, rows) if table_html is None else table_html
    return (
        f"<section{anchor} class='column {css}'>"
        f"<h2><span class='colhead'>{_e(heading)}</span> "
        f"<span class='count'>{count}</span></h2>"
        f"{before}{note_html}{table}{extra_html}</section>"
    )


def _done_row(
    title: str,
    ident: str,
    state: str,
    age: str,
    href: str | None = None,
) -> str:
    """One compact finished row: title, its own name, state word, age."""
    ident_html = f"<a href='{_e(href)}'>{_e(ident)}</a>" if href else _e(ident)
    return (
        "<div class='done-row'>"
        f"<span class='done-title'>{_e(title)}</span>"
        f"<span class='id'>{ident_html}</span>"
        f"<span class='pill state'>{_e(state)}</span>"
        f"<span class='age'>{_e(age)}</span>"
        "</div>"
    )


def _finished_job_when(job: Job, linked: Sequence[Task]) -> float | None:
    if job.merged_at:
        return to_epoch(job.merged_at)
    if job.closed_at:
        return to_epoch(job.closed_at)
    moments = [_finished_when(task) for task in linked]
    stamped = [moment for moment in moments if moment is not None]
    return max(stamped) if stamped else None


def _kanban_parts(
    data: BoardData, waiting: Sequence[owner_mod.Waiting] | None = None
) -> tuple[str, list[tuple[str, dict[str, str]]]]:
    """Upcoming, In Progress and Done, plus the older Done rows for All records.

    Upcoming is queued items (oldest first) plus planned open jobs with no linked
    steps. In Progress is open jobs with at least one linked step plus standalone open
    tasks, questions first then newest activity. Done is merged or closed jobs and
    finished standalone tasks only for the last 24 hours, newest first; everything
    older is returned separately for the one older-done disclosure.
    """
    ctx = _card_context(data, waiting)
    shapes: dict[str, str] = {}
    for task in data.tasks:
        if task.job and task.shape and task.job not in shapes:
            shapes[task.job] = task.shape
    for item in data.queued:
        if item.job and item.shape and item.job not in shapes:
            shapes[item.job] = item.shape

    upcoming: list[tuple[str, dict[str, str]]] = []
    for item in _oldest_first(data.queued, lambda one: one.created_at):
        upcoming.append(_queued_card(item))
    planned = [
        job
        for job in data.jobs
        if job.is_open and not _job_is_done(job) and not ctx.tasks_by_job.get(job.id)
    ]
    for job in _oldest_first(planned, lambda one: one.created_at):
        upcoming.append(
            _job_card(
                data,
                job,
                _state_of(data, job),
                shapes.get(job.id, ""),
                ctx,
                planned=True,
            )
        )

    doing_keyed: list[tuple[int, float, str, str, dict[str, str]]] = []
    for job in data.jobs:
        linked = ctx.tasks_by_job.get(job.id, [])
        if _job_is_done(job) or not linked:
            continue
        state = _state_of(data, job)
        card = _job_card(data, job, state, shapes.get(job.id, ""), ctx)
        key = _card_key("job", job.id)
        activity = max([_moment_of(job)] + [_moment_of(task) for task in linked])
        needs = 0 if key in ctx.waiting_by_key else 1
        doing_keyed.append((needs, -activity, key, card[0], card[1]))
    for task in data.tasks:
        if not task.is_open:
            continue
        if task.job and task.job in ctx.jobs_by_id:
            continue
        card = _step_card(data, task, _step_state_in_words(task), ctx)
        key = _card_key("task", task.id)
        needs = 0 if key in ctx.waiting_by_key else 1
        doing_keyed.append((needs, -_moment_of(task), key, card[0], card[1]))
    doing_keyed.sort(key=lambda row: (row[0], row[1], row[2]))
    doing = [(card, fields) for _, _, _, card, fields in doing_keyed]

    moment = time.time()
    done_keyed: list[tuple[float, str, bool, str, dict[str, str]]] = []
    for job in data.jobs:
        if not _job_is_done(job):
            continue
        linked = ctx.tasks_by_job.get(job.id, [])
        when = _finished_job_when(job, linked)
        state = _state_of(data, job)
        age = human_age(_time_since(when)) if when is not None else "unknown when"
        row = _done_row(
            _clip(job.name_in_words, 140),
            owner_mod.change_name(job),
            state,
            age,
            _pr_href(data, job),
        )
        recent = when is not None and moment - when <= RECENT_HOURS * 3600
        key = _card_key("job", job.id)
        done_keyed.append(
            (
                when or -1.0,
                key,
                recent,
                row,
                _job_fields(job, state, shape=shapes.get(job.id, "")),
            )
        )
    for task in data.tasks:
        if task.is_open:
            continue
        if task.job and task.job in ctx.jobs_by_id:
            continue
        when = _finished_when(task)
        state = _step_state_in_words(task)
        age = human_age(_time_since(when)) if when is not None else "unknown when"
        row = _done_row(_clip(task.question or task.branch or "", 140), task.id, state, age)
        recent = when is not None and moment - when <= RECENT_HOURS * 3600
        key = _card_key("task", task.id)
        done_keyed.append((when or -1.0, key, recent, row, _task_fields(task, ctx.jobs_by_id)))
    done_keyed.sort(key=lambda row: (row[0], row[1]), reverse=True)
    done = [(row, fields) for _, _, recent, row, fields in done_keyed if recent]
    older_done = [(row, fields) for _, _, recent, row, fields in done_keyed if not recent]
    abandoned = sum(1 for _, fields in done if fields["state"] == "abandoned, no answer came")
    abandoned_html = (
        f"<p class='why'>{abandoned} abandoned without an answer</p>" if abandoned else ""
    )

    # Upcoming is a summary plus the oldest few one-liners; the rest stay on the page
    # behind a click, so a filter still reaches every queued item.
    face_upcoming = upcoming[:UPCOMING_FACE]
    rest_upcoming = upcoming[UPCOMING_FACE:]
    upcoming_table = _card_table("rows-todo", face_upcoming)
    if rest_upcoming:
        upcoming_table += (
            f"<details class='more' {DETAIL_ATTR}='upcoming:rest'>"
            f"<summary>Show all {len(upcoming)} upcoming</summary>"
            f"{_card_table('rows-todo-rest', rest_upcoming)}</details>"
        )
    oldest = 0.0
    for item in data.queued:
        oldest = max(oldest, item.age_seconds)
    for job in data.jobs:
        if job.is_open and not _job_is_done(job) and not ctx.tasks_by_job.get(job.id):
            oldest = max(oldest, job.age_seconds)
    if upcoming:
        summary = (
            f"{len(upcoming)} queued; oldest waited {human_age(oldest)}. "
            f"The oldest {min(UPCOMING_FACE, len(upcoming))} are shown."
        )
        if not rest_upcoming:
            summary = f"{len(upcoming)} queued; oldest waited {human_age(oldest)}."
    else:
        summary = "Nothing is queued."
    summary_html = f"<p class='summary'>{_e(summary)}</p>"

    kanban = (
        "<div class='kanban'>"
        + _column(
            "todo",
            "Upcoming",
            len(upcoming),
            "rows-todo",
            upcoming,
            ident="upcoming",
            before=summary_html,
            table_html=upcoming_table,
        )
        + _column(
            "doing",
            "In Progress",
            len(doing),
            "rows-doing",
            doing,
            ident="in-progress",
        )
        + _column(
            "done",
            "Done",
            len(done),
            "rows-done",
            done,
            ident="done",
            note=(
                "Done shows only work finished in the last 24 hours, as compact rows; "
                "older done is under All records."
            ),
            extra_html=abandoned_html,
        )
        + "</div>"
    )
    return kanban, older_done


def _kanban(data: BoardData, waiting: Sequence[owner_mod.Waiting] | None = None) -> str:
    return _kanban_parts(data, waiting)[0]


def _record_moved(previous_record: str | None, now: float | None) -> bool | None:
    """Did the record move since the replaced page, or can that not be told?

    The stamp is the newest record moment that page was drawn from, empty when the
    record held no moments. Any difference counts, not only a later moment: the newest
    moment can move backwards when the queue item holding it is dropped, and the page
    must not say nothing changed while something left. Equal stamps are no change.
    A page with no such tag at all is an older page that cannot speak, so it claims
    nothing.
    """
    if previous_record is None:
        return None
    if previous_record == "":
        return now is not None  # the record was empty; the first moment is a change
    if now is None:
        return True  # the record had moments, and now has none
    before = to_epoch(previous_record)
    if before is None:
        return None
    return now != before


def _drawn_line(data: BoardData, previous_draw: str | None, previous_record: str | None) -> str:
    """What the page says about its own draw, and what moved since the last one.

    Record is compared with record - the newest moment in the record now against the
    newest moment the replaced page was drawn from - so a command that wrote and drew in
    the same second does not read as a later change, and a newest moment that fell still
    reads as one. The draw label is printed once: when the two draws fall in the same
    minute, the copy he had open is named instead of the same time twice.
    """
    label = _display_stamp(data.drawn_at) if data.drawn_at else data.generated_at
    drawn_label = label or "an unrecorded time"
    parts = [f"Drawn at {_e(drawn_label)}."]
    previous_label = _display_stamp(previous_draw) if previous_draw else None
    now = to_epoch(data.last_change_at or data.last_change)
    moved = _record_moved(previous_record, now)
    same_minute = previous_label is not None and previous_label == drawn_label
    if previous_label and moved is True:
        if same_minute:
            parts.append(
                "<span class='moved'>The copy you had open was out of date. "
                "This one is current.</span>"
            )
        else:
            parts.append(
                "<span class='moved'>Something has changed since the page drawn at "
                f"{_e(previous_label)}.</span>"
            )
    elif previous_label and moved is False:
        parts.append(
            "Nothing has changed since the copy you had open."
            if same_minute
            else f"Nothing has changed since the page drawn at {_e(previous_label)}."
        )
    parts.append(_e(LOOK_RULE))
    parts.append("<a href=''>Reload the page</a>")
    return " ".join(parts)


def _asof_strip(data: BoardData) -> str:
    """One honest line per source: when each part was actually read.

    A source that was not read says so ("not checked"); silence must never read as
    current. The record is the newest record moment, the page is this draw, the roster
    is the live read time and GitHub is its own read time.
    """

    def item(label: str, value: str | None, missing: str) -> str:
        if value:
            return f"<li>{_e(label)} <b>{_e(value)}</b></li>"
        return f"<li>{_e(label)} <span class='missing'>{_e(missing)}</span></li>"

    record = (
        _display_stamp(data.last_change_at or data.last_change)
        if (data.last_change_at or data.last_change)
        else None
    )
    page = _display_stamp(data.drawn_at) if data.drawn_at else (data.generated_at or None)
    roster = _display_stamp(data.roster_read_at) if data.roster_read_at else None
    github = _display_stamp(data.github_read_at) if data.github_read_at else None
    return (
        "<ul class='asof' id='asof'>"
        + item("record changed", record, "no change yet")
        + item("page drawn", page, "not drawn")
        + item("live roster", roster, "not checked")
        + item("GitHub", github, "not checked")
        + "</ul>"
    )


def _history_anchor(data: BoardData) -> str:
    return f"<a href='{_e(HISTORY_NAME)}'>History and audit trail</a>"


def _dropped_html(data: BoardData) -> tuple[int, str]:
    dropped = dropped_items(data)
    dropped_rows = [
        [
            _id(str(record.get("item") or "-")),
            _e(str(record.get("repo") or "-")),
            _e(str(record.get("by") or "unknown")),
            _e(human_age(_drop_when(record))) if record.get("at") else "unknown",
            _more(str(record.get("question") or record.get("brief") or ""), 120),
            _more(str(record.get("reason") or record.get("why") or ""), 160),
        ]
        for record in dropped
    ]
    dropped_html = (
        _table(["item", "repo", "by", "when", "question", "why"], dropped_rows)
        if dropped_rows
        else _nothing("No queue item has been dropped.")
    )
    return len(dropped_rows), dropped_html


def _models_html(data: BoardData) -> tuple[int, str]:
    rollup = model_rollup(data)
    models_html = (
        _table(
            ["model", "passed first time", "sent back"],
            [[_e(model), _e(str(passed)), _e(str(back))] for model, passed, back in rollup],
        )
        + "<p class='why'>A change is counted under the model recorded on the step that "
        "finished it. &quot;Sent back&quot; is the verifier running the review twice on one "
        "change. A change still waiting for your pass is in neither column, and nothing here "
        "gates anything.</p>"
        if rollup
        else _nothing("No step has recorded the model it ran on yet.")
    )
    return len(rollup), models_html


def render_board(
    data: BoardData, *, previous_draw: str | None = None, previous_record: str | None = None
) -> str:
    """The whole page, as one self-contained file, in the order he reads it.

    The first screen is the catch-up band and the compact active work: what waits on
    him, the as-of strip, what is running, what landed since he last looked, then
    Upcoming (summary and oldest rows), In Progress and compact Done rows. All records
    holds the filters, the capped older done, full changed history, agents and answers.
    The audit-like history (front-door warnings, dropped queue items, model rollup and
    the full older list) is a separate file written beside this one.
    """
    his = _owner_waiting(data)
    for_you = waiting_on_you(data)
    running = running_now(data)
    since = to_epoch(data.last_looked)
    changed = changed_for_owner(data, since=since)
    dependency_count, dependency_html = dependency_pull_requests(data)
    kanban_html, older_done_rows = _kanban_parts(data, his)
    open_work = any(task.is_open for task in data.tasks)

    dep_zero = (
        data.dependency_prs is not None
        and not data.dependency_prs.error
        and not data.dependency_prs.pull_requests
    )
    if dep_zero:
        dep_line = (
            "<p class='statusline' id='dependency-line'>Dependency pull requests: none open."
        )
        if data.dependency_prs is not None and data.dependency_prs.note:
            dep_line += f" {_e(data.dependency_prs.note)}"
        dep_line += (
            f" GitHub read {_e(_display_stamp(data.github_read_at))}.</p>"
            if data.github_read_at
            else " GitHub not checked.</p>"
        )
        dep_section = ""
    else:
        dep_line = ""
        dep_section = _section(
            "Dependency pull requests",
            dependency_count,
            dependency_html,
            css="dependencies compact",
            ident="dependencies",
        )

    needs_html = (
        "<ul>" + "".join(f"<li>{line}</li>" for line in for_you) + "</ul>"
        if for_you
        else _nothing(
            "Nothing is recorded as waiting on you. The tool shows only what a command "
            "recorded; a report the front door holds in its words will not appear here."
        )
    )

    running_html = (
        "<ul>" + "".join(f"<li>{line}</li>" for line in running) + "</ul>"
        if running
        else _nothing("No step is open.")
    )
    if data.live_ok:
        running_note = (
            "A step is one worker's turn. The pill is what the step costs the box - "
            "none, read, suite, install, browser or model - and a step starts only when "
            "the box has that much free after the steps already running."
        )
    else:
        running_note = (
            "These are the open steps in the record. The live state of each worker was "
            "not read, so a step marked 'unknown for ...' has not moved for that long: "
            "it may be working, or it may have stopped."
        )
    running_html += f"<p class='why'>{running_note}</p>"
    if data.capacity:
        running_html += f"<p class='why'>{_e(data.capacity)}</p>"

    looked = _display_stamp(data.last_looked) if data.last_looked else None
    if data.last_looked and not changed:
        freshness = f"Nothing has landed since you last looked at {looked}."
    elif data.last_looked:
        counted = "1 thing landed" if len(changed) == 1 else f"{len(changed)} things landed"
        freshness = f"{counted} since you last looked at {looked}."
    else:
        freshness = (
            "You have not looked at this page yet, so the list below is all the work "
            "that has landed on record."
        )
    changed_html = (
        "<ul>" + "".join(f"<li>{line}</li>" for line in changed[:CHANGED_CAP]) + "</ul>"
        if changed
        else _nothing(freshness)
    )
    if len(changed) > CHANGED_CAP:
        changed_html += (
            f"<p class='why'>Showing the newest {CHANGED_CAP} of {len(changed)}.</p>"
        )

    older_shown = older_done_rows[:OLDER_DONE_CAP]
    older_inner = (
        _card_table("rows-older-done", older_shown)
        if older_shown
        else _nothing("Nothing finished before the last 24 hours.")
    )
    if len(older_done_rows) > OLDER_DONE_CAP:
        older_inner += (
            f"<p class='why'>Showing the newest {OLDER_DONE_CAP} of {len(older_done_rows)}. "
            f"The full list is in <a href='{_e(HISTORY_NAME)}'>{_e(HISTORY_NAME)}</a>.</p>"
        )
    older_html = (
        f"<details class='older-done' {DETAIL_ATTR}='older-done'><summary>Older done "
        f"({len(older_done_rows)})</summary>{older_inner}</details>"
    )

    landed = catchup_mod.landed(data.jobs)
    full_changed_html = (
        "<ul>"
        + "".join(
            f"<li>{_e(item.text)} <span class='age'>{_e(item.moved_at)}</span></li>"
            for item in landed
        )
        + "</ul>"
        if landed
        else _nothing("No change has landed yet.")
    )

    has_context = any(agent.context for agent in data.agents)
    agent_rows = [
        [
            _e(agent.name or "(no agent label)"),
            _e(agent.pane_id or "-"),
            _e(agent.status or "unknown"),
            _e(agent.place_label),
            _e("yes" if agent.saved else "no") if agent.saved is not None else "unknown",
            _e(agent.space_label),
            *([_e(agent.context or "-")] if has_context else []),
        ]
        for agent in data.agents
    ]
    agent_headers = ["name", "pane", "state", "space holds", "saved", "folder"]
    if has_context:
        agent_headers.append("context")
    agents_html = (
        _table(agent_headers, agent_rows)
        if agent_rows
        else _nothing(
            "No agents were found in the live roster."
            if data.live_ok
            else "No agents are recorded in the state file."
        )
    )
    if data.note:
        agents_html += f"<p class='nothing'>{_e(data.note)}</p>"

    answer_rows = [
        [
            _id(task.id),
            _e(task.agent),
            _e(human_duration(task.age_seconds)),
            _e(_tokens(task)),
            _e(_cost(task)),
            _e(task.model or "-"),
            _more(task.answer or "", 200),
        ]
        for task in recent_answers(data.tasks)
    ]
    answers_html = (
        _table(["id", "agent", "took", "tokens", "cost", "model", "answer"], answer_rows)
        if answer_rows
        else _nothing("Nothing has been answered yet.")
    )

    filterable = bool(data.queued or data.jobs or data.tasks)
    filters_html = (
        _filter_controls()
        + "<p class='why'>These narrow the records in this history, on the page, where "
        "you already are. What waits on you is above and is not narrowed.</p>"
        if filterable
        else ""
    )

    live = "read live" if data.live_ok else "from the state file"
    changed_at = f" | last change {_e(data.last_change)}" if data.last_change else ""
    footer = (
        f"generated {_e(data.generated_at)}{changed_at} | "
        f"state {_e(data.state_path)} | roster {live}"
    )

    refresh_meta = (
        f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}">' if open_work else ""
    )
    updated_html = (
        f"Last updated {_e(data.generated_at)}."
        if data.generated_at
        else "This page has no draw time on record."
    )
    drawn_html = _drawn_line(data, previous_draw, previous_record)
    open_attr = " data-open-work='1'" if open_work else ""

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="{DRAWN_META}" content="{_e(data.drawn_at or data.generated_at)}">
<meta name="{RECORD_META}" content="{_e(data.last_change_at or data.last_change or "")}">
<meta name="{LIVE_META}" content="{_e(data.roster_read_at or "")}">
{refresh_meta}
<title>{_e(TITLE)}</title>
<style>{STYLE}</style>
</head>
<body{open_attr}>
<main>
{_asof_strip(data)}
<h1>{_e(TITLE)}</h1>
<p class="meta" id="updated" data-drawn="{_e(data.drawn_at or "")}"
 data-refresh="{REFRESH_SECONDS}" data-stale="{STALE_MINUTES}">{updated_html}</p>
<p class="meta" id="drawn">{drawn_html}</p>
<p class="meta" id="history-link">{_history_anchor(data)}</p>
{dep_line}
{_section("Waiting on you", len(for_you), needs_html, css="needs", ident="needs")}
{dep_section}
{_section("Running now", len(running), running_html, ident="running")}
{_section(CHANGED_HEADING, len(changed), changed_html, ident="changed")}
{kanban_html}
<details class="history" id="all-records">
<summary>All records</summary>
{
        _section("Filters", None, filters_html, css="filters", ident="filters")
        if filters_html
        else ""
    }
{_section("Older done", len(older_done_rows), older_html, ident="older")}
{_section("Full changed history", len(landed), full_changed_html, ident="history-full")}
{_section("Agents and spaces", len(agent_rows), agents_html, ident="agents")}
{_section("Answers", len(answer_rows), answers_html, ident="answers")}
<footer>{footer}</footer>
</details>
</main>
<script>{FILTER_SCRIPT}</script>
</body>
</html>
"""


def render_history(data: BoardData) -> str:
    """The audit-like history page written beside the default board.

    Full older done rows (compact), the front door's warnings, the dropped queue items
    and the model rollup live here, so the default page stays small.
    """
    worker = waiting_for_worker(data)
    warnings_html = (
        "<ul>" + "".join(f"<li>{line}</li>" for line in worker) + "</ul>"
        if worker
        else _nothing(f"Nothing is waiting for {front_door_label(data)}.")
    )
    dropped_count, dropped_html = _dropped_html(data)
    models_count, models_html = _models_html(data)
    _, older_done_rows = _kanban_parts(data, _owner_waiting(data))
    older_html = (
        _card_table("rows-history-done", older_done_rows)
        if older_done_rows
        else _nothing("Nothing finished before the last 24 hours.")
    )
    title = "clowder board history"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(title)}</title>
<style>{STYLE}</style>
</head>
<body>
<main>
{_asof_strip(data)}
<h1>{_e(title)}</h1>
<p class="meta"><a href="board.html">Back to the board</a></p>
{_section("For " + front_door_label(data), len(worker), warnings_html, ident="front-door")}
{_section("Dropped from the queue", dropped_count, dropped_html, ident="dropped")}
{_section("By model", models_count, models_html, ident="models") if models_count else ""}
{_section("All older done", len(older_done_rows), older_html, ident="older-all")}
</main>
</body>
</html>
"""


def _tokens(task: Task) -> str:
    usage = task.usage or {}
    total = usage.get("total_tokens")
    return format_tokens(int(total)) if isinstance(total, int) else "-"


def _cost(task: Task) -> str:
    usage = task.usage or {}
    total = usage.get("cost_total")
    return format_cost(float(total)) if isinstance(total, (int, float)) else "-"


def _meta_value(text: str, name: str) -> str | None:
    # An empty content attribute is a real value - a record with no moments - and is kept
    # as "", so the next draw can tell it apart from an older page with no tag at all.
    match = re.search(rf'<meta name="{name}" content="([^"]*)"', text)
    return match.group(1) if match else None


def read_stamps(path: str | Path) -> tuple[str | None, str | None]:
    """The draw and record stamps embedded in an existing page, or (None, None).

    A page on disk has no server, so this is how the next draw learns which page it is
    replacing and which record moment that page showed. A missing or unreadable file, or
    a page written before a stamp existed, reads as None for that stamp, and the new page
    makes no claim it cannot support.
    """
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    return _meta_value(text, DRAWN_META), _meta_value(text, RECORD_META)


def _write_atomic(target: Path, page: str) -> None:
    """Write one page through a private temp file, then replace it whole."""
    temp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temp.write_text(page, encoding="utf-8")
        temp.replace(target)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def write_board(data: BoardData, path: str | Path) -> Path:
    """Draw the page, saying what moved since the page it replaces.

    The old file's stamps are read here, before the write, so `render_board` stays a
    pure function of what it is handed and the page stays one self-contained file. The
    audit-like history page is written beside it (best effort; the board is the
    deliverable and a history write failure must not lose it).
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    previous_draw, previous_record = read_stamps(target)
    page = render_board(data, previous_draw=previous_draw, previous_record=previous_record)
    _write_atomic(target, page)
    try:
        _write_atomic(target.with_name(HISTORY_NAME), render_history(data))
    except OSError:
        pass
    return target
