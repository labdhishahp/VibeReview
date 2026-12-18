"""Code outside the diff that the diff affects: where changed functions are used.

A diff-only reviewer cannot see that removing a parameter breaks a caller in
another file. For each function or class the diff defines or touches, this finds
its usages with `git grep` and hands a few of them to the model as read-only
context. Plain grep, not a code index: no build step, any language, and the
model is good at discarding the odd false match.
"""

from __future__ import annotations

import base64
import re
import subprocess
from pathlib import Path

from .diff import FileDiff

DEFINITION = re.compile(
    r"^\s*(?:async\s+)?(?:def|class|function|func|fn)\s+([A-Za-z_]\w*)"
    r"|^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_]\w*)\s*=\s*(?:async\s*)?(?:\(|function)"
)
MAX_NAMES = 5  # per file
MAX_HITS = 5  # per name
MAX_CHARS = 1_500  # per file: context must not crowd out the diff itself


def changed_symbols(f: FileDiff) -> list[str]:
    lines = [*f.added.values(), *f.removed.values(), *f.hunk_context]
    names = []
    for line in lines:
        m = DEFINITION.match(line)
        name = m and (m[1] or m[2])
        if name and len(name) > 2 and not name.startswith("__") and name not in names:
            names.append(name)
    return names[:MAX_NAMES]


def usages(repo_dir: str, name: str, exclude_path: str) -> list[str]:
    # --no-index: works on any directory, checked out or not; -I skips binaries.
    out = subprocess.run(
        ["git", "grep", "--no-index", "-n", "-I", "-w", "-F", name],
        cwd=repo_dir, capture_output=True, text=True, timeout=15,
    )
    hits = [h for h in out.stdout.splitlines() if not h.startswith(exclude_path + ":")]
    return [h[:200] for h in hits[:MAX_HITS]]


def caller_context(repo_dir: str, files: list[FileDiff]) -> dict[str, str]:
    context = {}
    for f in files:
        lines = []
        for name in changed_symbols(f):
            lines += [f"[{name}] {hit}" for hit in usages(repo_dir, name, f.path)]
        text = "\n".join(lines)[:MAX_CHARS]
        if text:
            context[f.path] = text
    return context


def checkout(repo: str, sha: str, token: str, dest: str) -> None:
    """Shallow-fetch exactly one commit. The token goes in a header, never the URL,
    so it cannot leak through error messages, process lists or .git/config."""
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    git = ["git", "-C", dest]
    Path(dest).mkdir(parents=True, exist_ok=True)
    for cmd in (
        [*git, "init", "-q"],
        [*git, "-c", f"http.extraHeader=Authorization: Basic {auth}", "fetch", "-q", "--depth", "1",
         "--no-tags", f"https://github.com/{repo}.git", sha],
        [*git, "checkout", "-q", "FETCH_HEAD"],
    ):
        # shortcut: a full shallow checkout per review; cache by sha if repos get large.
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
