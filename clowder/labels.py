"""Repair herdr pane labels from the state file.

Herdr does not keep an agent name across a machine shutdown: after restart a
pane can still host its agent, but the agent list shows no name (or a fallback
like "workspace.tab pi"), so `dispatch` and `agent get` by name no longer find
it. The state file already knows which name belongs to which pane (and folder),
because `ensure`, `reset` and `rename` record it under `agents`.

This module compares live herdr panes with that mapping and renames the
mismatched ones through the multiplexer. It never guesses a name from a folder
or a window title: a pane gets a name only when one state record matches its
pane id (preferred) or, failing that, its folder unambiguously. It never renames
a pane to a name another live pane still holds, and it leaves state untouched.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .mux import AgentInfo, Mux, PaneInfo
from .state import StateStore


@dataclass(frozen=True)
class LabelFix:
    """One pane whose label was put back to the state mapping."""

    pane_id: str
    name: str
    previous: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {"pane_id": self.pane_id, "name": self.name, "previous": self.previous}

    def line(self) -> str:
        old = f"was {self.previous}" if self.previous else "was unlabelled"
        return f"{self.pane_id} -> {self.name} ({old})"


@dataclass(frozen=True)
class LabelLeft:
    """One pane that needed a name but could not be repaired."""

    pane_id: str
    expected: str
    reason: str

    def as_dict(self) -> dict[str, object]:
        return {"pane_id": self.pane_id, "expected": self.expected, "reason": self.reason}

    def line(self) -> str:
        return f"{self.pane_id} wanted {self.expected}: {self.reason}"


@dataclass
class LabelRepairReport:
    """What the repair fixed and what it deliberately left alone."""

    fixes: list[LabelFix] = field(default_factory=list)
    left: list[LabelLeft] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.fixes)

    def as_dict(self) -> dict[str, object]:
        return {
            "repaired": [fix.as_dict() for fix in self.fixes],
            "left": [item.as_dict() for item in self.left],
        }

    def lines(self) -> list[str]:
        lines = [f"repaired label: {fix.line()}" for fix in self.fixes]
        lines.extend(f"left label: {item.line()}" for item in self.left)
        return lines


def _norm_path(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return str(Path(value).expanduser().resolve()).casefold()


def _record_parts(
    records: dict[str, dict[str, object]],
) -> list[tuple[str, str | None, str | None]]:
    """(name, pane_id, normalized cwd) for every usable state agent record."""
    out: list[tuple[str, str | None, str | None]] = []
    for key, record in records.items():
        if not isinstance(record, dict):
            continue
        name = str(record.get("name") or key or "").strip()
        if not name:
            continue
        pane = record.get("pane_id")
        pane_id = pane.strip() if isinstance(pane, str) and pane.strip() else None
        out.append((name, pane_id, _norm_path(record.get("cwd"))))
    return out


def expected_labels(
    records: dict[str, dict[str, object]],
    panes: list[PaneInfo],
) -> tuple[dict[str, str], dict[str, str]]:
    """Map live pane id -> expected name, plus panes with conflicting mapping.

    Pane id wins. When no state record names that pane id, a single unclaimed
    state record with the same folder claims the pane, but only if one record
    and one live candidate pane share that folder.
    """
    by_id = {pane.pane_id: pane for pane in panes if pane.pane_id}
    expected: dict[str, str] = {}
    conflicts: dict[str, str] = {}
    claimed: set[str] = set()
    parts = _record_parts(records)

    for name, pane_id, _cwd in parts:
        if not pane_id or pane_id not in by_id:
            continue
        earlier = expected.get(pane_id)
        if earlier is not None and earlier != name:
            conflicts.setdefault(
                pane_id, f"state records {earlier} and {name} both name this pane"
            )
            expected.pop(pane_id, None)
            continue
        if pane_id in conflicts:
            continue
        expected[pane_id] = name
        claimed.add(name)

    # Folder tie-break for state records with no live pane-id match, and for
    # live panes no state record claimed by pane id.
    live_by_cwd: dict[str, list[PaneInfo]] = defaultdict(list)
    for pane in panes:
        key = _norm_path(pane.cwd)
        if key:
            live_by_cwd[key].append(pane)
    unclaimed_by_cwd: dict[str, list[str]] = defaultdict(list)
    for name, _pane_id, cwd in parts:
        if name in claimed or cwd is None:
            continue
        unclaimed_by_cwd[cwd].append(name)

    for cwd, names in unclaimed_by_cwd.items():
        candidates = [
            pane
            for pane in live_by_cwd.get(cwd, [])
            if pane.pane_id in by_id
            and pane.pane_id not in expected
            and pane.pane_id not in conflicts
        ]
        if not candidates:
            continue
        if len(names) != 1:
            for pane in candidates:
                conflicts.setdefault(
                    pane.pane_id,
                    f"state records share this folder: {', '.join(sorted(names))}",
                )
            continue
        if len(candidates) != 1:
            for pane in candidates:
                conflicts.setdefault(
                    pane.pane_id, f"more than one live pane shares folder {cwd}"
                )
            continue
        pane = candidates[0]
        expected[pane.pane_id] = names[0]
        claimed.add(names[0])

    return expected, conflicts


def repair_labels(
    mux: Mux,
    store: StateStore,
    *,
    agents: list[AgentInfo] | None = None,
    panes: list[PaneInfo] | None = None,
) -> LabelRepairReport:
    """Put state agent names back on live herdr panes when they are missing or wrong."""
    records = store.all_agent_records()
    if not records:
        return LabelRepairReport()
    if agents is None:
        agents = mux.list_agents()
    if panes is None:
        panes = mux.list_panes()

    report = LabelRepairReport()
    by_pane = {pane.pane_id: pane for pane in panes if pane.pane_id}
    live_names: dict[str, set[str]] = defaultdict(set)
    current_by_pane: dict[str, set[str]] = defaultdict(set)
    for agent in agents:
        if not agent.pane_id:
            continue
        live_names[agent.name].add(agent.pane_id)
        current_by_pane[agent.pane_id].add(agent.name)

    expected, conflicts = expected_labels(records, panes)
    for pane_id, reason in conflicts.items():
        expected.pop(pane_id, None)
        report.left.append(LabelLeft(pane_id, "one state name", reason))

    pending: list[tuple[str, str, str | None]] = []
    for pane_id, wanted in expected.items():
        pane = by_pane.get(pane_id)
        if pane is None:
            continue
        here = current_by_pane.get(pane_id, set())
        if here == {wanted}:
            continue
        if len(here) > 1:
            report.left.append(
                LabelLeft(
                    pane_id,
                    wanted,
                    f"more than one live agent is on the pane: {', '.join(sorted(here))}",
                )
            )
            continue
        current = next(iter(here), None)
        if current is None:
            # A pane at a shell prompt is not an agent and cannot be renamed by
            # an agent command; wait until herdr detects the agent again.
            detected = (pane.agent_kind or "").strip()
            if not detected:
                report.left.append(
                    LabelLeft(pane_id, wanted, "no agent is detected in the pane")
                )
                continue
        pending.append((pane_id, wanted, current))

    # Apply in passes so a name freed by one rename (for example a swap chain)
    # is usable by the next. A name still held by another live pane is never used.
    while pending:
        progress = False
        remaining: list[tuple[str, str, str | None]] = []
        for pane_id, wanted, current in pending:
            owners = {owner for owner in live_names.get(wanted, set()) if owner != pane_id}
            if owners:
                remaining.append((pane_id, wanted, current))
                continue
            result = mux.rename_agent(pane_id, wanted)
            if not result.ok:
                report.left.append(
                    LabelLeft(pane_id, wanted, f"rename failed: {result.error_text()}")
                )
                current_by_pane.pop(pane_id, None)
                if current:
                    live_names[current].discard(pane_id)
                    if not live_names[current]:
                        live_names.pop(current, None)
                continue
            if current:
                live_names[current].discard(pane_id)
                if not live_names[current]:
                    live_names.pop(current, None)
            live_names[wanted].add(pane_id)
            current_by_pane[pane_id] = {wanted}
            report.fixes.append(LabelFix(pane_id, wanted, current))
            progress = True
        pending = remaining
        if not progress:
            break

    for pane_id, wanted, _current in pending:
        owner_list = sorted(live_names.get(wanted, set()))
        who = ", ".join(owner_list) if owner_list else "another pane"
        report.left.append(LabelLeft(pane_id, wanted, f"name already used by live pane {who}"))

    # Confirm the renames against one fresh live list. A reported success that
    # the multiplexer did not actually apply is not a repair.
    if report.fixes:
        try:
            fresh = mux.list_agents()
        except Exception:  # noqa: BLE001 - keep the rename result when unreadable
            fresh = []
        if fresh:
            fresh_by_pane: dict[str, set[str]] = defaultdict(set)
            for agent in fresh:
                if agent.pane_id:
                    fresh_by_pane[agent.pane_id].add(agent.name)
            confirmed: list[LabelFix] = []
            for fix in report.fixes:
                if fix.name in fresh_by_pane.get(fix.pane_id, set()):
                    confirmed.append(fix)
                else:
                    report.left.append(
                        LabelLeft(
                            fix.pane_id,
                            fix.name,
                            "rename reported success but the live list did not show it",
                        )
                    )
            report.fixes = confirmed

    return report
