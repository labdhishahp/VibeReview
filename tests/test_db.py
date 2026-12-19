"""Queue semantics against real Postgres (Supabase). Skipped without DATABASE_URL.

Runs in a throwaway schema so it never touches the app's tables.
"""

import os

import pytest
from dotenv import load_dotenv

from vibereview import db

load_dotenv()
URL = os.environ.get("DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="DATABASE_URL not set")
SCHEMA = "vibereview_test"


@pytest.fixture
def conns():
    admin = db.connect(URL)
    admin.execute(f"drop schema if exists {SCHEMA} cascade")
    admin.execute(f"create schema {SCHEMA}")
    a, b = (db.connect(URL) for _ in range(2))
    for c in (a, b):
        c.execute(f"set search_path to {SCHEMA}")
    db.init(a)
    yield a, b
    a.close(); b.close()
    admin.execute(f"drop schema {SCHEMA} cascade")
    admin.close()


def add(conn, sha="s1"):
    return db.enqueue(conn, "review", 1, "o/r", 5, sha)


def test_redelivered_event_enqueues_once(conns):
    a, _ = conns
    assert add(a) is True and add(a) is False


def test_two_workers_never_claim_the_same_job(conns):
    a, b = conns
    add(a, "s1"); add(a, "s2")
    with a.transaction():  # hold a's row lock while b claims
        first = db.claim(a)
        second = db.claim(b)
    assert {first.head_sha, second.head_sha} == {"s1", "s2"}
    assert db.claim(b) is None


def test_retry_backs_off_and_gives_up_after_max_attempts(conns):
    a, _ = conns
    add(a)
    job = db.claim(a)
    db.fail(a, job, "github 502", retry=True)
    assert db.claim(a) is None  # backoff: not available for 30s
    for _ in range(db.MAX_ATTEMPTS - 1):
        a.execute("update reviews set available_at = now()")  # skip the wait
        job = db.claim(a)
        db.fail(a, job, "github 502", retry=True)
    assert a.execute("select status, attempts from reviews").fetchone() == ("failed", db.MAX_ATTEMPTS)


def test_expired_lease_is_reclaimed(conns):
    a, b = conns
    add(a)
    job = db.claim(a)
    a.execute("update reviews set lease_until = now() - interval '1 second'")  # worker a died
    again = db.claim(b)
    assert again.id == job.id and again.attempts == 2


def test_metrics_feedback_and_stats_round_trip(conns):
    from vibereview.review import Comment

    a, _ = conns
    add(a)
    job = db.claim(a)
    c = Comment(path="x.py", line=3, severity="high", category="bug", message="m")
    db.save_review(a, job.id, "glm", "v1", 100, 20, 1500, [(c, 9001), (c, None)], ["big.py"])
    db.finish(a, job.id)
    assert db.last_review(a, "o/r", 5) == db.LastReview(sha="s1", unreviewed=["big.py"])
    (p,) = db.pending_feedback(a, "o/r", 5)  # only comments GitHub gave an id for
    assert (p.github_comment_id, p.path, p.line, p.review_sha) == (9001, "x.py", 3, "s1")
    db.save_feedback(a, [(p.id, 1, 0, True)])
    assert db.pending_feedback(a, "o/r", 5) == []
    s = db.stats(a)
    assert s["reviews_posted"] == 1 and s["prompt_tokens"] == 100 and s["comments"] == 2
    assert s["acted_on_rate"] == 1.0 and s["thumbs_up"] == 1


def test_unreviewed_column_is_added_to_an_existing_table(conns):
    a, _ = conns
    a.execute("alter table reviews drop column unreviewed")  # a database created before Stage 7
    db.init(a)
    add(a)
    assert a.execute("select unreviewed from reviews").fetchone() == ([],)


def test_failed_attempts_are_not_a_baseline(conns):
    a, _ = conns
    add(a)
    job = db.claim(a)
    db.fail(a, job, "model unavailable", retry=True)
    assert db.last_review(a, "o/r", 5) is None  # nothing posted, so the next push reviews everything
