"""The GitHub REST calls VibeReview needs, and the markdown it posts."""

from __future__ import annotations

import httpx

from .review import ReviewResult

API = "https://api.github.com"
SEVERITY_ICON = {"high": "🔴", "medium": "🟠", "low": "🟡"}


class GitHubError(Exception):
    pass


class GitHub:
    def __init__(self, token: str, client: httpx.Client | None = None):
        self.client = client or httpx.Client(timeout=30)
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _request(self, method: str, path: str, accept: str | None = None, **kw) -> httpx.Response:
        headers = {**self.headers, **({"Accept": accept} if accept else {})}
        r = self.client.request(method, API + path, headers=headers, **kw)
        if r.status_code >= 400:
            raise GitHubError(f"{method} {path} -> {r.status_code}: {r.text[:200]}")
        return r

    def pr_diff(self, repo: str, number: int) -> str:
        # GitHub refuses diffs over ~20k lines with 406; the caller reports it, never truncates silently.
        return self._request("GET", f"/repos/{repo}/pulls/{number}", accept="application/vnd.github.diff").text

    def post_review(self, repo: str, number: int, commit_id: str, body: str) -> dict:
        payload = {"commit_id": commit_id, "event": "COMMENT", "body": body}
        return self._request("POST", f"/repos/{repo}/pulls/{number}/reviews", json=payload).json()


def render_summary(result: ReviewResult) -> str:
    lines = ["### VibeReview"]
    if not result.comments:
        lines.append("No problems found in the changed lines.")
    for c in result.comments:
        lines.append(f"- {SEVERITY_ICON[c.severity]} **{c.category}** `{c.path}:{c.line}`: {c.message}")
    if result.skipped:
        lines.append("\n<details><summary>Not reviewed</summary>\n")
        lines += [f"- {s}" for s in result.skipped]
        lines.append("\n</details>")
    return "\n".join(lines)
