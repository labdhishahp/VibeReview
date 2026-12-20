"""Worker: claim a job, review the PR, post the result, record the outcome.

Run several workers safely: SKIP LOCKED gives each job to exactly one of them,
and a worker that dies mid-review loses its lease so another picks the job up.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import tempfile
import threading
import time

import httpx
import psycopg

from . import db, env
from .github import GitHub, GitHubError, installation_token, render_comment
from .llm import LLMAuthError, LLMError
from .context import caller_context, checkout
from .diff import parse
from .review import PROMPT_VERSION, review_diff

log = logging.getLogger("vibereview.worker")


class ModelUnavailable(LLMError):
    """Some files were not reviewed because of the model; retry the whole job later."""


class LeaseLost(Exception):
    """Another worker reclaimed this job; stop without touching it."""


class BudgetExhausted(Exception):
    """Today's model request budget is spent; try again tomorrow."""


def daily_budget() -> int:
    # Free OpenRouter models allow 50 requests a day; keep a little headroom for manual runs.
    return int(os.environ.get("LLM_DAILY_REQUESTS") or 45)


TOKEN_TTL = 50 * 60  # installation tokens live 60 min; refresh early
last_beat = 0.0  # monotonic time the loop last made progress; /health reads it


def beat() -> None:
    global last_beat
    last_beat = time.monotonic()


class TokenCache:
    def __init__(self, app_id: str, private_key: str):
        self.app_id, self.private_key, self.tokens = app_id, private_key, {}
        self.client = httpx.Client(timeout=30)  # one pooled client for the worker's lifetime

    def github(self, installation_id: int) -> GitHub:
        token, expires = self.tokens.get(installation_id, ("", 0.0))
        if time.monotonic() > expires:
            token = installation_token(self.app_id, self.private_key, installation_id, self.client)
            self.tokens[installation_id] = (token, time.monotonic() + TOKEN_TTL)
        return GitHub(token, self.client)


def keep_lease(conn, job: db.Job) -> None:
    beat()
    if conn is not None and not db.renew_lease(conn, job):
        raise LeaseLost(f"job {job.id} was reclaimed by another worker")


def before_model_call(conn, job: db.Job) -> None:
    keep_lease(conn, job)
    if conn is not None and db.spend_request(conn) > daily_budget():
        raise BudgetExhausted(f"daily model request budget ({daily_budget()}) used up")


def review_pr(job: db.Job, gh: GitHub, llm, conn) -> str | None:
    """Review one PR. Returns a note when the job ended without posting."""
    pr = gh.pr(job.repo, job.pr)
    if pr["head"]["sha"] != job.head_sha:
        # A newer push has its own job; this diff would not match this commit's lines.
        return "superseded by a newer commit"
    if pr["state"] != "open":
        return "pull request no longer open"
    if job.github_review_id:
        return "already posted before a worker restart"
    if job.attempts > 1 and (existing := gh.find_review(job.repo, job.pr, job.head_sha)):
        # A crash between posting and recording it: adopt the review instead of posting again.
        db.mark_posted(conn, job.id, existing)
        return "already posted; recovered after a crash"
    started = time.monotonic()
    try:
        diff = gh.pr_diff(job.repo, job.pr)
    except GitHubError as e:
        if e.status != 406:
            raise
        # GitHub will not produce diffs this large; say so once instead of failing silently.
        review = gh.post_notice(job.repo, job.pr, job.head_sha,
                                "This pull request is too large for GitHub to provide a diff, so it was not reviewed.")
        db.mark_posted(conn, job.id, review["id"])
        return "diff too large to review"
    only_lines, since_sha = review_scope(job, gh, conn, diff)
    if conn is not None:
        db.start_progress(conn, job, pr["base"]["sha"], since_sha)
    with tempfile.TemporaryDirectory() as tree:
        result = review_diff(diff, llm, context_for=usages_from(job, gh, tree), only_lines=only_lines,
                             before_batch=lambda: before_model_call(conn, job), after_batch=live_progress(conn, job))
    if result.model_failed and job.attempts < db.MAX_ATTEMPTS:
        # Post nothing and record nothing: the job retries with backoff, and this commit
        # is not marked reviewed. On the last attempt the partial review is posted and its
        # unreviewed files are carried into the next push's scope.
        first = next(s for s in result.skipped if s.transient)
        raise ModelUnavailable(f"{len(result.unreviewed)} file(s) not reviewed: {first.detail or first.reason}"[:300])
    keep_lease(conn, job)  # fencing: never post for a job another worker now owns
    review = gh.post_review(job.repo, job.pr, job.head_sha, result)
    # From here the review is public: record that first, and let nothing below raise a
    # retryable error, or a retry would post the same review twice.
    db.mark_posted(conn, job.id, review["id"])
    ids = {}
    if review["inline"]:
        try:
            # Keyed by body too: two comments on one line must keep their own ids.
            ids = {(c["path"], c.get("line"), c["body"]): c["id"]
                   for c in gh.review_comments(job.repo, job.pr, review["id"])}
        except Exception as e:  # best effort: the review is already public, never fail the job here
            log.warning("job %s: posted, but comment ids unavailable (%s); feedback will skip it", job.id, e)
    db.save_review(conn, job.id, llm.model, PROMPT_VERSION, result.prompt_tokens, result.completion_tokens,
                   int((time.monotonic() - started) * 1000),
                   [(c, ids.get((c.path, c.line, render_comment(c)))) for c in result.comments], result.unreviewed)
    return None


def review_scope(job: db.Job, gh: GitHub, conn, diff: str) -> tuple[dict[str, set[int]] | None, str | None]:
    """Lines to review: those added since the last posted review, plus every changed line
    of files that review did not cover. Returns (scope, since_sha); (None, None) means the whole PR."""
    last = db.last_review(conn, job.repo, job.pr)
    if not last or last.sha == job.head_sha:
        return None, None
    try:
        scope = {f.path: set(f.added) for f in parse(gh.compare_diff(job.repo, last.sha, job.head_sha))}
    except GitHubError:
        log.info("job %s: %s not comparable (force-push?); full review", job.id, last.sha[:7])
        return None, None
    for f in parse(diff):
        if f.path in last.unreviewed:
            scope[f.path] = set(f.added)  # never reviewed: the whole file's change, not just the new part
    return scope, last.sha


def live_progress(conn, job: db.Job):
    """after_batch hook: publish files done and the comments found since the last call."""
    seen = 0

    def after_batch(done: int, total: int, result) -> None:
        nonlocal seen
        new, seen = result.comments[seen:], len(result.comments)
        if conn is not None:
            db.record_progress(conn, job, done, total, new)
    return after_batch


def usages_from(job: db.Job, gh: GitHub, tree: str):
    """Fetch the PR's commit only if there is something to review, then grep it."""
    def context_for(files):
        try:
            checkout(job.repo, job.head_sha, gh.token, tree)
        except (subprocess.SubprocessError, OSError) as e:
            log.warning("job %s: checkout failed (%s); reviewing without usages", job.id, type(e).__name__)
            return {}
        return caller_context(tree, files)
    return context_for


def collect_feedback(job: db.Job, gh: GitHub, conn) -> str:
    """On PR close: reactions per comment, and whether the commented line was edited afterwards."""
    pending = db.pending_feedback(conn, job.repo, job.pr)
    changed_files: dict[str, dict | None] = {}
    for sha in {p.review_sha for p in pending}:
        try:
            changed_files[sha] = {f.path: f for f in parse(gh.compare_diff(job.repo, sha, job.head_sha))}
        except GitHubError:
            changed_files[sha] = None  # force-pushed away: unknown, not "unchanged"
    rows = []
    for p in pending:
        contents = [r["content"] for r in gh.reactions(job.repo, p.github_comment_id)]
        files = changed_files[p.review_sha]
        if files is None:
            changed = None
        else:
            f = files.get(p.path)
            # The reviewed commit is the old side of the compare, so its line numbers are "removed" lines.
            changed = bool(f and (f.deleted or p.line in f.removed))
        rows.append((p.id, contents.count("+1"), contents.count("-1"), changed))
    db.save_feedback(conn, rows)
    return f"feedback collected for {len(rows)} comments"


def run_once(conn, github_for, llm) -> bool:
    """Process one job if there is one. Returns False when the queue is empty."""
    job = db.claim(conn)
    if job is None:
        return False
    log.info("job %s: %s#%s @ %s (attempt %s)", job.id, job.repo, job.pr, job.head_sha[:7], job.attempts)
    try:
        gh = github_for(job.installation_id)
        note = review_pr(job, gh, llm, conn) if job.kind == "review" else collect_feedback(job, gh, conn)
    except LeaseLost as e:
        log.warning("%s; leaving it to that worker", e)  # its row is not ours to update
    except BudgetExhausted as e:
        db.defer_to_tomorrow(conn, job, str(e))
        log.warning("job %s deferred: %s", job.id, e)
    except LLMAuthError as e:
        db.fail(conn, job, str(e), retry=False)
        raise  # a rejected key fails every job: stop the worker instead of burning the queue
    except GitHubError as e:
        db.fail(conn, job, str(e)[:500], retry=e.retryable)
        log.warning("job %s failed (%s): %s", job.id, "will retry" if e.retryable else "permanent", e)
    except (LLMError, httpx.HTTPError) as e:
        db.fail(conn, job, str(e)[:500], retry=True)
        log.warning("job %s failed: %s", job.id, e)
    except Exception as e:  # a bug: record it, never retry a deterministic crash
        db.fail(conn, job, f"internal error: {e!r}"[:500], retry=False)
        log.exception("job %s crashed", job.id)
    else:
        db.finish(conn, job.id, note)
    return True


def stop_on_signals(stop: threading.Event) -> None:
    """SIGTERM (a redeploy) or Ctrl-C: finish the current job, then exit. A job cut short
    by SIGKILL is not lost: its lease expires and the next worker resumes it, and the
    posted-review guards stop it from being posted twice."""
    def handler(signum, frame):
        log.info("%s received: finishing the current job, then stopping", signal.Signals(signum).name)
        stop.set()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, handler)


def run_forever(llm, poll_seconds: float = 5.0, stop: threading.Event | None = None) -> None:
    """Process jobs until `stop` is set or the LLM key is rejected. A lost database
    connection is reopened with backoff instead of ending the worker."""
    stop = stop or threading.Event()
    tokens = TokenCache(os.environ["GITHUB_APP_ID"], env.private_key())
    log.info("worker started (model: %s)", llm.model)
    backoff = 1.0
    while not stop.is_set():
        try:
            with db.connect() as conn:
                db.init(conn)
                backoff = 1.0
                while not stop.is_set():
                    beat()
                    if not run_once(conn, tokens.github, llm):
                        stop.wait(poll_seconds)
        except LLMAuthError:
            log.critical("LLM key rejected: worker stopped. Fix OPENROUTER_API_KEY and restart.")
            raise
        except psycopg.Error as e:
            log.error("database connection lost (%s); reconnecting in %.0fs", type(e).__name__, backoff)
            stop.wait(backoff)
            backoff = min(backoff * 2, 60)
    log.info("worker stopped")
