"""The real worker loop on a real (disposable) Postgres, with GitHub faked: jobs
survive a stopped worker, SIGTERM ends the loop cleanly, and a restart finishes
interrupted work without posting a review twice."""

import json
import signal
import threading
import time
from pathlib import Path

import httpx
import pytest

from vibereview import db, worker
from vibereview.github import GitHub
from vibereview.llm import MockLLM

SAMPLE = (Path(__file__).parent / "data" / "sample.diff").read_text()
SCHEMA = "vibereview_e2e"


class FakeGitHubApp:
    """One fake GitHub shared by all workers: PR n has head sha 'sha<n>'."""

    def __init__(self):
        self.posted = []

    def handler(self, req):
        parts = req.url.path.split("/")
        if req.method == "POST":
            self.posted.append(int(parts[5]))
            return httpx.Response(200, json={"id": 1000 + len(self.posted)})
        if parts[-1] == "comments":
            return httpx.Response(200, json=[])
        if req.headers["Accept"] == "application/vnd.github.diff":
            return httpx.Response(200, text=SAMPLE)
        if parts[-1] == "reviews":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"head": {"sha": f"sha{parts[5]}"}, "base": {"sha": "base0"}, "state": "open"})


@pytest.fixture
def setup(url, monkeypatch):
    admin = db.connect(url)
    admin.execute(f"drop schema if exists {SCHEMA} cascade")
    admin.execute(f"create schema {SCHEMA}")
    sep = "&" if "?" in url else "?"
    monkeypatch.setenv("DATABASE_URL", f"{url}{sep}options=-csearch_path%3D{SCHEMA}")
    monkeypatch.setenv("GITHUB_APP_ID", "1")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "unused: tokens are faked")
    gh = FakeGitHubApp()
    client = httpx.Client(transport=httpx.MockTransport(gh.handler))
    monkeypatch.setattr(worker.TokenCache, "github", lambda self, inst: GitHub("t", client))
    monkeypatch.setattr(worker, "checkout", lambda *a: None)  # no network
    conn = db.connect()
    db.init(conn)
    yield conn, gh
    conn.close()
    admin.execute(f"drop schema {SCHEMA} cascade")
    admin.close()


def start_worker():
    stop = threading.Event()
    t = threading.Thread(target=worker.run_forever, args=(MockLLM(),), kwargs={"poll_seconds": 0.05, "stop": stop})
    t.start()
    return stop, t


def wait_for(conn, pr, status="done", timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = conn.execute("select status, detail from reviews where pr = %s", (pr,)).fetchone()
        if row and row[0] == status:
            return row
        time.sleep(0.05)
    raise AssertionError(f"PR {pr} never reached {status}")


def test_jobs_survive_restarts_and_are_never_posted_twice(setup):
    conn, gh = setup
    db.enqueue(conn, "review", 9, "o/r", 1, "sha1")
    stop, t = start_worker()
    wait_for(conn, 1)
    stop.set(); t.join(5)
    assert not t.is_alive() and gh.posted == [1]  # stopped cleanly after its job

    # While no worker runs: a new job arrives, and an old one was cut off by SIGKILL
    # after its review was posted (lease expired, github_review_id recorded).
    db.enqueue(conn, "review", 9, "o/r", 2, "sha2")
    db.enqueue(conn, "review", 9, "o/r", 3, "sha3")
    conn.execute("""update reviews set status = 'running', attempts = 1, github_review_id = 77,
                    lease_until = now() - interval '1 second' where pr = 3""")

    stop, t = start_worker()
    assert wait_for(conn, 2) == ("done", None)
    assert wait_for(conn, 3) == ("done", "already posted before a worker restart")
    stop.set(); t.join(5)
    assert not t.is_alive() and gh.posted == [1, 2]  # PR 3 was not posted again


def test_sigterm_handler_requests_a_graceful_stop():
    stop = threading.Event()
    previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        worker.stop_on_signals(stop)
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        assert stop.is_set()
    finally:
        for s, h in previous.items():
            signal.signal(s, h)
