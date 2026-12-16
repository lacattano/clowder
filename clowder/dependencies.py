"""Open dependency pull requests, read from GitHub where the owner already looks.

Open Dependabot pull requests are work waiting on a repo, and nothing in the record
knows they exist. Reading them where the owner already looks - the board and
`clowder inbox` - makes a red dependency bump visible instead of waiting for someone
to find it by hand.

This module is the reader and the plain wording. The board and inbox render what it
returns, so neither one calls GitHub itself. Every failure - no gh, no network, not
signed in, a malformed answer - comes back as one sentence in `error`, never as an
exception: a board that cannot read GitHub still draws the rest of the record.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .timeutil import human_age, to_epoch

# The fields the reader needs from `gh pr list`. Requested once per repo, not once
# per pull request, and the whole read is cached for a board draw by the caller.
GH_FIELDS = "number,title,url,author,headRefName,createdAt,statusCheckRollup,state"
GH_TIMEOUT_S = 15.0
GH_LIMIT = 100

# Check conclusions and status states that mean the check is red. Pending and
# skipped checks are not failures.
FAILURE_CONCLUSIONS = frozenset(
    {
        "ACTION_REQUIRED",
        "CANCELLED",
        "ERROR",
        "FAILURE",
        "STARTUP_FAILURE",
        "STALE",
        "TIMED_OUT",
    }
)
FAILURE_STATES = frozenset({"ERROR", "FAILURE"})

DEPENDABOT_LOGINS = frozenset({"dependabot", "dependabot[bot]", "app/dependabot"})
DEPENDABOT_PREFIX = "dependabot/"


@dataclass(frozen=True)
class PullRequest:
    """One open Dependabot pull request, with the check that is red."""

    repo: str
    number: int
    title: str
    url: str = ""
    branch: str = ""
    author: str = ""
    created_at: str | None = None
    failing_check: str | None = None
    red_since: str | None = None

    @property
    def is_red(self) -> bool:
        return bool(self.failing_check)

    def red_seconds(self, now: float | None = None) -> float | None:
        """How long the pull request has been red, or None when it is not red."""
        if not self.red_since:
            return None
        began = to_epoch(self.red_since)
        if began is None:
            return None
        moment = time.time() if now is None else now
        return max(0.0, moment - began)

    def red_age(self, now: float | None = None) -> str:
        """A short duration such as 14d, or unknown when no moment was recorded."""
        seconds = self.red_seconds(now)
        return "unknown" if seconds is None else human_age(seconds)

    def line(self, now: float | None = None) -> str:
        """One plain line: the PR, its failing check, and how long it has been red."""
        what = f"PR #{self.number} in {self.repo} - {self.title}"
        if self.failing_check:
            return f"{what} - {self.failing_check} failing, red for {self.red_age(now)}"
        return f"{what} - no check is failing"


@dataclass(frozen=True)
class DependencyReport:
    """What the reader found, or the one sentence saying why it could not read.

    `error` is set only when no repo could be read. `note` carries a partial
    failure beside the pull requests that were read, so one unreadable repo does
    not hide the others.
    """

    pull_requests: tuple[PullRequest, ...] = ()
    error: str | None = None
    note: str | None = None

    def __post_init__(self) -> None:
        if len(self.pull_requests) > 1:
            object.__setattr__(
                self, "pull_requests", tuple(_sort_oldest_first(self.pull_requests))
            )

    @property
    def available(self) -> bool:
        return self.error is None

    @property
    def count(self) -> int:
        return len(self.pull_requests)


def _sentence(reason: str) -> str:
    """One sentence, with no newline, naming GitHub as the source that failed."""
    text = " ".join(str(reason).split()).strip(" .")
    text = text.replace(". ", "; ")
    return f"Could not read GitHub pull requests: {text}."


def unavailable(reason: str) -> DependencyReport:
    """The one-sentence report used when the caller cannot even try to read."""
    return DependencyReport(error=_sentence(reason))


def _failure_reason(text: str | None, code: int | None = None) -> str:
    """A short human reason from gh's own error text."""
    flat = " ".join((text or "").split())
    lower = flat.lower()
    if any(
        marker in lower
        for marker in (
            "auth login",
            "not logged",
            "login required",
            "not authenticated",
            "unauthenticated",
            "authentication required",
            "bad credentials",
            "http 401",
            "401 unauthorized",
            "requires authentication",
        )
    ):
        return "gh is not signed in to GitHub (run gh auth login)"
    if any(
        marker in lower
        for marker in (
            "dial tcp",
            "no such host",
            "i/o timeout",
            "connection refused",
            "connection reset",
            "network is unreachable",
            "network",
            "timed out",
            "timeout",
            "tls handshake",
            "proxyconnect",
            "no route to host",
            "temporary failure",
        )
    ):
        return "could not reach GitHub"
    if "no git remotes found" in lower or "none of the git remotes" in lower:
        return "the repo has no GitHub remote"
    if flat:
        return flat if len(flat) <= 160 else flat[:156] + "..."
    if code is not None:
        return f"gh exited with code {code}"
    return "gh failed"


def _run_gh(
    argv: list[str], cwd: str | Path, timeout_s: float
) -> subprocess.CompletedProcess[str]:
    """Run gh without prompting, with a hard timeout so a board draw cannot hang."""
    env = dict(os.environ)
    env.setdefault("GH_PROMPT_DISABLED", "1")
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return subprocess.run(
        argv,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        env=env,
    )


GhRunner = Callable[[list[str], Path, float], subprocess.CompletedProcess[str]]


def gh_command() -> list[str]:
    """The one gh invocation used per served repo."""
    return [
        "gh",
        "pr",
        "list",
        "--state",
        "open",
        "--limit",
        str(GH_LIMIT),
        "--json",
        GH_FIELDS,
    ]


def is_dependabot(item: Mapping[str, object]) -> bool:
    """Is this pull request opened by Dependabot?"""
    author = item.get("author")
    login = ""
    if isinstance(author, Mapping):
        login = str(author.get("login") or "")
    elif isinstance(author, str):
        login = author
    login = login.strip().lower()
    if login in DEPENDABOT_LOGINS or "dependabot" in login:
        return True
    branch = str(item.get("headRefName") or "").strip().lower()
    return branch.startswith(DEPENDABOT_PREFIX)


def _is_open(item: Mapping[str, object]) -> bool:
    state = item.get("state")
    if state is None or str(state).strip() == "":
        return True  # gh pr list --state open is the query; the fixture may omit it
    return str(state).strip().upper() == "OPEN"


def _failing_checks(item: Mapping[str, object]) -> list[tuple[str, str | None]]:
    """Every failing check on the pull request, with when it started or failed."""
    rollup = item.get("statusCheckRollup")
    if not isinstance(rollup, list):
        return []
    failed: list[tuple[str, str | None]] = []
    for check in rollup:
        if not isinstance(check, Mapping):
            continue
        conclusion = str(check.get("conclusion") or "").strip().upper()
        state = str(check.get("state") or "").strip().upper()
        if conclusion not in FAILURE_CONCLUSIONS and state not in FAILURE_STATES:
            continue
        name = (
            check.get("name")
            or check.get("context")
            or check.get("workflowName")
            or check.get("__typename")
            or "a check"
        )
        when = check.get("completedAt") or check.get("startedAt") or check.get("createdAt")
        failed.append((str(name), str(when) if when else None))
    return failed


def _earliest(moments: Sequence[str]) -> str | None:
    stamped = [
        (to_epoch(moment), moment)
        for moment in moments
        if moment and to_epoch(moment) is not None
    ]
    if stamped:
        return min(stamped, key=lambda pair: pair[0] or 0.0)[1]
    present = [moment for moment in moments if moment]
    return present[0] if present else None


def pull_request_from(item: Mapping[str, object], repo: str) -> PullRequest:
    """One pull request record from one `gh pr list --json` item."""
    author = item.get("author")
    login = ""
    if isinstance(author, Mapping):
        login = str(author.get("login") or "")
    elif isinstance(author, str):
        login = author
    created = str(item.get("createdAt") or "") or None
    failed = _failing_checks(item)
    names = list(dict.fromkeys(name for name, _ in failed))
    failing_check = ", ".join(names) if names else None
    red_since = _earliest([when for _, when in failed if when]) if failed else None
    if failing_check and red_since is None:
        red_since = created
    number_raw = item.get("number")
    try:
        number = int(str(number_raw)) if number_raw is not None else 0
    except TypeError, ValueError:
        number = 0
    return PullRequest(
        repo=repo,
        number=number,
        title=str(item.get("title") or ""),
        url=str(item.get("url") or ""),
        branch=str(item.get("headRefName") or ""),
        author=login,
        created_at=created,
        failing_check=failing_check,
        red_since=red_since,
    )


def parse_gh_list(text: str, repo: str) -> list[PullRequest]:
    """Parse one repo's `gh pr list --json` output into open Dependabot PRs."""
    payload = json.loads(text or "[]")
    if not isinstance(payload, list):
        raise ValueError("gh returned a non-list JSON payload")
    found: list[PullRequest] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        if not _is_open(item) or not is_dependabot(item):
            continue
        found.append(pull_request_from(item, repo))
    return found


def _sort_oldest_first(pull_requests: Sequence[PullRequest]) -> list[PullRequest]:
    def key(pr: PullRequest) -> tuple[float, str, int]:
        moment = to_epoch(pr.created_at) or to_epoch(pr.red_since)
        return (
            moment if moment is not None else float("inf"),
            pr.repo.lower(),
            pr.number,
        )

    return sorted(pull_requests, key=key)


def _repo_pairs(
    repos: Sequence[str | Path] | Mapping[str, str | Path],
) -> list[tuple[str, Path]]:
    if isinstance(repos, Mapping):
        return [(str(name), Path(path)) for name, path in repos.items()]
    pairs: list[tuple[str, Path]] = []
    for value in repos:
        path = Path(str(value))
        pairs.append((path.name, path))
    return pairs


def read_open(
    repos: Sequence[str | Path] | Mapping[str, str | Path],
    *,
    runner: GhRunner | None = None,
    timeout_s: float = GH_TIMEOUT_S,
) -> DependencyReport:
    """Read open Dependabot pull requests from every repo given, oldest first.

    One gh process per repo. Every failure is caught and returned as one sentence,
    never raised, so a board draw still completes when GitHub cannot be read.
    """
    pairs = _repo_pairs(repos)
    if not pairs:
        return DependencyReport(error=_sentence("no repo with a GitHub remote is available"))
    run = runner or _run_gh
    command = gh_command()
    found: list[PullRequest] = []
    failures: list[tuple[str, str]] = []
    successes = 0
    for name, path in pairs:
        try:
            completed = run(command, path, timeout_s)
        except FileNotFoundError:
            return DependencyReport(error=_sentence("gh is not installed"))
        except subprocess.TimeoutExpired:
            failures.append((name, f"gh did not answer in {timeout_s:.0f}s"))
            continue
        except OSError as exc:
            failures.append((name, str(exc)))
            continue
        code = int(getattr(completed, "returncode", 1))
        stdout = str(getattr(completed, "stdout", "") or "")
        stderr = str(getattr(completed, "stderr", "") or "")
        if code != 0:
            failures.append((name, _failure_reason(stderr or stdout, code)))
            continue
        try:
            parsed = parse_gh_list(stdout, name)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            failures.append((name, f"gh returned an unreadable answer ({exc})"))
            continue
        successes += 1
        found.extend(parsed)

    if failures and successes == 0:
        reasons = list(dict.fromkeys(reason for _, reason in failures))
        if len(failures) == 1:
            return DependencyReport(error=_sentence(reasons[0]))
        return DependencyReport(
            error=_sentence(f"{len(failures)} repos could not be read ({'; '.join(reasons)})")
        )
    note = None
    if failures:
        details = ", ".join(f"{name} ({reason})" for name, reason in failures)
        note = _sentence(f"some repos could not be read: {details}")
    return DependencyReport(
        pull_requests=tuple(_sort_oldest_first(found)),
        note=note,
    )


def report_lines(report: DependencyReport, *, now: float | None = None) -> list[str]:
    """The plain lines both the board text and inbox use, oldest first."""
    if report.error:
        return [report.error]
    if not report.pull_requests:
        lines = ["No open dependency pull requests."]
        if report.note:
            lines.append(report.note)
        return lines
    lines = [pr.line(now) for pr in report.pull_requests]
    if report.note:
        lines.append(report.note)
    return lines


def report_dict(report: DependencyReport) -> dict[str, object]:
    """The report as JSON data for machine readers."""
    return {
        "pull_requests": [
            {
                "repo": pr.repo,
                "number": pr.number,
                "title": pr.title,
                "url": pr.url,
                "branch": pr.branch,
                "author": pr.author,
                "created_at": pr.created_at,
                "failing_check": pr.failing_check,
                "red_since": pr.red_since,
                "red_age_seconds": pr.red_seconds(),
                "line": pr.line(),
            }
            for pr in report.pull_requests
        ],
        "count": report.count,
        "error": report.error,
        "note": report.note,
    }


def save_cache(path: str | Path, report: DependencyReport) -> None:
    """Remember the last read beside the state, for board redraws with no network."""
    payload: dict[str, object] = {
        "pull_requests": [
            {
                "repo": pr.repo,
                "number": pr.number,
                "title": pr.title,
                "url": pr.url,
                "branch": pr.branch,
                "author": pr.author,
                "created_at": pr.created_at,
                "failing_check": pr.failing_check,
                "red_since": pr.red_since,
            }
            for pr in report.pull_requests
        ],
        "error": report.error,
        "note": report.note,
    }
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        temp.replace(target)
    except OSError:
        pass


def load_cache(path: str | Path) -> DependencyReport | None:
    """The last cached read, or None when there is none or it is unreadable."""
    target = Path(path)
    if not target.is_file():
        return None
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    raw = payload.get("pull_requests")
    items: list[PullRequest] = []
    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            try:
                items.append(
                    PullRequest(
                        repo=str(entry.get("repo") or ""),
                        number=int(str(entry.get("number") or 0)),
                        title=str(entry.get("title") or ""),
                        url=str(entry.get("url") or ""),
                        branch=str(entry.get("branch") or ""),
                        author=str(entry.get("author") or ""),
                        created_at=str(entry.get("created_at") or "") or None,
                        failing_check=str(entry.get("failing_check") or "") or None,
                        red_since=str(entry.get("red_since") or "") or None,
                    )
                )
            except TypeError, ValueError:
                continue
    error = payload.get("error")
    note = payload.get("note")
    return DependencyReport(
        pull_requests=tuple(items),
        error=str(error) if error else None,
        note=str(note) if note else None,
    )
