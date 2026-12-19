import json
from pathlib import Path

import httpx
import pytest

from vibereview.__main__ import run_action
from vibereview.github import GitHub, GitHubError, render_summary
from vibereview.llm import MockLLM
from vibereview.review import Comment, ReviewResult, Skipped

SAMPLE = (Path(__file__).parent / "data" / "sample.diff").read_text()


class FakeGitHubAPI:
    """Records requests and answers like the GitHub REST API."""

    def __init__(self, diff=SAMPLE, review_status=200):
        self.requests, self.diff, self.review_status = [], diff, review_status

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if req.method == "GET":
            assert req.headers["Accept"] == "application/vnd.github.diff"
            return httpx.Response(200, text=self.diff)
        return httpx.Response(self.review_status, json={"id": 1})

    def posted(self):
        return [json.loads(r.content) for r in self.requests if r.method == "POST"]


def gh_for(api):
    return GitHub("t", client=httpx.Client(transport=httpx.MockTransport(api)))


def test_run_action_fetches_diff_and_posts_one_review(tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7, "head": {"sha": "abc"}}}))
    api = FakeGitHubAPI()
    body = run_action({"GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": "o/r"}, MockLLM(), gh_for(api))
    assert [r.url.path for r in api.requests] == ["/repos/o/r/pulls/7", "/repos/o/r/pulls/7/reviews"]
    (payload,) = api.posted()
    assert payload["commit_id"] == "abc" and payload["event"] == "COMMENT"
    assert [(c["path"], c["line"], c["side"]) for c in payload["comments"]] == [("app/users.py", 11, "RIGHT")]
    assert "see inline comments" in payload["body"] and "`app/users.py:11`" in body


ONE = ReviewResult(comments=[Comment(path="a.py", line=3, severity="high", category="bug", message="Off by one.")])


class RejectInline(FakeGitHubAPI):
    def __call__(self, req):
        self.requests.append(req)
        return httpx.Response(422 if "comments" in json.loads(req.content) else 200, json={"id": 2})


def test_rejected_inline_comments_fall_back_to_summary():
    api = RejectInline()
    gh_for(api).post_review("o/r", 1, "abc", ONE)
    first, second = api.posted()
    assert "comments" in first and "comments" not in second
    assert "`a.py:3`" in second["body"]  # findings still reach the developer


def test_other_github_errors_are_raised():
    with pytest.raises(GitHubError, match="500"):
        gh_for(FakeGitHubAPI(review_status=500)).post_review("o/r", 1, "abc", ONE)


def test_summary_lists_comments_and_skipped_files():
    result = ReviewResult(
        comments=[Comment(path="a.py", line=3, severity="high", category="bug", message="Off by one.")],
        skipped=[Skipped(path="big.py", reason="over budget", transient=False)],
    )
    body = render_summary(result)
    assert "- 🔴 **bug** (high): Off by one. `a.py:3`" in body
    assert "`big.py`: over budget" in body
    assert "No problems found" in render_summary(ReviewResult())



def test_action_mode_greps_the_checked_out_workspace(tmp_path):
    from vibereview.llm import Completion

    (tmp_path / "api.py").write_text("from app.users import create_user\ncreate_user(n, e)\n")
    diff = ("diff --git a/app/users.py b/app/users.py\n--- a/app/users.py\n+++ b/app/users.py\n"
            "@@ -1 +1 @@\n-def create_user(name, email):\n+def create_user(name):\n")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7, "head": {"sha": "abc"}}}))
    prompts = []

    class Rec:
        model = "rec"

        def complete(self, system, user, retries=None):
            prompts.append(user)
            return Completion('{"comments": []}')

    run_action({"GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": "o/r", "GITHUB_WORKSPACE": str(tmp_path)},
               Rec(), gh_for(FakeGitHubAPI(diff=diff)))
    assert "Usages elsewhere:" in prompts[0] and "api.py:2:create_user(n, e)" in prompts[0]
