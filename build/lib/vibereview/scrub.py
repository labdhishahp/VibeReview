"""Secrets never reach the model; they get a deterministic comment instead.

A regex is certain where a model is probabilistic, costs nothing, and keeps the
credential out of a third-party API. The model sees the line with the value
replaced, so it still reviews the code around it.
"""

from __future__ import annotations

import re

from .diff import FileDiff

PATTERNS = [
    re.compile(r"AKIA[0-9A-Z]{16}"),  # AWS access key id
    re.compile(r"(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}"),
    re.compile(r"sk-(?:or-|proj-|ant-)?[A-Za-z0-9_-]{20,}"),  # OpenAI / OpenRouter / Anthropic style
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),  # Slack
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    # key = "long literal": the name says secret, the value is not a placeholder
    re.compile(r"""(?i)(?:api[_-]?key|secret|token|passw(?:or)?d)\w*\s*[:=]\s*["']([^"'\s]{12,})["']"""),
]


def redact(text: str) -> str:
    for p in PATTERNS:
        text = p.sub(lambda m: m[0].replace(m[m.lastindex or 0], "[REDACTED]"), text)
    return text


def find_secrets(f: FileDiff) -> list[int]:
    """Redact secrets anywhere in the file's patch (in place); return the added lines that had one.

    Context and removed lines are redacted too, since they also reach the model, but only
    added lines get a comment: the PR did not introduce the others."""
    lines = [n for n, text in f.added.items() if redact(text) != text]
    f.added = {n: redact(t) for n, t in f.added.items()}
    f.removed = {n: redact(t) for n, t in f.removed.items()}
    f.numbered = [redact(row) for row in f.numbered]
    return lines
