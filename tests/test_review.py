import json
import re
from pathlib import Path

import httpx
import pytest

from vibereview import llm as llm_mod
from vibereview.llm import Completion, LLMAuthError, LLMError, MockLLM, OpenRouterLLM
from vibereview.review import parse_reply, review_diff

SAMPLE = (Path(__file__).parent / "data" / "sample.diff").read_text()


class ScriptedLLM:
    """Records the files in each call; replies are keyed by the call's first file."""

    def __init__(self, replies):
        self.replies, self.calls = replies, []

    def complete(self, system, user, retries=2):
        paths = re.findall(r"^File: (.+)$", user, re.M)
        self.calls.append(paths)
        reply = self.replies.get(paths[0], '{"comments": []}')
        if isinstance(reply, Exception):
            raise reply
        return Completion(reply, prompt_tokens=10, completion_tokens=5)


def comment(line, path="app/users.py", msg="problem"):
    return {"path": path, "line": line, "severity": "high", "category": "security", "message": msg}


def test_only_reviewable_files_are_sent_and_invented_targets_dropped():
    reply = {"comments": [comment(12), comment(99), comment(1, path="nope.py")]}
    llm = ScriptedLLM({"app/users.py": json.dumps(reply)})
    result = review_diff(SAMPLE, llm)
    assert llm.calls == [["app/users.py", "src/b.py"]]  # one call; deleted and binary files skipped
    assert [(c.path, c.line) for c in result.comments] == [("app/users.py", 12)]
    assert result.prompt_tokens == 10 and result.completion_tokens == 5


@pytest.mark.parametrize("reply", ["I think it looks fine!", LLMError("busy")])
def test_bad_reply_or_outage_reports_the_batch_as_not_reviewed(reply):
    result = review_diff(SAMPLE, ScriptedLLM({"app/users.py": reply}))
    assert result.comments == []
    assert result.unreviewed == ["app/users.py", "src/b.py"] and result.model_failed


def test_auth_error_stops_the_whole_review():
    llm = ScriptedLLM({"app/users.py": LLMAuthError("rejected")})
    with pytest.raises(LLMAuthError):
        review_diff(SAMPLE, llm)
    assert llm.calls == [["app/users.py", "src/b.py"]]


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
    (c,) = parse_reply(MockLLM().complete("s", "File: a.py\n@@ -1 +1 @@\nL7 + x = 1").text)
    assert (c.path, c.line) == ("a.py", 7)


def file_diff(path, n_added, start=1):
    body = "\n".join(f"+line {i}" for i in range(n_added))
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +{start},{n_added} @@\n{body}\n"


def test_noise_files_ignored_and_source_reviewed_before_tests():
    diff = file_diff("package-lock.json", 5) + file_diff("tests/test_x.py", 9) + file_diff("app/core.py", 2)
    llm = ScriptedLLM({})
    review_diff(diff, llm)
    assert llm.calls == [["app/core.py", "tests/test_x.py"]]


def test_budget_skips_are_reported_not_silent():
    diff = file_diff("huge.py", 3000) + file_diff("a.py", 50) + file_diff("b.py", 40)
    llm = ScriptedLLM({})
    result = review_diff(diff, llm, max_total_tokens=200)
    assert llm.calls == [["a.py"]]
    reasons = {s.path: (s.reason, s.transient) for s in result.skipped}
    assert reasons["huge.py"][0].startswith("change too large") and reasons["b.py"][0].startswith("review budget")
    assert not result.model_failed  # size and budget skips are final: retrying would not help


def test_files_are_packed_into_batches_under_the_token_cap():
    diff = "".join(file_diff(f"f{i}.py", 400) for i in range(4))  # ~1.5k tokens each
    llm = ScriptedLLM({})
    review_diff(diff, llm)
    assert sum(len(c) for c in llm.calls) == 4 and len(llm.calls) == 1
    big = "".join(file_diff(f"g{i}.py", 1200) for i in range(4))  # ~4.8k each: one per batch
    llm = ScriptedLLM({})
    review_diff(big, llm)
    assert len(llm.calls) == 4


def test_request_asks_for_json_and_caps_output(monkeypatch):
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    make_client(handler).complete("s", "u")
    assert seen["response_format"] == {"type": "json_object"} and seen["max_tokens"] == 4000
    assert seen["reasoning"]["effort"] == "low"


def test_rate_limit_reason_is_kept_and_retries_are_configurable(monkeypatch):
    calls = []
    monkeypatch.setattr(llm_mod.time, "sleep", lambda s: None)
    client = make_client(lambda req: calls.append(1) or httpx.Response(429, text="temporarily rate-limited upstream"))
    client.retries = 0
    with pytest.raises(LLMError, match="rate-limited upstream"):
        client.complete("s", "u")
    assert len(calls) == 1
