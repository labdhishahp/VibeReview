import json
from pathlib import Path

import httpx
import pytest

from vibereview.__main__ import run_action
from vibereview.github import GitHub, GitHubError, render_summary
from vibereview.llm import MockLLM
from vibereview.review import Comment, ReviewResult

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
    assert payload["body"] == body and "`app/users.py:11`" in body


def test_github_errors_are_raised_with_status():
    with pytest.raises(GitHubError, match="422"):
        gh_for(FakeGitHubAPI(review_status=422)).post_review("o/r", 1, "abc", "x")


def test_summary_lists_comments_and_skipped_files():
    result = ReviewResult(
        comments=[Comment(path="a.py", line=3, severity="high", category="bug", message="Off by one.")],
        skipped=["big.py: over budget"],
    )
    body = render_summary(result)
    assert "🔴 **bug** `a.py:3`: Off by one." in body
    assert "big.py: over budget" in body
    assert "No problems found" in render_summary(ReviewResult())
