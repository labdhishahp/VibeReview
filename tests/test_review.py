import json
from pathlib import Path

import httpx
import pytest

from vibereview import llm as llm_mod
from vibereview.llm import Completion, LLMAuthError, LLMError, MockLLM, OpenRouterLLM
from vibereview.review import parse_reply, review_diff

SAMPLE = (Path(__file__).parent / "data" / "sample.diff").read_text()


class ScriptedLLM:
    """Returns a fixed reply per file, keyed by the 'File: <path>' prompt header."""

    def __init__(self, replies):
        self.replies, self.calls = replies, []

    def complete(self, system, user, retries=2):
        path = user.split("\n", 1)[0].removeprefix("File: ")
        self.calls.append(path)
        reply = self.replies.get(path, '{"comments": []}')
        if isinstance(reply, Exception):
            raise reply
        return Completion(reply, prompt_tokens=10, completion_tokens=5)


def comment(line, msg="problem"):
    return {"line": line, "severity": "high", "category": "security", "message": msg}


def test_only_reviewable_files_are_sent_and_invented_lines_dropped():
    llm = ScriptedLLM({"app/users.py": json.dumps({"comments": [comment(12), comment(99)]})})
    result = review_diff(SAMPLE, llm)
    assert llm.calls == ["app/users.py", "src/b.py"]  # deleted and binary files skipped
    assert [(c.path, c.line) for c in result.comments] == [("app/users.py", 12)]
    assert result.prompt_tokens == 20 and result.completion_tokens == 10


def test_bad_reply_or_outage_skips_only_that_file():
    llm = ScriptedLLM({"app/users.py": "I think it looks fine!", "src/b.py": LLMError("busy")})
    result = review_diff(SAMPLE, llm)
    assert result.comments == []
    assert len(result.skipped) == 2


def test_auth_error_stops_the_whole_review():
    llm = ScriptedLLM({"app/users.py": LLMAuthError("rejected")})
    with pytest.raises(LLMAuthError):
        review_diff(SAMPLE, llm)
    assert llm.calls == ["app/users.py"]


def test_parse_reply_tolerates_fences_and_rejects_bad_enums():
    assert parse_reply('```json\n{"comments": []}\n```') == []
    with pytest.raises(Exception):
        parse_reply(json.dumps({"comments": [{**comment(1), "severity": "critical"}]}))


def make_client(handler):
    return OpenRouterLLM("k", "m", "https://x/api", client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_client_does_not_retry_a_rejected_key(monkeypatch):
    calls = []
    monkeypatch.setattr(llm_mod.time, "sleep", lambda s: None)
    client = make_client(lambda req: calls.append(1) or httpx.Response(401))
    with pytest.raises(LLMAuthError):
        client.complete("s", "u")
    assert len(calls) == 1


def test_client_retries_rate_limits_then_succeeds(monkeypatch):
    responses = iter([httpx.Response(429), httpx.Response(200, json={
        "choices": [{"message": {"content": "{}"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 1}})])
    monkeypatch.setattr(llm_mod.time, "sleep", lambda s: None)
    out = make_client(lambda req: next(responses)).complete("s", "u")
    assert (out.text, out.prompt_tokens) == ("{}", 3)


def test_mock_comments_on_first_added_line():
    reply = MockLLM().complete("s", "File: a.py\n\n@@ -1 +1 @@\nL7 + x = 1")
    assert parse_reply(reply.text)[0].line == 7


def file_diff(path, n_added, start=1):
    body = "\n".join(f"+line {i}" for i in range(n_added))
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +{start},{n_added} @@\n{body}\n"


def test_noise_files_ignored_and_source_reviewed_before_tests():
    diff = file_diff("package-lock.json", 5) + file_diff("tests/test_x.py", 9) + file_diff("app/core.py", 2)
    llm = ScriptedLLM({})
    review_diff(diff, llm)
    assert llm.calls == ["app/core.py", "tests/test_x.py"]


def test_budget_skips_are_reported_not_silent():
    diff = file_diff("huge.py", 3000) + file_diff("a.py", 50) + file_diff("b.py", 40)
    llm = ScriptedLLM({})
    result = review_diff(diff, llm, max_total_tokens=200)
    assert llm.calls == ["a.py"]
    assert any(s.startswith("huge.py: change too large") for s in result.skipped)
    assert any(s.startswith("b.py: review budget used up") for s in result.skipped)
