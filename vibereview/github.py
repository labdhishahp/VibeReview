"""The GitHub REST calls VibeReview needs, and the markdown it posts."""

from __future__ import annotations

import time

import httpx
import jwt

from .review import Comment, ReviewResult

API = "https://api.github.com"
SEVERITY_ICON = {"high": "🔴", "medium": "🟠", "low": "🟡"}
SUMMARY_TITLE = "### VibeReview"


class GitHubError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status

    @property
    def retryable(self) -> bool:
        """5xx and rate limits may pass; other 4xx (gone, forbidden, too large) will not."""
        return self.status >= 500 or self.status == 429 or (self.status == 403 and "rate limit" in str(self).lower())


class GitHub:
    def __init__(self, token: str, client: httpx.Client | None = None):
        self.client = client or httpx.Client(timeout=30)
        self.token = token
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _request(self, method: str, path: str, accept: str | None = None, **kw) -> httpx.Response:
        headers = {**self.headers, **({"Accept": accept} if accept else {})}
        r = self.client.request(method, API + path, headers=headers, **kw)
        if r.status_code >= 400:
            raise GitHubError(f"{method} {path} -> {r.status_code}: {r.text[:200]}", r.status_code)
        return r

    def pr(self, repo: str, number: int) -> dict:
        return self._request("GET", f"/repos/{repo}/pulls/{number}").json()

    def pr_diff(self, repo: str, number: int) -> str:
        # GitHub refuses diffs over ~20k lines with 406; the caller reports it, never truncates silently.
        return self._request("GET", f"/repos/{repo}/pulls/{number}", accept="application/vnd.github.diff").text

    def compare_diff(self, repo: str, base: str, head: str) -> str:
        return self._request("GET", f"/repos/{repo}/compare/{base}...{head}", accept="application/vnd.github.diff").text

    def review_comments(self, repo: str, number: int, review_id: int) -> list[dict]:
        """Comments of one review, with their `line`. The per-review endpoint returns a legacy
        shape without `line`, so this filters the PR's comment list (newest first) instead."""
        # shortcut: newest 100 comments of the PR; enough for a review that was just posted.
        comments = self._request("GET", f"/repos/{repo}/pulls/{number}/comments",
                                 params={"per_page": 100, "sort": "created", "direction": "desc"}).json()
        return [c for c in comments if c.get("pull_request_review_id") == review_id]

    def reactions(self, repo: str, comment_id: int) -> list[dict]:
        return self._request("GET", f"/repos/{repo}/pulls/comments/{comment_id}/reactions",
                             params={"per_page": 100}).json()

    def find_review(self, repo: str, number: int, commit_id: str) -> int | None:
        """Our review already on this commit, if any: the guard against posting twice."""
        reviews = self._request("GET", f"/repos/{repo}/pulls/{number}/reviews", params={"per_page": 100}).json()
        return next((r["id"] for r in reviews
                     if r.get("commit_id") == commit_id and (r.get("body") or "").startswith(SUMMARY_TITLE)), None)

    def post_notice(self, repo: str, number: int, commit_id: str, text: str) -> dict:
        payload = {"commit_id": commit_id, "event": "COMMENT", "body": f"{SUMMARY_TITLE}\n{text}"}
        return self._request("POST", f"/repos/{repo}/pulls/{number}/reviews", json=payload).json()

    def post_review(self, repo: str, number: int, commit_id: str, result: ReviewResult) -> dict:
        """One review holding every inline comment: one notification, all-or-nothing.

        If GitHub rejects the inline comments (422, e.g. the PR moved on since the
        diff was fetched), the findings still reach the developer in the summary.
        """
        path = f"/repos/{repo}/pulls/{number}/reviews"
        inline = [{"path": c.path, "line": c.line, "side": "RIGHT", "body": render_comment(c)} for c in result.comments]
        payload = {"commit_id": commit_id, "event": "COMMENT", "body": render_summary(result, inline=True), "comments": inline}
        try:
            return {**self._request("POST", path, json=payload).json(), "inline": bool(inline)}
        except GitHubError as e:
            if e.status != 422 or not inline:
                raise
        fallback = {"commit_id": commit_id, "event": "COMMENT", "body": render_summary(result, inline=False)}
        return {**self._request("POST", path, json=fallback).json(), "inline": False}


def installation_token(app_id: str, private_key: str, installation_id: int, client: httpx.Client | None = None) -> str:
    """Exchange a 10-minute app JWT for a 1-hour token scoped to one installation.

    Nothing long-lived ever touches a repo: the private key signs, GitHub issues
    a short token limited to the repos and permissions the installer granted.
    """
    now = int(time.time())
    # iat 60s in the past absorbs clock drift between us and GitHub.
    app_jwt = jwt.encode({"iat": now - 60, "exp": now + 540, "iss": app_id}, private_key, algorithm="RS256")
    gh = GitHub(app_jwt, client)
    return gh._request("POST", f"/app/installations/{installation_id}/access_tokens").json()["token"]


def render_comment(c: Comment) -> str:
    return f"{SEVERITY_ICON[c.severity]} **{c.category}** ({c.severity}): {c.message}"


def render_summary(result: ReviewResult, inline: bool = False) -> str:
    lines = [SUMMARY_TITLE]
    if not result.comments:
        lines.append("No problems found in the changed lines.")
    elif inline:
        counts = {s: sum(c.severity == s for c in result.comments) for s in SEVERITY_ICON}
        lines.append("Found " + ", ".join(f"{n} {SEVERITY_ICON[s]} {s}" for s, n in counts.items() if n) + " (see inline comments).")
    else:
        lines += [f"- {render_comment(c)} `{c.path}:{c.line}`" for c in result.comments]
    if result.skipped:
        lines.append("\n<details><summary>Not reviewed</summary>\n")
        lines += [f"- `{s.path}`: {s.reason}" for s in result.skipped]
        lines.append("\n</details>")
    return "\n".join(lines)
