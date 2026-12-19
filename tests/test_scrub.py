import json

from vibereview.diff import parse
from vibereview.review import review_diff

FAKE_GH = "ghp_" + "a" * 36  # built at runtime: no token-shaped literal in the repo
DIFF = '''diff --git a/cfg.py b/cfg.py
--- /dev/null
+++ b/cfg.py
@@ -0,0 +1,4 @@
+API_KEY = "prod-4f9a2c71e8b34d0a9c55e1f7"
+GITHUB = "FAKE_GH"
+password = "changeme"
+timeout = 30
'''.replace("FAKE_GH", FAKE_GH)


class Recorder:
    model = "rec"

    def __init__(self, reply='{"comments": []}'):
        self.prompts, self.reply = [], reply

    def complete(self, system, user, retries=2):
        from vibereview.llm import Completion
        self.prompts.append(user)
        return Completion(self.reply)


def test_secrets_get_a_deterministic_comment_and_never_reach_the_model():
    llm = Recorder()
    result = review_diff(DIFF, llm)
    assert [(c.line, c.severity) for c in result.comments] == [(1, "high"), (2, "high")]  # short "changeme" ignored
    (prompt,) = llm.prompts
    assert "prod-4f9a" not in prompt and FAKE_GH not in prompt
    assert 'L1 + API_KEY = "[REDACTED]"' in prompt and "L4 + timeout = 30" in prompt


def test_model_text_cannot_mention_people():
    reply = json.dumps({"comments": [{"path": "cfg.py", "line": 4, "severity": "low", "category": "bug",
                                      "message": "cc @everyone and @org/team"}]})
    result = review_diff(DIFF, Recorder(reply))
    assert "@everyone" not in result.comments[-1].message and "@​everyone" in result.comments[-1].message


def test_model_comment_on_a_flagged_secret_line_is_suppressed():
    # Regression: the model also flagged the redacted line, so the developer saw two comments.
    reply = json.dumps({"comments": [
        {"path": "cfg.py", "line": 1, "severity": "high", "category": "security", "message": "Hardcoded API key."},
        {"path": "cfg.py", "line": 4, "severity": "low", "category": "bug", "message": "Timeout too short."},
    ]})
    result = review_diff(DIFF, Recorder(reply))
    assert [(c.line, c.message[:12]) for c in result.comments] == [
        (1, "This looks l"), (2, "This looks l"), (4, "Timeout too ")]


def test_suppression_works_across_batches():
    # Two files large enough to land in separate model calls; the secret is in the second batch.
    def new_file(path, n):  # ~4.3 tokens per line
        body = "".join(f"+x{i} = {i}\n" for i in range(n))
        return f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{n} @@\n{body}"
    big = new_file("a.py", 1100) + new_file("b.py", 800)  # a fills batch 1; b and cfg.py go to batch 2
    reply = json.dumps({"comments": [
        {"path": "cfg.py", "line": 1, "severity": "high", "category": "security", "message": "dup"}]})
    llm = Recorder(reply)
    result = review_diff(big + DIFF, llm)
    assert len(llm.prompts) == 2 and "File: cfg.py" in llm.prompts[1]
    assert [c.message for c in result.comments if c.line == 1] == [result.comments[0].message]
    assert "dup" not in [c.message for c in result.comments]


def test_default_model_is_nemotron_and_env_overrides(monkeypatch):
    from vibereview import llm as llm_mod
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-used")  # constructs a client; no request is sent
    monkeypatch.delenv("LLM_MODEL", raising=False)
    assert llm_mod.from_env().model == "nvidia/nemotron-3-ultra-550b-a55b:free"
    monkeypatch.setenv("LLM_MODEL", "z-ai/glm-5.3:free")
    assert llm_mod.from_env().model == "z-ai/glm-5.3:free"
