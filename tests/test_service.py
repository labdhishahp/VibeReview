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
from vibereview.llm import LLMAuthError, MockLLM

SAMPLE = (Path(__file__).parent / "data" / "sample.diff").read_text()
SECRET = "s3cret"


# --- webhook -----------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    queued = []
    monkeypatch.setattr(app_mod, "enqueue_job", lambda kind, p: queued.append((kind, p["pull_request"]["number"])) or True)
    c = TestClient(app_mod.app)
    c.queued = queued
    return c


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
    assert client.queued == [("review", 5), ("review", 5)]


# --- worker ------------------------------------------------------------------

def job(**kw):
    return db.Job(**{"id": 1, "kind": "review", "installation_id": 9, "repo": "o/r", "pr": 5,
                     "head_sha": "abc", "attempts": 1, "created_at": datetime.now(timezone.utc), **kw})


def fake_github(head_sha="abc", state="open", review_status=200):
    posted = []

    def handler(req):
        if req.url.path.endswith("/reviews"):
            posted.append(json.loads(req.content))
            return httpx.Response(review_status, json={"id": 1})
        if req.headers["Accept"] == "application/vnd.github.diff":
            return httpx.Response(200, text=SAMPLE)
        return httpx.Response(200, json={"head": {"sha": head_sha}, "state": state})

    gh = GitHub("t", client=httpx.Client(transport=httpx.MockTransport(handler)))
    gh.posted = posted
    return gh


class FakeQueue:
    def __init__(self, jobs):
        self.jobs, self.outcomes = list(jobs), []

    def install(self, monkeypatch):
        monkeypatch.setattr(db, "claim", lambda conn: self.jobs.pop(0) if self.jobs else None)
        monkeypatch.setattr(db, "finish", lambda conn, jid, note=None: self.outcomes.append(("done", note)))
        monkeypatch.setattr(db, "fail", lambda conn, j, err, retry: self.outcomes.append(("retry" if retry else "failed", err)))


def test_worker_reviews_and_finishes(monkeypatch):
    q = FakeQueue([job()]); q.install(monkeypatch)
    gh = fake_github()
    assert worker.run_once(None, lambda inst: gh, MockLLM()) is True
    assert q.outcomes == [("done", None)] and len(gh.posted) == 1
    assert worker.run_once(None, lambda inst: gh, MockLLM()) is False  # queue empty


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
