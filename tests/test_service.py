"""Webhook, worker and GitHub App auth, with the database and GitHub faked."""

import hashlib
import hmac
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from vibereview import app as app_mod
from vibereview import db, worker
from vibereview.github import GitHub, installation_token
from vibereview.llm import Completion, LLMAuthError, LLMError, MockLLM

SAMPLE = (Path(__file__).parent / "data" / "sample.diff").read_text()
SECRET = "s3cret"


# --- webhook -----------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    queued = []
    monkeypatch.setattr(app_mod, "enqueue_job", lambda kind, p: queued.append((kind, p["pull_request"]["number"])) or True)
    c = TestClient(app_mod.app)  # not entered as a context manager: startup (db.init) is skipped
    c.queued = queued
    return c


def test_dashboard_shows_acted_on_rate(client, monkeypatch):
    monkeypatch.setattr(app_mod, "read_stats", lambda: {"reviews_posted": 3, "acted_on_rate": 0.25})
    page = client.get("/").text
    assert "<b>25%</b>" in page and "reviews posted" in page
    assert client.get("/stats").json()["reviews_posted"] == 3


def send(client, event, payload, secret=SECRET):
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": event})


def pr_event(action, draft=False):
    return {"action": action, "pull_request": {"number": 5, "draft": draft, "head": {"sha": "abc"}},
            "installation": {"id": 9}, "repository": {"full_name": "o/r"}}


def test_forged_or_unsigned_events_are_rejected(client):
    assert send(client, "pull_request", pr_event("opened"), secret="wrong").status_code == 401
    assert client.post("/webhook", content=b"{}", headers={"X-GitHub-Event": "pull_request"}).status_code == 401
    assert client.queued == []


def test_reviewable_actions_are_queued_and_others_ignored(client):
    assert send(client, "pull_request", pr_event("opened")).json() == {"queued": True}
    assert send(client, "pull_request", pr_event("synchronize")).status_code == 202
    assert send(client, "pull_request", pr_event("opened", draft=True)).json() == {"ignored": "opened"}
    assert send(client, "pull_request", pr_event("labeled")).json() == {"ignored": "labeled"}
    assert send(client, "ping", {"zen": "hi"}).json() == {"ignored": "ping"}
    assert send(client, "pull_request", pr_event("closed")).json() == {"queued": True}
    assert client.queued == [("review", 5), ("review", 5), ("feedback", 5)]


# --- worker ------------------------------------------------------------------

def job(**kw):
    return db.Job(**{"id": 1, "kind": "review", "installation_id": 9, "repo": "o/r", "pr": 5,
                     "head_sha": "abc", "attempts": 1, "created_at": datetime.now(timezone.utc), **kw})


def fake_github(head_sha="abc", state="open", review_status=200, comments_status=200, compare=None, reactions=None,
                diff=SAMPLE, existing_reviews=()):
    posted = []

    def handler(req):
        path = req.url.path
        if path.endswith("/reviews") and req.method == "GET":
            return httpx.Response(200, json=list(existing_reviews))
        if path.endswith("/reviews"):
            posted.append(json.loads(req.content))
            return httpx.Response(review_status, json={"id": 77})
        if path.endswith("/pulls/5/comments"):  # real shape: PR-level list, filtered by review id
            body = "🟡 **maintainability** (low): Mock review: set OPENROUTER_API_KEY for real reviews."
            return httpx.Response(comments_status, json=[
                {"id": 501, "path": "app/users.py", "line": 11, "body": body, "pull_request_review_id": 77},
                {"id": 400, "path": "app/users.py", "line": 11, "body": body, "pull_request_review_id": 12}])
        if path.endswith("/reactions"):
            return httpx.Response(200, json=[{"content": c} for c in (reactions or {}).get(path.split("/")[-2], [])])
        if "/compare/" in path:
            return httpx.Response(404) if compare is None else httpx.Response(200, text=compare)
        if req.headers["Accept"] == "application/vnd.github.diff":
            return httpx.Response(200, text=diff)
        return httpx.Response(200, json={"head": {"sha": head_sha}, "base": {"sha": "base0"}, "state": state})

    gh = GitHub("t", client=httpx.Client(transport=httpx.MockTransport(handler)))
    gh.posted = posted
    return gh


class FakeQueue:
    def __init__(self, jobs, pending=(), last_sha=None, unreviewed=()):
        self.jobs, self.outcomes, self.saved, self.pending = list(jobs), [], [], list(pending)
        self.last = db.LastReview(sha=last_sha, unreviewed=list(unreviewed)) if last_sha else None
        self.checkouts, self.marked, self.progress = [], [], []

    def install(self, monkeypatch):
        monkeypatch.setattr(db, "last_review", lambda conn, repo, pr: self.last)
        monkeypatch.setattr(worker, "checkout", lambda repo, sha, token, dest: self.checkouts.append(sha))
        monkeypatch.setattr(db, "claim", lambda conn: self.jobs.pop(0) if self.jobs else None)
        monkeypatch.setattr(db, "save_review", lambda conn, *a: self.saved.append(a))
        monkeypatch.setattr(db, "mark_posted", lambda conn, jid, rid: self.marked.append(rid))
        monkeypatch.setattr(db, "spend_request", lambda conn: 1)
        monkeypatch.setattr(db, "start_progress", lambda conn, j, base, since: self.progress.append(("start", base, since)))
        monkeypatch.setattr(db, "record_progress",
                            lambda conn, j, done, total, cs: self.progress.append((done, total, [(c.path, c.line) for c in cs])))
        monkeypatch.setattr(db, "defer_to_tomorrow", lambda conn, j, detail: self.outcomes.append(("deferred", detail)))
        monkeypatch.setattr(db, "pending_feedback", lambda conn, repo, pr: self.pending)
        monkeypatch.setattr(db, "save_feedback", lambda conn, rows: self.saved.append(rows))
        monkeypatch.setattr(db, "finish", lambda conn, jid, note=None: self.outcomes.append(("done", note)))
        monkeypatch.setattr(db, "fail", lambda conn, j, err, retry: self.outcomes.append(("retry" if retry else "failed", err)))


def test_worker_reviews_and_finishes(monkeypatch):
    q = FakeQueue([job()]); q.install(monkeypatch)
    gh = fake_github()
    assert worker.run_once(None, lambda inst: gh, MockLLM()) is True
    assert q.outcomes == [("done", None)] and len(gh.posted) == 1
    (job_id, model, version, *_tokens, posted, unreviewed), = q.saved
    assert unreviewed == []
    assert (job_id, model) == (1, "mock") and [(c.path, c.line, gid) for c, gid in posted] == [("app/users.py", 11, 501)]
    assert worker.run_once(None, lambda inst: gh, MockLLM()) is False  # queue empty


def test_failure_after_posting_never_triggers_a_retry(monkeypatch):
    q = FakeQueue([job()]); q.install(monkeypatch)
    worker.run_once(None, lambda inst: fake_github(comments_status=502), MockLLM())
    assert q.outcomes == [("done", None)]  # posted once; ids missing is not worth a duplicate review
    assert q.saved[0][-2][0][1] is None


def pending(cid, line, sha="abc"):
    return db.PendingFeedback(id=cid, github_comment_id=cid + 500, path="app/users.py", line=line, review_sha=sha)


def test_feedback_counts_reactions_and_detects_edited_lines(monkeypatch):
    # The reviewed commit's line 12 was changed before merge; line 11 was not.
    compare = ("diff --git a/app/users.py b/app/users.py\n--- a/app/users.py\n+++ b/app/users.py\n"
               "@@ -12 +12 @@\n-    password = \"hunter2\"\n+    password = os.environ[\"PW\"]\n")
    q = FakeQueue([job(kind="feedback", head_sha="final")], pending=[pending(1, 11), pending(2, 12)])
    q.install(monkeypatch)
    gh = fake_github(compare=compare, reactions={"501": ["+1", "+1", "-1"]})
    worker.run_once(None, lambda inst: gh, MockLLM())
    assert q.saved == [[(1, 2, 1, False), (2, 0, 0, True)]]
    assert q.outcomes == [("done", "feedback collected for 2 comments")]


def test_feedback_after_force_push_records_unknown_not_unchanged(monkeypatch):
    q = FakeQueue([job(kind="feedback", head_sha="final")], pending=[pending(1, 11)]); q.install(monkeypatch)
    worker.run_once(None, lambda inst: fake_github(compare=None), MockLLM())
    assert q.saved == [[(1, 0, 0, None)]]


def test_stale_commit_is_skipped_without_llm_call(monkeypatch):
    q = FakeQueue([job()]); q.install(monkeypatch)
    gh = fake_github(head_sha="newer")

    class NoCalls:
        def complete(self, *a, **k):
            raise AssertionError("LLM must not be called for a superseded commit")

    worker.run_once(None, lambda inst: gh, NoCalls())
    assert q.outcomes == [("done", "superseded by a newer commit")] and gh.posted == []


def test_github_outage_is_retried_but_a_bad_key_stops_the_worker(monkeypatch):
    q = FakeQueue([job(), job(id=2)]); q.install(monkeypatch)
    worker.run_once(None, lambda inst: fake_github(review_status=502), MockLLM())
    assert q.outcomes[0][0] == "retry"

    class BadKey:
        def complete(self, *a, **k):
            raise LLMAuthError("LLM key rejected (401)")

    with pytest.raises(LLMAuthError):
        worker.run_once(None, lambda inst: fake_github(), BadKey())
    assert q.outcomes[1] == ("failed", "LLM key rejected (401)")


# --- GitHub App auth -----------------------------------------------------------

def test_installation_token_signs_a_short_lived_app_jwt():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    seen = {}

    def handler(req):
        seen["path"] = req.url.path
        seen["claims"] = jwt.decode(req.headers["Authorization"].split()[1], key.public_key(), algorithms=["RS256"])
        return httpx.Response(201, json={"token": "ghs_x"})

    token = installation_token("123", pem, 9, client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert token == "ghs_x" and seen["path"] == "/app/installations/9/access_tokens"
    assert seen["claims"]["iss"] == "123" and seen["claims"]["exp"] - seen["claims"]["iat"] == 600


def test_rereview_after_push_judges_only_new_lines(monkeypatch):
    # Since the last review, only line 12 of app/users.py changed.
    compare = ("diff --git a/app/users.py b/app/users.py\n--- a/app/users.py\n+++ b/app/users.py\n"
               "@@ -12 +12 @@\n-    password = 1\n+    password = \"hunter2\"\n")
    q = FakeQueue([job()], last_sha="old"); q.install(monkeypatch)
    prompts = []

    class Recorder(MockLLM):
        def complete(self, system, user, retries=2):
            prompts.append(user)
            return super().complete(system, user)

    gh = fake_github(compare=compare)
    worker.run_once(None, lambda inst: gh, Recorder())
    (prompt,) = prompts
    assert "src/b.py" not in prompt  # untouched since the last review
    assert "L12 + " in prompt and "L11 + " not in prompt  # old added line shown as context
    assert [(c["path"], c["line"]) for c in gh.posted[0]["comments"]] == [("app/users.py", 12)]
    assert q.checkouts == ["abc"]


def test_nothing_new_since_last_review_skips_the_model_and_checkout(monkeypatch):
    q = FakeQueue([job()], last_sha="old"); q.install(monkeypatch)

    class NoCalls:
        model = "none"

        def complete(self, *a, **k):
            raise AssertionError("no new lines: the model must not be called")

    worker.run_once(None, lambda inst: fake_github(compare=""), NoCalls())
    assert q.checkouts == [] and q.outcomes == [("done", None)]



# --- Stage 7: partial reviews are never counted as complete --------------------

class Scripted:
    """Answers each model call from a list: a reply string, or an exception to raise."""

    model = "scripted"

    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def complete(self, system, user, retries=None):
        self.prompts.append(user)
        answer = self.answers.pop(0) if self.answers else '{"comments": []}'
        if isinstance(answer, Exception):
            raise answer
        return Completion(answer)


def new_file(path, n):
    body = "".join(f"+v{i} = {i}\n" for i in range(n))
    return f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{n} @@\n{body}"


TWO_BATCHES = new_file("a.py", 1100) + new_file("b.py", 1100)  # ~4.7k tokens each: one batch per file
A_COMMENT = json.dumps({"comments": [{"path": "a.py", "line": 1, "severity": "high", "category": "bug", "message": "x"}]})


@pytest.mark.parametrize("failure", [LLMError("LLM busy (429)"), "not json at all"])
def test_model_failure_retries_without_posting_or_advancing(monkeypatch, failure):
    q = FakeQueue([job(attempts=1)]); q.install(monkeypatch)
    gh = fake_github()
    worker.run_once(None, lambda inst: gh, Scripted(failure))
    assert gh.posted == [] and q.saved == []  # nothing public, nothing recorded as reviewed
    (outcome, detail), = q.outcomes
    assert outcome == "retry" and "not reviewed" in detail


def test_partial_batch_failure_retries_then_posts_partial_on_last_attempt(monkeypatch):
    # Attempt 1: batch a.py succeeds, batch b.py fails -> no post, retry.
    q = FakeQueue([job(attempts=1)]); q.install(monkeypatch)
    gh = fake_github(diff=TWO_BATCHES)
    worker.run_once(None, lambda inst: gh, Scripted(A_COMMENT, LLMError("LLM busy (503)")))
    assert gh.posted == [] and q.outcomes[0][0] == "retry"

    # Last attempt, same failure -> post what was reviewed, record b.py as unreviewed.
    q = FakeQueue([job(attempts=db.MAX_ATTEMPTS)]); q.install(monkeypatch)
    gh = fake_github(diff=TWO_BATCHES)
    worker.run_once(None, lambda inst: gh, Scripted(A_COMMENT, LLMError("LLM busy (503)")))
    (review,) = gh.posted
    assert [(c["path"], c["line"]) for c in review["comments"]] == [("a.py", 1)]
    assert "`b.py`: model unavailable" in review["body"]  # the developer is told
    assert q.saved[0][-1] == ["b.py"] and q.outcomes == [("done", None)]


def test_retry_that_succeeds_posts_a_complete_review(monkeypatch):
    q = FakeQueue([job(attempts=2)]); q.install(monkeypatch)
    gh = fake_github(diff=TWO_BATCHES)
    worker.run_once(None, lambda inst: gh, Scripted(A_COMMENT, '{"comments": []}'))
    assert len(gh.posted) == 1 and q.saved[0][-1] == [] and q.outcomes == [("done", None)]


def test_size_and_budget_skips_post_at_once_and_are_carried_forward(monkeypatch):
    huge = new_file("huge.py", 3000)  # over the per-file cap: retrying cannot help
    q = FakeQueue([job(attempts=1)]); q.install(monkeypatch)
    gh = fake_github(diff=huge + SAMPLE)
    worker.run_once(None, lambda inst: gh, MockLLM())
    assert len(gh.posted) == 1 and q.outcomes == [("done", None)]
    assert q.saved[0][-1] == ["huge.py"]


def test_next_push_reviews_files_the_last_review_missed(monkeypatch):
    # Last review covered app/users.py but not src/b.py. The new push only touched users.py line 12.
    compare = ("diff --git a/app/users.py b/app/users.py\n--- a/app/users.py\n+++ b/app/users.py\n"
               "@@ -12 +12 @@\n-    password = 1\n+    password = \"hunter2\"\n")
    q = FakeQueue([job()], last_sha="old", unreviewed=["src/b.py"]); q.install(monkeypatch)
    llm = Scripted()
    worker.run_once(None, lambda inst: fake_github(compare=compare), llm)
    (prompt,) = llm.prompts
    assert "File: src/b.py" in prompt and 'L1 + print("b")' in prompt  # carried over in full
    assert "L11 + " not in prompt  # users.py line 11 was reviewed last time: context only
    assert q.saved[0][-1] == []  # now everything is covered



# --- duplicate reviews, leases, worker liveness ---------------------------------

def test_review_is_recorded_as_posted_before_anything_else(monkeypatch):
    q = FakeQueue([job()]); q.install(monkeypatch)
    worker.run_once(None, lambda inst: fake_github(comments_status=502), MockLLM())
    assert q.marked == [77]


def test_job_already_posted_before_a_crash_is_not_posted_again(monkeypatch):
    q = FakeQueue([job(attempts=2, github_review_id=77)]); q.install(monkeypatch)
    gh = fake_github()
    worker.run_once(None, lambda inst: gh, Scripted(AssertionError("no model call")))
    assert gh.posted == [] and q.outcomes == [("done", "already posted before a worker restart")]


def test_retry_adopts_a_review_posted_but_not_recorded(monkeypatch):
    # Crash between the POST and mark_posted: GitHub has our review, the database does not.
    ours = {"id": 55, "commit_id": "abc", "body": "### VibeReview\nFound 1"}
    other = {"id": 56, "commit_id": "abc", "body": "LGTM"}
    q = FakeQueue([job(attempts=2)]); q.install(monkeypatch)
    gh = fake_github(existing_reviews=[other, ours])
    worker.run_once(None, lambda inst: gh, Scripted(AssertionError("no model call")))
    assert gh.posted == [] and q.marked == [55]


def test_lost_lease_stops_before_posting_and_leaves_the_row_alone(monkeypatch):
    q = FakeQueue([job()]); q.install(monkeypatch)
    renewals = []
    monkeypatch.setattr(db, "renew_lease", lambda conn, j: renewals.append(j.id) or len(renewals) < 2)
    gh = fake_github(diff=TWO_BATCHES)
    worker.run_once(object(), lambda inst: gh, Scripted(A_COMMENT, '{"comments": []}'))
    assert renewals == [1, 1] and gh.posted == []  # renewed per batch; the second renewal failed
    assert q.outcomes == []  # another worker owns the job now


def test_worker_reconnects_after_losing_the_database(monkeypatch):
    import psycopg

    monkeypatch.setenv("GITHUB_APP_ID", "1")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "k")
    sleeps, connects = [], []

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def connect():
        connects.append(1)
        if len(connects) == 1:
            raise psycopg.OperationalError("server closed the connection")
        return Conn()

    class Stop(Exception):
        pass

    def run_once(conn, github_for, llm):
        raise Stop  # leave the infinite loop once a connection is working

    monkeypatch.setattr(db, "connect", connect)
    monkeypatch.setattr(db, "init", lambda conn: None)
    monkeypatch.setattr(worker, "run_once", run_once)
    import threading

    class RecordingStop(threading.Event):
        def wait(self, timeout=None):
            sleeps.append(timeout)
            return False

    with pytest.raises(Stop):
        worker.run_forever(MockLLM(), stop=RecordingStop())
    assert len(connects) == 2 and sleeps == [1.0]


def test_health_reports_a_dead_or_stalled_worker(client, monkeypatch):
    import threading
    import time as time_mod

    assert client.get("/health").json() == {"ok": True}  # web-only mode
    dead = threading.Thread(target=lambda: None); dead.start(); dead.join()
    app_mod.app.state.worker = dead
    try:
        r = client.get("/health")
        assert r.status_code == 503 and r.json()["worker"] == "dead"
        alive = threading.Event()
        t = threading.Thread(target=alive.wait, daemon=True); t.start()
        app_mod.app.state.worker = t
        monkeypatch.setattr(worker, "last_beat", time_mod.monotonic())
        assert client.get("/health").json() == {"ok": True, "worker": "running"}
        monkeypatch.setattr(worker, "last_beat", time_mod.monotonic() - 10_000)
        assert client.get("/health").json()["worker"] == "stalled"
        alive.set()
    finally:
        del app_mod.app.state.worker


def test_run_worker_without_app_credentials_fails_startup(monkeypatch):
    monkeypatch.setenv("RUN_WORKER", "1")
    monkeypatch.delenv("GITHUB_APP_ID", raising=False)
    monkeypatch.setattr(db, "connect", lambda: __import__("contextlib").nullcontext())
    monkeypatch.setattr(db, "init", lambda conn: None)
    with pytest.raises(RuntimeError, match="GITHUB_APP_ID"):
        with TestClient(app_mod.app):
            pass



# --- error classification, oversized diffs, daily budget ------------------------

@pytest.mark.parametrize("status,body,retry", [
    (404, "Not Found", False), (403, "Resource not accessible by integration", False),
    (403, "API rate limit exceeded", True), (502, "Bad Gateway", True), (429, "slow down", True),
])
def test_only_transient_github_errors_are_retried(monkeypatch, status, body, retry):
    q = FakeQueue([job()]); q.install(monkeypatch)
    gh = GitHub("t", client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status, text=body))))
    worker.run_once(None, lambda inst: gh, MockLLM())
    assert q.outcomes[0][0] == ("retry" if retry else "failed")


def test_oversized_diff_gets_one_notice_and_no_retry(monkeypatch):
    q = FakeQueue([job()]); q.install(monkeypatch)
    posted = []

    def handler(req):
        if req.method == "POST":
            posted.append(json.loads(req.content))
            return httpx.Response(200, json={"id": 88})
        if req.headers["Accept"] == "application/vnd.github.diff":
            return httpx.Response(406, text="diff too large")
        return httpx.Response(200, json={"head": {"sha": "abc"}, "base": {"sha": "base0"}, "state": "open"})

    gh = GitHub("t", client=httpx.Client(transport=httpx.MockTransport(handler)))
    worker.run_once(None, lambda inst: gh, Scripted(AssertionError("no model call")))
    (notice,) = posted
    assert "too large" in notice["body"] and q.marked == [88]
    assert q.outcomes == [("done", "diff too large to review")]


def test_spent_budget_defers_the_job_without_posting(monkeypatch):
    q = FakeQueue([job()]); q.install(monkeypatch)
    monkeypatch.setattr(db, "renew_lease", lambda conn, j: True)
    monkeypatch.setattr(db, "spend_request", lambda conn: 46)
    monkeypatch.setenv("LLM_DAILY_REQUESTS", "45")
    gh = fake_github()
    worker.run_once(object(), lambda inst: gh, Scripted(AssertionError("over budget: no model call")))
    assert gh.posted == [] and q.outcomes == [("deferred", "daily model request budget (45) used up")]


def test_two_comments_on_one_line_keep_their_own_ids(monkeypatch):
    two = json.dumps({"comments": [
        {"path": "app/users.py", "line": 11, "severity": "high", "category": "bug", "message": "first"},
        {"path": "app/users.py", "line": 11, "severity": "low", "category": "performance", "message": "second"}]})
    q = FakeQueue([job()]); q.install(monkeypatch)

    def handler(req):
        if req.url.path.endswith("/pulls/5/comments"):
            from vibereview.github import render_comment
            from vibereview.review import Comment
            cs = json.loads(two)["comments"]
            return httpx.Response(200, json=[{"id": 600 + i, "path": c["path"], "line": c["line"],
                                              "pull_request_review_id": 77,
                                              "body": render_comment(Comment(**c))} for i, c in enumerate(cs)])
        return base(req)

    base = fake_github().client._transport.handler
    gh = GitHub("t", client=httpx.Client(transport=httpx.MockTransport(handler)))
    worker.run_once(None, lambda inst: gh, Scripted(two))
    posted = q.saved[0][-2]
    assert sorted(gid for _, gid in posted) == [600, 601]



def test_events_from_other_installations_are_ignored(client, monkeypatch):
    monkeypatch.setenv("ALLOWED_INSTALLATIONS", "1, 2")
    assert send(client, "pull_request", pr_event("opened")).json() == {"ignored": "installation not allowed"}
    monkeypatch.setenv("ALLOWED_INSTALLATIONS", "9")
    assert send(client, "pull_request", pr_event("opened")).json() == {"queued": True}



# --- live page: progress and comments per batch ------------------------------------

def test_progress_and_comments_are_published_batch_by_batch(monkeypatch):
    q = FakeQueue([job()], last_sha="old"); q.install(monkeypatch)
    monkeypatch.setattr(db, "renew_lease", lambda conn, j: True)
    compare = ("diff --git a/a.py b/a.py\n--- /dev/null\n+++ b/a.py\n@@ -0,0 +1 @@\n+v0 = 0\n")
    gh = fake_github(diff=TWO_BATCHES, compare=compare)
    worker.run_once(object(), lambda inst: gh, Scripted(A_COMMENT, '{"comments": []}'))
    assert q.progress[0] == ("start", "base0", "old")  # incremental: changes since "old"
    assert q.progress[1:] == [(1, 1, [("a.py", 1)])]  # last batch and "done" are one update


# --- live page API --------------------------------------------------------------

def live_job(**kw):
    return db.JobView(**{"id": 3, "kind": "review", "repo": "o/r", "pr": 5, "head_sha": "h" * 40, "status": "running",
                         "attempts": 1, "detail": None, "created_at": datetime.now(timezone.utc), "finished_at": None,
                         "installation_id": 9, "base_sha": "b" * 40, "since_sha": "s" * 40, "files_total": 2,
                         "files_done": 1, "github_review_id": None, **kw})


@pytest.fixture
def live(client, monkeypatch):
    import contextlib
    monkeypatch.setenv("DASHBOARD_TOKEN", "t" * 40)
    monkeypatch.setattr(db, "connect", lambda: contextlib.nullcontext())
    monkeypatch.setattr(db, "recent_jobs", lambda conn: [live_job()])
    comment = db.LiveComment(path="a.py", line=2, severity="high", category="bug", message="boom")
    monkeypatch.setattr(db, "job_with_comments", lambda conn, jid: (live_job(), [comment]) if jid == 3 else (None, []))
    diffs = {"b" * 40: "diff --git a/a.py b/a.py\n+x\n", "s" * 40: "diff --git a/a.py b/a.py\n+y\n"}
    monkeypatch.setattr(app_mod, "cached_diff", lambda inst, repo, base, head: diffs[base])
    return client


AUTH = {"Authorization": "Bearer " + "t" * 40}


def test_live_feature_is_invisible_without_a_token(client, monkeypatch):
    monkeypatch.delenv("DASHBOARD_TOKEN", raising=False)
    assert client.get("/live").status_code == 404 and client.get("/api/jobs").status_code == 404


def test_live_page_is_served_with_a_strict_policy(live):
    r = live.get("/live")
    assert r.status_code == 200 and "VibeReview · live" in r.text
    assert "default-src 'none'" in r.headers["content-security-policy"] and r.headers["referrer-policy"] == "no-referrer"


def test_live_api_requires_the_token(live):
    assert live.get("/api/jobs").status_code == 401
    assert live.get("/api/jobs", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert live.get("/api/jobs", headers=AUTH).json()[0]["repo"] == "o/r"


def test_job_detail_has_both_diffs_and_live_comments(live):
    d = live.get("/api/jobs/3", headers=AUTH).json()
    assert d["pr_diff"].endswith("+x\n") and d["since_diff"].endswith("+y\n") and not d["truncated"]
    assert d["comments"] == [{"path": "a.py", "line": 2, "severity": "high", "category": "bug", "message": "boom"}]
    assert live.get("/api/jobs/999", headers=AUTH).status_code == 404


def test_job_detail_survives_github_errors_and_huge_diffs(live, monkeypatch):
    from vibereview.github import GitHubError

    def failing(inst, repo, base, head):
        if base == "s" * 40:
            raise GitHubError("gone", 404)
        return "x" * (app_mod.MAX_DIFF_CHARS + 10)

    monkeypatch.setattr(app_mod, "cached_diff", failing)
    d = live.get("/api/jobs/3", headers=AUTH).json()
    assert d["since_diff"] == "(diff unavailable: GitHub returned 404)"
    assert len(d["pr_diff"]) == app_mod.MAX_DIFF_CHARS and d["truncated"]


def test_job_not_started_yet_has_no_diffs(live, monkeypatch):
    monkeypatch.setattr(db, "job_with_comments", lambda conn, jid: (live_job(base_sha=None, since_sha=None, status="queued"), []))
    d = live.get("/api/jobs/3", headers=AUTH).json()
    assert d["pr_diff"] is None and d["since_diff"] is None



def test_comment_ids_come_from_the_pr_list_and_a_bad_shape_never_fails_a_posted_job(monkeypatch):
    # GitHub's per-review endpoint has no `line` (this broke the first live review).
    q = FakeQueue([job()]); q.install(monkeypatch)
    monkeypatch.setattr(GitHub, "review_comments", lambda self, repo, n, rid: [{"id": 1, "path": "x", "body": "b"}] + [{}])
    worker.run_once(None, lambda inst: fake_github(), MockLLM())
    assert q.outcomes == [("done", None)] and q.marked == [77]  # posted once, finished, not failed
