"""Parse a unified diff (git format) into per-file changes with new-file line numbers.

GitHub only accepts a review comment on a line that is part of the PR diff, and
the model only sees text. So the parser's job is to give every added line its
real line number in the new file, render the patch with those numbers for the
model, and remember which lines are valid comment targets.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$")
HEADER_B = re.compile(r' ("?)b/(.*)\1$')  # "diff --git a/x b/x", or quoted: "a/x" "b/x"


def unquote(path: str) -> str:
    """git quotes paths with non-ASCII or special characters as C strings: "caf\\303\\251.py"."""
    if len(path) >= 2 and path[0] == path[-1] == '"':
        raw = path[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape")
        return raw.encode("latin-1").decode("utf-8", "replace")
    return path


@dataclass
class FileDiff:
    path: str
    added: dict[int, str] = field(default_factory=dict)  # new-file line -> text
    removed: dict[int, str] = field(default_factory=dict)  # old-file line -> text
    numbered: list[str] = field(default_factory=list)  # patch rendered for the model
    hunk_context: list[str] = field(default_factory=list)  # enclosing function per hunk
    binary: bool = False
    deleted: bool = False


def parse(diff_text: str) -> list[FileDiff]:
    files: list[FileDiff] = []
    current: FileDiff | None = None
    old = new = 0
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            # Fallback path from the header; "+++ b/..." overrides it when present.
            m = HEADER_B.search(line)
            current = FileDiff(path=unquote(f'"{m[2]}"') if m and m[1] else (m[2] if m else line))
            files.append(current)
        elif current is None:
            continue
        elif line.startswith("+++ ") and not current.numbered:
            # Guarded: inside a hunk, "+++ x" is an added line whose text is "++ x".
            target = unquote(line[4:])
            if target == "/dev/null":
                current.deleted = True
            else:
                current.path = target[2:] if target.startswith("b/") else target
        elif line.startswith("Binary files ") and not current.numbered:
            current.binary = True
        elif m := HUNK.match(line):
            old, new = int(m[1]), int(m[2])
            current.numbered.append(line)
            if m[3].strip():
                current.hunk_context.append(m[3].strip())
        elif not current.numbered:
            continue  # index/mode/rename headers before the first hunk
        elif line.startswith("+"):
            current.added[new] = line[1:]
            current.numbered.append(f"L{new} + {line[1:]}")
            new += 1
        elif line.startswith("-"):
            current.removed[old] = line[1:]
            current.numbered.append(f"      - {line[1:]}")
            old += 1
        elif line.startswith("\\"):
            continue  # "\ No newline at end of file"
        else:
            current.numbered.append(f"L{new}   {line[1:]}")
            old += 1
            new += 1
    return files
