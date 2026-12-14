"""Find one rule written twice across the shipped skills.

The owner's rule is one home per rule. Two files holding the same sentence drift,
and the copy nobody looks at becomes the wrong one. The same goes for one file
holding it twice: the map repeated two sentences of the crew skill, in different
words, until the scan found them (job j-0376). This scan is the mechanical check.
It reads the prose of every shipped skill, per paragraph rather than per line so a
hard wrap cannot hide a copy, and prints:

  - each run of words that appears in more than one file;
  - each run of words that appears twice in one file.

    py -3.15 scripts/restatement_scan.py [--shingle N]
    py -3.15 scripts/restatement_scan.py --check [--skills DIR]

It reports; it never edits. A hit is a question for a person: two files may share
a phrase on purpose - the redirect skills are copies of one boilerplate line, the
report template is the product surface the tool checks for, and every skill opens
by pointing at the crew skill - and the scan cannot tell a shared rule from a
copied label. Those few are named in SHARED_ON_PURPOSE; a shared sentence that is
not on that list is a copy.

`--check` fails (exit 1) on two things, and passes (exit 0) on the shipped tree:

  - a whole sentence of MIN_WORDS words or more that appears in two skill files
    and is not named in SHARED_ON_PURPOSE, printed with both file names;
  - a word from FOREIGN_LEVELS, printed with the level it belongs to.

FOREIGN_LEVELS is the owner's level rule made mechanical: tone guidance belongs
to the user-level AGENTS.md and a repo's own rules belong to that repo's AGENTS.md,
so no shipped skill may carry either. It is a short list of phrases, and it cannot
tell an example from a rule - that is why the one worked example that named a repo
now says "a repo of ours". A phrase that is merely reworded is invisible to it.

It ignores frontmatter and fenced code, because a command shown twice is not a
rule written twice. It compares word runs, not meanings: a rule reworded past
N words is invisible to it, so it narrows the reading, it does not replace it.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SKILLS = REPO / "skills"
SHINGLE = 8
MIN_WORDS = 8

# Sentences two files may share on purpose, named. The scan cannot tell a shared
# rule from a copied label, so the exceptions are listed rather than inferred.
SHARED_ON_PURPOSE = (
    ("the pointer heading", "write for the owner not for the crew"),
    ("the crew pointer", "read them there this skill does not repeat them"),
    ("the redirect skills", "this file is a redirect kept so the old command still resolves"),
    ("the redirect skills", "follow that file take no rule from this one"),
)

# Words no shipped skill may carry, by the level that owns them. Tone belongs to
# the user-level AGENTS.md; a repo's rules belong to that repo's AGENTS.md. Short
# on purpose, and it cannot tell an example from a rule.
FOREIGN_LEVELS = (
    ("tone", "150 words"),
    ("tone", "banned words"),
    ("tone", "ASD-STE100"),
    ("tone", "bold signposts"),
    ("tone", "no emoji"),
    ("repo", "TanCat"),
    ("repo", "AI-Playwright"),
    ("repo", "cat-tan-trading"),
)


def skill_files(root: Path | None = None) -> list[Path]:
    return sorted((root or SKILLS).glob("*/SKILL.md"))


def flatten(text: str) -> str:
    """The words of a phrase, normalised the way a sentence key is."""
    return " ".join(words(text))


def prose(path: Path) -> list[str]:
    """The sentences of a SKILL.md, with frontmatter and code fences removed.

        A paragraph is read whole, not line by line: these files are hard-wrapped, and
    the copy nobody looks at is the one whose sentence was split across two lines.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    if lines and lines[0].strip() == "---":
        for index, line in enumerate(lines[1:], 1):
            if line.strip() == "---":
                lines = lines[index + 1 :]
                break
    paragraphs: list[str] = []
    current: list[str] = []

    def flush() -> None:
        if current:
            paragraphs.append(" ".join(current))
            current.clear()

    fenced = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            fenced = not fenced
            flush()
            continue
        if fenced:
            continue
        if not stripped:
            flush()
        elif stripped.startswith("#"):
            flush()
            paragraphs.append(stripped.lstrip("# "))
        else:
            current.append(stripped.lstrip("-* ").strip())
    flush()

    sentences: list[str] = []
    for paragraph in paragraphs:
        for part in re.split(r"(?<=[.!?])\s+", paragraph):
            if part.strip():
                sentences.append(part.strip())
    return sentences


def words(sentence: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", sentence.lower())


def runs(sentence: str, size: int) -> set[str]:
    tokens = words(sentence)
    if len(tokens) < size + 2:
        return set()
    return {" ".join(tokens[i : i + size]) for i in range(len(tokens) - size + 1)}


def shared(size: int, root: Path | None = None) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in skill_files(root):
        name = path.parent.name
        for sentence in prose(path):
            for run in runs(sentence, size):
                found.setdefault(run, set()).add(name)
    return {run: files for run, files in found.items() if len(files) > 1}


def twice_in_one_file(size: int, root: Path | None = None) -> dict[str, list[str]]:
    repeated: dict[str, list[str]] = {}
    for path in skill_files(root):
        counts: dict[str, int] = {}
        for sentence in prose(path):
            for run in runs(sentence, size):
                counts[run] = counts.get(run, 0) + 1
        doubled = sorted(run for run, count in counts.items() if count > 1)
        if doubled:
            repeated[path.parent.name] = doubled
    return repeated


def shared_sentences(root: Path | None = None) -> dict[str, set[str]]:
    """Whole sentences of MIN_WORDS or more that appear in more than one skill."""
    seen: dict[str, set[str]] = {}
    for path in skill_files(root):
        for sentence in prose(path):
            key = flatten(sentence)
            if len(key.split()) >= MIN_WORDS:
                seen.setdefault(key, set()).add(path.parent.name)
    return {key: files for key, files in seen.items() if len(files) > 1}


def allowed(key: str) -> str | None:
    """The name of the exception this shared sentence falls under, if any."""
    for name, phrase in SHARED_ON_PURPOSE:
        if flatten(phrase) in key:
            return name
    return None


def foreign(root: Path | None = None) -> list[tuple[str, str, str]]:
    """Every phrase from another level a skill carries: (level, phrase, file)."""
    found: list[tuple[str, str, str]] = []
    for path in skill_files(root):
        text = flatten(path.read_text(encoding="utf-8"))
        for level, phrase in FOREIGN_LEVELS:
            if flatten(phrase) in text:
                found.append((level, phrase, path.parent.name))
    return found


def check(root: Path | None = None) -> list[str]:
    """What --check fails on: copied rules and words from another level."""
    problems: list[str] = []
    for key, files in sorted(shared_sentences(root).items()):
        name = allowed(key)
        if name is None:
            problems.append(
                f"shared sentence <- {', '.join(sorted(files))}: {key!r} "
                "(name it in SHARED_ON_PURPOSE if it is a label, not a rule)"
            )
    for level, phrase, name in foreign(root):
        problems.append(f"{level} phrase {phrase!r} in {name}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shingle", type=int, default=SHINGLE, help="words per run")
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail on a copied rule or a word from another level",
    )
    parser.add_argument(
        "--skills", metavar="DIR", help="read the skills under DIR, not this checkout's"
    )
    args = parser.parse_args(argv)
    root = Path(args.skills) if args.skills else None

    if args.check:
        problems = check(root)
        if problems:
            for problem in problems:
                print(f"!! {problem}")
            print(f"{len(problems)} problem(s)", file=sys.stderr)
            return 1
        print("no copied rule and no word from another level")
        return 0

    doubled = twice_in_one_file(args.shingle, root)
    print("twice in one file:")
    for name, runs_found in doubled.items():
        for run in runs_found:
            print(f"  {name}: {run!r}")
    if not doubled:
        print("  none")

    hits = shared(args.shingle, root)
    print("in more than one file:")
    for run in sorted(hits):
        print(f"  {run!r} <- {', '.join(sorted(hits[run]))}")
    print(f"{len(hits)} shared runs of {args.shingle} words", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
