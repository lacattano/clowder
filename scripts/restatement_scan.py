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

It reports; it never edits and never fails a build. A hit is a question for a
person: two files may share a phrase on purpose - the redirect skills are copies
of one boilerplate line, the report template is the product surface the tool
checks for, and every skill opens by pointing at the crew skill - and the scan
cannot tell a shared rule from a copied label.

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


def shared(size: int) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in sorted(SKILLS.glob("*/SKILL.md")):
        name = path.parent.name
        for sentence in prose(path):
            for run in runs(sentence, size):
                found.setdefault(run, set()).add(name)
    return {run: files for run, files in found.items() if len(files) > 1}


def twice_in_one_file(size: int) -> dict[str, list[str]]:
    repeated: dict[str, list[str]] = {}
    for path in sorted(SKILLS.glob("*/SKILL.md")):
        counts: dict[str, int] = {}
        for sentence in prose(path):
            for run in runs(sentence, size):
                counts[run] = counts.get(run, 0) + 1
        doubled = sorted(run for run, count in counts.items() if count > 1)
        if doubled:
            repeated[path.parent.name] = doubled
    return repeated


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shingle", type=int, default=SHINGLE, help="words per run")
    args = parser.parse_args(argv)

    doubled = twice_in_one_file(args.shingle)
    print("twice in one file:")
    for name, runs_found in doubled.items():
        for run in runs_found:
            print(f"  {name}: {run!r}")
    if not doubled:
        print("  none")

    hits = shared(args.shingle)
    print("in more than one file:")
    for run in sorted(hits):
        print(f"  {run!r} <- {', '.join(sorted(hits[run]))}")
    print(f"{len(hits)} shared runs of {args.shingle} words", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
