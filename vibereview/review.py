"""Turn a diff into validated review comments, one model call per file."""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from .diff import FileDiff, parse
from .llm import LLMAuthError, LLMError

PROMPT_VERSION = "v1"

SYSTEM = """You are a senior engineer reviewing one file of a pull request.
Report only real problems in the ADDED lines: bugs, security issues, broken
callers, performance traps, unclear error handling. No style nits, no praise,
no restating the code. If nothing is wrong, return an empty list.

Lines are shown as "L<n> + code" (added), "L<n>   code" (context) and
"      - code" (removed). Comment only on L<n> numbers of added lines.

Reply with JSON only:
{"comments": [{"line": <int>, "severity": "high"|"medium"|"low",
  "category": "bug"|"security"|"performance"|"maintainability",
  "message": "<one or two sentences: the problem and the fix>"}]}"""


class Comment(BaseModel):
    path: str = ""
    line: int
    severity: Literal["high", "medium", "low"]
    category: Literal["bug", "security", "performance", "maintainability"]
    message: str = Field(min_length=1, max_length=1000)


class ModelReply(BaseModel):
    comments: list[Comment]


class ReviewResult(BaseModel):
    comments: list[Comment] = []
    skipped: list[str] = []  # "path: reason", shown to the developer
    prompt_tokens: int = 0
    completion_tokens: int = 0


def build_user_prompt(f: FileDiff) -> str:
    return f"File: {f.path}\n\n" + "\n".join(f.numbered)


def parse_reply(text: str) -> list[Comment]:
    """Extract the JSON object even if the model wrapped it in prose or fences."""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON object in model reply")
    return ModelReply.model_validate(json.loads(m[0])).comments


def review_file(f: FileDiff, llm, result: ReviewResult) -> None:
    try:
        reply = llm.complete(SYSTEM, build_user_prompt(f))
    except LLMAuthError:
        raise  # a bad key fails the whole review; retrying per file would only repeat it
    except LLMError as e:
        result.skipped.append(f"{f.path}: model unavailable ({e})")
        return
    result.prompt_tokens += reply.prompt_tokens
    result.completion_tokens += reply.completion_tokens
    try:
        comments = parse_reply(reply.text)
    except (ValueError, ValidationError):
        result.skipped.append(f"{f.path}: model reply was not valid review JSON")
        return
    for c in comments:
        if c.line in f.added:  # models invent line numbers; GitHub rejects them
            result.comments.append(c.model_copy(update={"path": f.path}))


def review_diff(diff_text: str, llm) -> ReviewResult:
    result = ReviewResult()
    for f in parse(diff_text):
        if f.binary or f.deleted or not f.added:
            continue
        review_file(f, llm, result)
    return result
