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
