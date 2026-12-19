"""Git, called directly.

The tool needs four things from git and nothing more: is this tree clean, which
branch is it on, which commit, and put that branch here. Everything else is the
human's business - the tool never commits, pushes or merges. A report is not an
approval, and the diff is read by a person before it goes anywhere.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .errors import GitError

# Branches a new one might reasonably start from, best guess first.
BASE_CANDIDATES = ("main", "master", "trunk", "develop")

DEFAULT_TIMEOUT_S = 120.0


@dataclass(frozen=True)
class CopyState:
    """What one folder currently holds. The whole point is telling folders apart."""

    path: str
    branch: str | None = None
    commit: str | None = None
    dirty: bool = False
    detached: bool = False
    is_repo: bool = True
    main_checkout: bool = False

    def label(self) -> str:
        if not self.is_repo:
            return "not a git repository"
        where = self.branch or ("no branch" if self.detached else "?")
        flags = []
        if self.main_checkout:
            flags.append("the main checkout")
        if self.dirty:
            flags.append("unsaved work")
        marked = f" ({', '.join(flags)})" if flags else ""
        return f"{where} @ {self.commit or 'no commit'}{marked}"


@dataclass(frozen=True)
class WorktreeInfo:
    path: str
    branch: str | None
    commit: str | None
    detached: bool = False
    bare: bool = False

    @property
    def label(self) -> str:
        return self.branch or "(detached)"


@dataclass(frozen=True)
class Identity:
    """The commit identity the crew uses, in every repo it touches.

    A checkout's own config is not trusted: it can name anyone, and one write to
    it reaches every worktree. `env()` overrides that config at the process, so a
    commit made under it is the crew's whatever the file says.
    """

    name: str
    email: str

    def env(self) -> dict[str, str]:
        """Pin git's author and committer, config or not."""
        return {
            "GIT_AUTHOR_NAME": self.name,
            "GIT_AUTHOR_EMAIL": self.email,
            "GIT_COMMITTER_NAME": self.name,
            "GIT_COMMITTER_EMAIL": self.email,
        }


def _clean_path(text: str) -> str:
    # git for Windows can answer with an extended-length prefix.
    if text.startswith("\\\\?\\"):
        return text[4:]
    return text


def run_git(
    cwd: str | Path,
    *args: str,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    env: Mapping[str, str] | None = None,
) -> str:
    """Run git and insist that it worked.

    `env` is merged over the current environment. A commit made with
    `Identity.env()` is the crew's even when the checkout names someone else.
    """
    argv = ["git", *args]
    child_env = {**os.environ, **env} if env else None
    try:
        completed = subprocess.run(
            argv,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            env=child_env,
        )
    except FileNotFoundError as exc:
        raise GitError("cannot run git: it is not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {' '.join(args)} did not finish in {timeout_s:.0f}s") from exc
    except OSError as exc:
        raise GitError(f"cannot run git: {exc}") from exc

    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise GitError(f"git {' '.join(args)} failed in {cwd}: {detail}")
    return completed.stdout


def try_git(
    cwd: str | Path,
    *args: str,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Run git where a failure is an answer, not an error."""
    try:
        return run_git(cwd, *args, timeout_s=timeout_s, env=env)
    except GitError:
        return None


# -- reading ---------------------------------------------------------------


def is_repo(path: str | Path) -> bool:
    answer = try_git(path, "rev-parse", "--is-inside-work-tree")
    return (answer or "").strip() == "true"


def toplevel(path: str | Path) -> str | None:
    answer = try_git(path, "rev-parse", "--show-toplevel")
    if answer is None or not answer.strip():
        return None
    return _clean_path(answer.strip())


def status_entries(path: str | Path) -> list[str]:
    """`git status --porcelain`, one entry per changed or untracked path.

    The one exception is the pane's own `.pi/remote-pi/config.json`, the local
    state the tool writes so a pane joins the relay. Without it, `job open` would
    refuse the space the tool just made as dirty in a repo that does not ignore
    `.pi/`. The exclusion is that exact file: a tracked change anywhere else under
    `.pi/`, and a nested `.pi/`, still show.
    """
    answer = try_git(
        path,
        "status",
        "--porcelain",
        "--",
        ":(exclude).pi/remote-pi/config.json",
    )
    if answer is None:
        return []
    return [line for line in answer.splitlines() if line.strip()]


def is_clean(path: str | Path) -> bool:
    return not status_entries(path)


def current_branch(path: str | Path) -> str | None:
    answer = try_git(path, "rev-parse", "--abbrev-ref", "HEAD")
    if answer is None:
        return None
    name = answer.strip()
    if not name or name == "HEAD":
        return None
    return name


def head_commit(path: str | Path, short: bool = True) -> str | None:
    args = ["rev-parse"]
    if short:
        args.append("--short")
    args.append("HEAD")
    answer = try_git(path, *args)
    if answer is None or not answer.strip():
        return None
    return answer.strip()


def commit_of(path: str | Path, ref: str, short: bool = False) -> str | None:
    args = ["rev-parse"]
    if short:
        args.append("--short")
    args.append(ref)
    answer = try_git(path, *args)
    if answer is None or not answer.strip():
        return None
    return answer.strip()


def resolves(path: str | Path, value: str | None) -> str | None:
    """The full commit a ref or sha names here, or None when this clone has no such object.

    `rev-parse <sha>` echoes a well-formed sha that is not in the object store, so a
    plain rev-parse is not an existence test - printing a repair built on one produced
    `fatal: invalid reference`. `--verify` plus `^{commit}` is the test: it fails when
    the object is absent, and refuses a tree or a blob as well.
    """
    if not value:
        return None
    answer = try_git(path, "rev-parse", "--verify", "--quiet", f"{value}^{{commit}}")
    if answer is None or not answer.strip():
        return None
    return answer.strip()


def is_detached(path: str | Path) -> bool:
    answer = try_git(path, "rev-parse", "--abbrev-ref", "HEAD")
    return answer is not None and answer.strip() == "HEAD"


def count_commits(path: str | Path, rev_range: str) -> int:
    """How many commits are in a range such as `main..HEAD`."""
    answer = try_git(path, "rev-list", "--count", rev_range)
    if answer is None or not answer.strip():
        return 0
    try:
        return int(answer.strip())
    except ValueError:
        return 0


def writer_commits_since(
    path: str | Path,
    passed: str,
    tip: str,
    exclude: str | Sequence[str] | None = None,
) -> int | None:
    """Commits after `passed` that are writer content, not the base coming in.

    `passed..tip` minus the merge commits and minus everything reachable from
    `exclude` (one ref or several, e.g. origin/<base> and origin/main): a forward
    base merge leaves 0, and any writer commit - appended or rewritten - leaves
    more. When `exclude` is None or empty nothing is subtracted, so a missing
    remote-tracking base over-refuses rather than failing open. None when git
    cannot tell.
    """
    args = ["rev-list", "--count", "--no-merges", f"{passed}..{tip}"]
    excludes = [exclude] if isinstance(exclude, str) else list(exclude or ())
    if excludes:
        args += ["--not", *excludes]
    answer = try_git(path, *args)
    if answer is None:
        return None
    try:
        return int(answer.strip())
    except ValueError:
        return None


def is_ancestor(path: str | Path, ancestor: str, descendant: str) -> bool:
    """Is `ancestor` in `descendant`'s history? One `merge-base` call.

    False when either ref is unknown, so a missing ref is never called an ancestor.
    """
    return try_git(path, "merge-base", "--is-ancestor", ancestor, descendant) is not None


def merge_base(path: str | Path, left: str, right: str) -> str | None:
    """The commit two refs last shared, or None when they have no common root.

    This is a branch's true fork point. It is not the base tip when the branch
    already existed before the job was opened.
    """
    answer = try_git(path, "merge-base", left, right)
    if answer is None or not answer.strip():
        return None
    return answer.strip().splitlines()[0].strip()


def is_linked_worktree(path: str | Path) -> bool:
    """True for a worktree made beside the repo, false for the main checkout."""
    git_dir = try_git(path, "rev-parse", "--absolute-git-dir")
    common = try_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not git_dir or not common:
        return False
    return os.path.normcase(git_dir.strip()) != os.path.normcase(common.strip())


def main_checkout(path: str | Path) -> str | None:
    """The folder of the checkout a worktree belongs to, or None when not a repo.

    A linked worktree's git directory is a file pointing at the shared one, so the
    parent of the common directory is the main checkout. A project keeps its MCP
    config there, and a worktree does not carry a copy of it.
    """
    common = try_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common or not common.strip():
        return None
    return str(Path(common.strip()).parent)


def describe_copy(path: str | Path) -> CopyState:
    """Everything needed to tell this folder apart from another agent's folder."""
    target = str(path)
    if not is_repo(path):
        return CopyState(path=target, is_repo=False)
    linked = is_linked_worktree(path)
    return CopyState(
        path=target,
        branch=current_branch(path),
        commit=head_commit(path),
        dirty=not is_clean(path),
        detached=is_detached(path),
        main_checkout=not linked,
    )


def branch_exists(path: str | Path, branch: str) -> bool:
    return try_git(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") is not None


def local_branches(path: str | Path) -> list[str]:
    answer = try_git(path, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    if not answer:
        return []
    return [line.strip() for line in answer.splitlines() if line.strip()]


def has_remote(path: str | Path, remote: str = "origin") -> bool:
    """Is there a remote to fetch from or compare against?"""
    return try_git(path, "remote", "get-url", remote) is not None


def fetch(
    path: str | Path, remote: str = "origin", timeout_s: float = DEFAULT_TIMEOUT_S
) -> bool:
    """Fetch the remote before a base is chosen. False when there is no remote."""
    if not has_remote(path, remote):
        return False
    run_git(path, "fetch", remote, timeout_s=timeout_s)
    return True


def commits_behind(path: str | Path, local: str, remote_ref: str) -> int | None:
    """How many commits `remote_ref` is ahead of `local`.

    None when the remote ref does not exist, so a repo with no remote is never
    reported as stale by accident.
    """
    if try_git(path, "rev-parse", "--verify", "--quiet", remote_ref) is None:
        return None
    return count_commits(path, f"{local}..{remote_ref}")


def branch_behind(path: str | Path, branch: str, remote: str = "origin") -> int | None:
    """How far the local branch is behind its remote-tracking branch."""
    return commits_behind(path, branch, f"refs/remotes/{remote}/{branch}")


def resolve_base(path: str | Path, preferred: str | None = None) -> str:
    """The branch a new branch starts from.

    An explicit name must exist. Otherwise the first of the usual names wins,
    then whatever branch is checked out. Anything else is an error, because
    guessing the base of someone's work is how a branch starts from the wrong
    place.
    """
    if preferred:
        if not branch_exists(path, preferred):
            raise GitError(
                f"no branch {preferred!r} in {path}. "
                f"Known branches: {', '.join(local_branches(path)) or 'none'}"
            )
        return preferred
    for candidate in BASE_CANDIDATES:
        if branch_exists(path, candidate):
            return candidate
    current = current_branch(path)
    if current:
        return current
    raise GitError(f"cannot work out a base branch in {path}; set worktree.base")


def list_worktrees(repo: str | Path) -> list[WorktreeInfo]:
    text = run_git(repo, "worktree", "list", "--porcelain")
    found: list[WorktreeInfo] = []
    block: dict[str, str] = {}
    flags: set[str] = set()

    def flush() -> None:
        if not block and not flags:
            return
        raw_branch = block.get("branch")
        branch = raw_branch[len("refs/heads/") :] if raw_branch else None
        found.append(
            WorktreeInfo(
                path=_clean_path(block.get("worktree", "")),
                branch=branch,
                commit=block.get("HEAD"),
                detached="detached" in flags,
                bare="bare" in flags,
            )
        )

    for line in text.splitlines():
        if not line.strip():
            flush()
            block = {}
            flags = set()
            continue
        key, _, value = line.partition(" ")
        if key in ("detached", "bare", "locked", "prunable"):
            flags.add(key)
        else:
            block[key] = value
    flush()
    return found


# -- writing ---------------------------------------------------------------


def switch_new_branch(path: str | Path, branch: str, base: str) -> None:
    run_git(path, "switch", "-c", branch, base)


def switch_branch(path: str | Path, branch: str) -> None:
    run_git(path, "switch", branch)


def switch_to_commit(path: str | Path, commit: str) -> None:
    """Put a folder on one exact commit, with no branch name on it.

    This is how a reviewer gets the writer's code: the same files, pinned to one
    save, without holding the branch the writer is still using.
    """
    run_git(path, "switch", "--detach", commit)


def detach_at(path: str | Path, ref: str) -> None:
    """Free a folder: no branch name on it, sitting on the current base.

    This is the resting state of a reusable space. A space on a branch is in use;
    a space detached at the base is free for the next piece of work.
    """
    run_git(path, "switch", "--detach", ref)


def unmerged_paths(path: str | Path) -> list[str]:
    """The paths git left conflicted in a merge that is in progress."""
    answer = try_git(path, "diff", "--name-only", "--diff-filter=U", "--")
    if not answer:
        return []
    return [line.strip() for line in answer.splitlines() if line.strip()]


def merge_branch(
    path: str | Path,
    ref: str,
    message: str,
    identity: Identity,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> tuple[bool, list[str]]:
    """Merge one ref into the current branch, under the crew identity.

    Returns (ok, conflicts). On a conflict the merge is aborted before returning,
    so the tree is left clean and no half-merged state is left behind. A conflict
    is never resolved here, and neither `-X ours` nor `-X theirs` is ever passed;
    the writer owns the resolution.
    """
    current = current_branch(path) or "the current branch"
    merged = try_git(
        path,
        "merge",
        "--no-ff",
        "-m",
        message,
        ref,
        timeout_s=timeout_s,
        env=identity.env(),
    )
    if merged is not None:
        return True, []
    # The merge did not finish. If a merge is in progress it conflicted: collect the
    # unmerged paths, abort, and hand them back with the tree clean.
    if try_git(path, "rev-parse", "--verify", "--quiet", "MERGE_HEAD") is None:
        raise GitError(f"could not merge {ref} into {current}")
    conflicts = unmerged_paths(path)
    if try_git(path, "merge", "--abort") is None:
        raise GitError(
            f"merging {ref} into {current} conflicted, and the merge could not be "
            "aborted; the tree may be half-merged and needs a hand."
        )
    return False, conflicts


def branches_containing(path: str | Path, commit: str, remotes: bool = True) -> list[str]:
    """Every branch whose history includes this commit.

    Empty means the commit is reachable from no branch at all - only from some
    folder's HEAD. That is work that will be lost when the folder is reused.

    A detached HEAD shows up in this list as the pseudo-entry `(no branch)`, so
    anything in brackets is not a branch and is dropped.
    """
    args = ["branch", "--contains", commit, "--format=%(refname:short)"]
    if remotes:
        args.insert(1, "-a")
    answer = try_git(path, *args)
    if not answer:
        return []
    return [
        name
        for name in (line.strip() for line in answer.splitlines())
        if name and not name.startswith("(")
    ]


def is_reachable(path: str | Path, commit: str) -> bool:
    """Is this commit held, rather than alive only in one folder's HEAD?"""
    if branches_containing(path, commit):
        return True
    # A held change lives under refs/clowder until its branch is published, so it
    # is reachable too. Without this, the board would call held work stranded.
    held = try_git(
        path, "for-each-ref", "--contains", commit, "--format=%(refname)", "refs/clowder"
    )
    return bool(held and held.strip())


def patch_id(path: str | Path, commit: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str | None:
    """The stable patch-id of one commit's change, or None when it cannot be told.

    Two commits with the same patch-id carry the same change even when a rebase
    gave them different hashes. A merge or an empty commit has no patch-id, and
    the caller is told so rather than guessing.
    """
    shown = try_git(path, "show", "--no-color", "--patch", "--format=commit %H", commit)
    if not shown or not shown.strip():
        return None
    try:
        piped = subprocess.run(
            ["git", "patch-id", "--stable"],
            cwd=str(path),
            input=shown,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
    except OSError:
        return None
    except subprocess.TimeoutExpired:
        return None
    if piped.returncode != 0:
        return None
    lines = piped.stdout.strip().splitlines()
    if not lines:
        return None
    parts = lines[0].split()
    return parts[0] if parts else None


def _parents(path: str | Path, commit: str) -> list[str] | None:
    """A commit's parent hashes, or None when the commit cannot be read."""
    answer = try_git(path, "rev-list", "--parents", "-n", "1", commit)
    if not answer or not answer.strip():
        return None
    return answer.split()[1:]


def _is_empty_change(path: str | Path, commit: str) -> bool | None:
    """Does this commit change no file? None when it cannot be read."""
    changed = try_git(
        path, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", commit
    )
    if changed is None:
        return None
    return not changed.strip()


# What, if anything, is at risk about a commit that is on no branch.
ON_BRANCH = "on_branch"
LOST = "lost"
EMPTY = "empty"
MERGE = "merge"
UNKNOWN = "unknown"


def commit_risk(path: str | Path, commit: str) -> str:
    """Tell a lost change apart from one that only looks lost.

    ON_BRANCH - a branch, a remote or a refs/clowder ref already holds it.
    LOST      - the change is nowhere but this commit: real work at risk.
    EMPTY     - the commit changes no file, so there is nothing to lose.
    MERGE     - a merge; it carries its parents' content, nothing of its own.
    UNKNOWN   - it could not be told: a read failure.

    Two commits with the same patch-id carry the same change even when a rebase
    gave them different hashes, so `LOST` is decided by content, not by hash.
    """
    # Work in full hashes: `git log --all` includes this worktree's HEAD, and a
    # short hash would fail to match itself and be counted as its own content.
    full = commit_of(path, commit) or commit
    if is_reachable(path, full):
        return ON_BRANCH
    parents = _parents(path, full)
    if parents is None:
        return UNKNOWN
    if len(parents) > 1:
        return MERGE
    ident = patch_id(path, full)
    if ident is None:
        if _is_empty_change(path, full) is True:
            return EMPTY
        return UNKNOWN
    subject = try_git(path, "show", "-s", "--format=%s", full)
    if subject is None:
        return UNKNOWN
    subject = subject.strip()
    if not subject:
        return UNKNOWN
    listing = try_git(
        path,
        "log",
        "--all",
        "--no-merges",
        "--fixed-strings",
        f"--grep={subject}",
        "--format=%H",
    )
    if listing is None:
        return UNKNOWN
    for other in listing.splitlines():
        other = other.strip()
        if not other or other == full:
            continue
        if patch_id(path, other) == ident:
            return ON_BRANCH
    return LOST


# The refs a commit's reachability depends on. The fingerprint reads every ref,
# because `commit_risk` does: `is_reachable` reads branches and refs/clowder, and
# its content check runs `git log --all`, which reads the rest. A narrower
# fingerprint would let a ref only the content check reads move without the memo
# noticing, and a stale answer there could hide a genuinely lost commit.
#
# HEAD is deliberately left out. `git log --all` includes it, but in every state
# the tool creates a worktree's HEAD is also on a branch or in refs/clowder, and
# folding HEAD in would drop the memo on every checkout.
RISK_FINGERPRINT_FORMAT = "%(refname) %(objectname)"

# One memo beside the state file, so it travels with the record it describes.
RISK_MEMO_FILENAME = "risk-memo.json"

# A cap, so the memo cannot grow with the record forever. The oldest answers are
# dropped first; a dropped answer costs one recompute and nothing else.
MAX_MEMO_ANSWERS_PER_FOLDER = 1000


def refs_fingerprint(path: str | Path) -> str | None:
    """A cheap hash of the refs that decide whether a commit is reachable.

    One git call. None when it cannot be read, which turns the memo off for that
    folder rather than letting a remembered answer stand unguarded.
    """
    listing = try_git(path, "for-each-ref", f"--format={RISK_FINGERPRINT_FORMAT}")
    if listing is None:
        return None
    return hashlib.sha256(listing.encode("utf-8")).hexdigest()


class RiskMemo:
    """Remember `commit_risk` answers for as long as the refs have not moved.

    The answer is a pure function of the commit and the refs that hold it, so a
    board write asking about 215 tasks that carry 103 commits can do about half
    the work. It is a memo, not a record: the state file stays the truth, and
    losing the memo costs one slow write and nothing else.

    One memo covers one write. Refs cannot move inside a single write, so the
    fingerprint is read once per folder and reused for every task in it; the
    saved fingerprint is what carries the guard from one write to the next. It
    also dedupes inside the write, so two steps sharing a commit are asked of git
    once.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self._answers: dict[str, dict[str, str]] = {}
        self._fingerprints: dict[str, str | None] = {}
        self._stored: dict[str, str | None] = {}
        self._dirty = False

    def load(self) -> None:
        """Read the memo. A missing or unreadable file is a cold memo, not an error."""
        if self.path is None or not self.path.is_file():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except OSError:
            return
        except ValueError:
            return
        repos = payload.get("repos") if isinstance(payload, dict) else None
        if not isinstance(repos, dict):
            return
        for where, entry in repos.items():
            if not isinstance(where, str) or not isinstance(entry, dict):
                continue
            answers = entry.get("answers")
            if not isinstance(answers, dict):
                continue
            self._answers[where] = {
                commit: risk
                for commit, risk in answers.items()
                if isinstance(commit, str) and isinstance(risk, str)
            }
            stored = entry.get("fingerprint")
            self._stored[where] = stored if isinstance(stored, str) else None

    def risk(self, path: str | Path, commit: str) -> str:
        """`commit_risk`, from the memo while the refs say the answer still holds."""
        where = str(path)
        if where not in self._fingerprints:
            self._fingerprints[where] = refs_fingerprint(path)
            if self._stored.get(where) != self._fingerprints[where]:
                # The refs moved, so every answer for this folder is stale.
                if self._answers.get(where):
                    self._dirty = True
                self._answers[where] = {}
                self._stored[where] = self._fingerprints[where]
        remembered = self._answers.setdefault(where, {}).get(commit)
        if remembered is not None:
            return remembered
        answer = commit_risk(path, commit)
        if self._fingerprints[where] is not None:
            # Only remember what a fingerprint can guard.
            self._answers[where][commit] = answer
            self._dirty = True
        return answer

    def save(self) -> None:
        """Write the memo beside the state file, atomically and best effort.

        A memo that cannot be written costs one slow write later, so this never
        raises: the command it follows matters more than the cache.
        """
        if self.path is None or not self._dirty:
            return
        repos: dict[str, dict[str, object]] = {}
        for where, answers in self._answers.items():
            if not answers:
                continue
            kept = dict(list(answers.items())[-MAX_MEMO_ANSWERS_PER_FOLDER:])
            repos[where] = {"fingerprint": self._stored.get(where), "answers": kept}
        payload = {"version": 1, "repos": repos}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_name(self.path.name + ".tmp")
            temp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(temp, self.path)
        except OSError:
            return


def add_worktree(repo: str | Path, target: str | Path, branch: str, base: str) -> None:
    """Add a worktree on `branch`, making the branch from `base` if needed."""
    if branch_exists(repo, branch):
        run_git(repo, "worktree", "add", str(target), branch)
    else:
        run_git(repo, "worktree", "add", "-b", branch, str(target), base)


def add_worktree_free(repo: str | Path, target: str | Path, ref: str) -> None:
    """Add a worktree with no branch name on it: a space, ready to lend out."""
    run_git(repo, "worktree", "add", "--detach", str(target), ref)


def remove_worktree(repo: str | Path, target: str | Path) -> None:
    run_git(repo, "worktree", "remove", str(target))


def move_worktree(path: str | Path, target: str | Path) -> None:
    """Move a linked worktree to a new folder, keeping its branch and its ref.

    The main repo keeps the worktree registered at the new path. The caller has
    already refused a dirty tree and an open job, so nothing is using the folder.

    git runs from the parent, not from inside the worktree: on Windows a folder
    that is a process's current directory cannot be renamed.
    """
    here = Path(path)
    run_git(here.parent, "worktree", "move", str(here), str(target))


def delete_branch(path: str | Path, branch: str) -> None:
    """Delete a merged branch. Refuses on an unmerged one, on purpose."""
    run_git(path, "branch", "-d", branch)


@dataclass(frozen=True)
class CommitAuthorship:
    """Who git says wrote and committed one save."""

    commit: str
    author: str
    author_email: str
    committer: str
    committer_email: str


def foreign_commits(
    path: str | Path,
    rev_range: str,
    identity: Identity,
    *,
    exclude_remote: bool = True,
) -> list[CommitAuthorship]:
    """Commits in `rev_range` not authored and committed as `identity`.

    `exclude_remote` drops anything already on a remote-tracking ref, so a branch
    that merged remote history does not report those old commits as the crew's.
    """
    args = ["log", "--format=%H%x1f%an%x1f%ae%x1f%cn%x1f%ce", rev_range]
    if exclude_remote:
        args += ["--not", "--remotes"]
    answer = run_git(path, *args)
    found: list[CommitAuthorship] = []
    for line in answer.splitlines():
        parts = line.split("\x1f")
        if len(parts) != 5:
            continue
        commit, author, author_email, committer, committer_email = parts
        if (author, author_email) == (identity.name, identity.email) and (
            committer,
            committer_email,
        ) == (identity.name, identity.email):
            continue
        found.append(CommitAuthorship(commit, author, author_email, committer, committer_email))
    return found


def refuse_foreign_authors(
    path: str | Path,
    rev_range: str,
    identity: Identity,
    *,
    exclude_remote: bool = True,
) -> None:
    """Refuse to publish commits that are not the crew's.

    The backstop for the one hole the environment cannot close: a pane made
    before the identity was set, or made by hand. It runs before the push, so a
    foreign author never reaches the remote.
    """
    foreign = foreign_commits(path, rev_range, identity, exclude_remote=exclude_remote)
    if not foreign:
        return
    shown = "; ".join(
        f"{item.commit[:7]} {item.author} <{item.author_email}>" for item in foreign[:5]
    )
    more = f", and {len(foreign) - 5} more" if len(foreign) > 5 else ""
    raise GitError(
        f"refusing to publish {len(foreign)} commit(s) not authored as "
        f"{identity.name} <{identity.email}>: {shown}{more}. The crew's commits must "
        "use the crew's identity. Amend or rebase them under the crew identity, then "
        "publish again."
    )


def refuse_rewritten_base(
    path: str | Path, base_commit: str | None, base: str, remote: str = "origin"
) -> None:
    """Refuse to publish when the job's base is no longer in the remote's <base>.

    A history rewrite replaces the commits a job forked from. The branch can show
    as up to date (behind = 0) and still carry the old history, so a behind-count
    cannot catch it. Ancestry can.

    The local `origin/<base>` ref cannot be trusted: a rewrite that has not been
    fetched still names the old history, and the check would pass. So the remote
    is asked directly with `git ls-remote` - one small round trip that downloads
    nothing - and then the one base branch is fetched so its tip is a local object
    the ancestry test can use. Cost: two round trips, no working-tree change.

    A job with no recorded base commit, a repo with no remote, or a remote with no
    such branch has nothing to prove, so it is not refused.
    """
    if not base_commit:
        return
    if not has_remote(path, remote):
        return
    remote_commit = remote_branch_commit(path, base, remote)
    if remote_commit is None:
        return
    # The ancestry test needs the remote's tip as a local object. Fetch that one
    # branch, then use the tip it reports.
    run_git(path, "fetch", remote, base)
    fetched = try_git(path, "rev-parse", "FETCH_HEAD")
    if fetched and fetched.strip():
        remote_commit = fetched.strip().splitlines()[0].strip()
    if is_ancestor(path, base_commit, remote_commit):
        return
    raise GitError(
        f"refusing to publish: the job's recorded base {base_commit[:7]} is not an "
        f"ancestor of {remote}/{base} ({remote_commit[:7]}). {remote}/{base} was "
        "rewritten after this job forked from it, so publishing would carry the "
        "replaced history back. A rebase does not clear this guard - it reads the "
        "recorded base, not the branch. Only a fresh job, which records the new "
        "base, publishes after a rewrite."
    )


def remote_branch_commit(path: str | Path, base: str, remote: str = "origin") -> str | None:
    """The remote's current tip for one branch, or None when it has none.

    One `git ls-remote` call. It downloads no objects and it does not read the
    local remote-tracking ref, so a rewrite that has not been fetched cannot hide
    behind a stale `origin/<base>`.
    """
    answer = run_git(path, "ls-remote", remote, f"refs/heads/{base}")
    for line in answer.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == f"refs/heads/{base}":
            return parts[0]
    return None


def push_branch(path: str | Path, branch: str, remote: str = "origin") -> None:
    """Publish one branch. The caller has already checked the owner's pass."""
    run_git(path, "push", "-u", remote, branch)


def hold_ref(path: str | Path, name: str, commit: str) -> str:
    """Point a local ref at a saved commit, so it outlives its branch.

    The commit is already in the object store, so the ref costs nothing and holds
    no space. The branch may then be kept or deleted; the commit stays reachable.
    """
    ref = f"refs/clowder/held/{name}"
    run_git(path, "update-ref", ref, commit)
    return ref


def run_command(command: str, cwd: str | Path, timeout_s: float = 900.0) -> None:
    """Run a configured setup command. No shell, so no operators to trip over."""
    parts = shlex.split(command)
    if not parts:
        return
    try:
        completed = subprocess.run(
            parts,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
    except FileNotFoundError as exc:
        raise GitError(f"cannot run {parts[0]!r}: not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"{parts[0]} did not finish in {timeout_s:.0f}s") from exc
    except OSError as exc:
        raise GitError(f"cannot run {parts[0]!r}: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise GitError(f"setup command failed in {cwd}: {detail}")


def github_pr_url(path: str | Path, pr: object) -> str | None:
    """A GitHub pull request URL from a checkout's origin remote, if available.

    Reads the checkout's own `.git/config` rather than starting a git process, so
    the board can render the link on a normal save without paying for a subprocess.
    Non-GitHub remotes and missing configs return None.
    """
    number = str(pr).strip().lstrip("#")
    if not number:
        return None
    try:
        config = Path(path) / ".git" / "config"
        text = config.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    in_origin = False
    url: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            in_origin = line == '[remote "origin"]'
            continue
        if in_origin and line.lower().startswith("url") and "=" in line:
            url = line.split("=", 1)[1].strip()
            break
    if not url:
        return None
    match = re.match(
        r"^(?:https?://github\.com/|git@github\.com:|ssh://git@github\.com/)"
        r"([^/]+)/([^/]+?)(?:\.git)?/?$",
        url,
    )
    if match is None:
        return None
    return f"https://github.com/{match.group(1)}/{match.group(2)}/pull/{number}"
