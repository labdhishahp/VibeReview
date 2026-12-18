"""Worker: claim a job, review the PR, post the result, record the outcome.

Run several workers safely: SKIP LOCKED gives each job to exactly one of them,
and a worker that dies mid-review loses its lease so another picks the job up.
"""

from __future__ import annotations

import logging
import os
import time

import httpx

from . import db
from .github import GitHub, GitHubError, installation_token
from .llm import LLMAuthError, LLMError
from .review import review_diff

log = logging.getLogger("vibereview.worker")
TOKEN_TTL = 50 * 60  # installation tokens live 60 min; refresh early


class TokenCache:
    def __init__(self, app_id: str, private_key: str):
        self.app_id, self.private_key, self.tokens = app_id, private_key, {}

    def github(self, installation_id: int) -> GitHub:
        token, expires = self.tokens.get(installation_id, ("", 0.0))
        if time.monotonic() > expires:
            token = installation_token(self.app_id, self.private_key, installation_id)
            self.tokens[installation_id] = (token, time.monotonic() + TOKEN_TTL)
        return GitHub(token)


def process(job: db.Job, gh: GitHub, llm) -> str | None:
    """Review one PR. Returns a note when the job ended without posting."""
    pr = gh.pr(job.repo, job.pr)
    if pr["head"]["sha"] != job.head_sha:
        # A newer push has its own job; this diff would not match this commit's lines.
        return "superseded by a newer commit"
    if pr["state"] != "open":
        return "pull request no longer open"
    result = review_diff(gh.pr_diff(job.repo, job.pr), llm)
    gh.post_review(job.repo, job.pr, job.head_sha, result)
    return None


def run_once(conn, github_for, llm) -> bool:
    """Process one job if there is one. Returns False when the queue is empty."""
    job = db.claim(conn)
    if job is None:
        return False
    log.info("job %s: %s#%s @ %s (attempt %s)", job.id, job.repo, job.pr, job.head_sha[:7], job.attempts)
    try:
        note = process(job, github_for(job.installation_id), llm)
    except LLMAuthError as e:
        db.fail(conn, job, str(e), retry=False)
        raise  # a rejected key fails every job: stop the worker instead of burning the queue
    except (GitHubError, LLMError, httpx.HTTPError) as e:
        db.fail(conn, job, str(e)[:500], retry=True)
        log.warning("job %s failed: %s", job.id, e)
    except Exception as e:  # a bug: record it, never retry a deterministic crash
        db.fail(conn, job, f"internal error: {e!r}"[:500], retry=False)
        log.exception("job %s crashed", job.id)
    else:
        db.finish(conn, job.id, note)
    return True


def run_forever(llm, poll_seconds: float = 5.0) -> None:
    key = os.environ["GITHUB_APP_PRIVATE_KEY"].replace("\\n", "\n")  # .env files store the PEM on one line
    tokens = TokenCache(os.environ["GITHUB_APP_ID"], key)
    with db.connect() as conn:
        db.init(conn)
        log.info("worker started (model: %s)", llm.model)
        while True:
            if not run_once(conn, tokens.github, llm):
                time.sleep(poll_seconds)
