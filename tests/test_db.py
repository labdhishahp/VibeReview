"""Queue and storage semantics against real Postgres.

Uses TEST_DATABASE_URL (CI's Postgres service) or a throwaway local server from
pgserver. It never reads DATABASE_URL, so tests cannot touch a live database.
"""

import pytest

from vibereview import db

SCHEMA = "vibereview_test"  # the `url` fixture lives in conftest.py


@pytest.fixture
def conns(url):
    admin = db.connect(url)
    admin.execute(f"drop schema if exists {SCHEMA} cascade")
    admin.execute(f"create schema {SCHEMA}")
    a, b = (db.connect(url) for _ in range(2))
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
    a.execute("alter table reviews drop column unreviewed")  # created before Stage 7 and before migrations
    a.execute("drop table schema_migrations")
    db.init(a)
    add(a)
    assert a.execute("select unreviewed from reviews").fetchone() == ([],)


def test_failed_attempts_are_not_a_baseline(conns):
    a, _ = conns
    add(a)
    job = db.claim(a)
    db.fail(a, job, "model unavailable", retry=True)
    assert db.last_review(a, "o/r", 5) is None  # nothing posted, so the next push reviews everything


def test_migrations_apply_once_and_adopt_a_pre_migration_database(conns):
    a, _ = conns
    db.init(a)  # second start: nothing to do
    assert [v for (v,) in a.execute("select version from schema_migrations order by 1")] == [1, 2, 3, 4, 5]
    a.execute("drop table schema_migrations")  # a database created before versioned migrations
    db.init(a)
    assert a.execute("select count(*) from schema_migrations").fetchone() == (len(db.MIGRATIONS),)


def test_rls_hides_tables_from_non_owner_roles(conns, url):
    a, _ = conns
    add(a)
    a.execute("do $$ begin create role rls_probe nologin; exception when duplicate_object then null; end $$")
    a.execute(f"grant usage on schema {SCHEMA} to rls_probe; grant select on reviews to rls_probe")
    with a.transaction():
        a.execute("set local role rls_probe")
        assert a.execute("select count(*) from reviews").fetchone() == (0,)  # like Supabase's anon API role
    assert a.execute("select count(*) from reviews").fetchone() == (1,)  # the app (owner) is unaffected


def test_lease_renewal_is_fenced_by_attempt_number(conns):
    a, b = conns
    add(a)
    job = db.claim(a)
    assert db.renew_lease(a, job)
    a.execute("update reviews set lease_until = now() - interval '1 second'")  # worker a stalls
    reclaimed = db.claim(b)
    assert reclaimed.attempts == job.attempts + 1
    assert not db.renew_lease(a, job)  # a must not post now
    db.mark_posted(b, reclaimed.id, 99)
    a.execute("update reviews set status = 'queued'")
    assert db.claim(a).github_review_id == 99


def test_daily_request_budget_counts_and_defers(conns):
    a, b = conns
    assert [db.spend_request(a), db.spend_request(b), db.spend_request(a)] == [1, 2, 3]  # shared across workers
    add(a)
    job = db.claim(a)
    db.defer_to_tomorrow(a, job, "budget")
    status, attempts, tomorrow = a.execute(
        "select status, attempts, available_at > now() from reviews").fetchone()
    assert (status, attempts, tomorrow) == ("queued", 0, True)  # no attempt used up
    assert db.claim(a) is None


def test_live_database_from_stage4_upgrades_cleanly_and_keeps_its_data(url):
    """The live Supabase schema is the Stage 4 one (tests/data/live_schema_stage4.sql).
    Replay it here, with data, and apply today's migrations: no live database involved."""
    from pathlib import Path

    old_sql = (Path(__file__).parent / "data" / "live_schema_stage4.sql").read_text()
    conn = db.connect(url)
    conn.execute("drop schema if exists live_replica cascade")
    conn.execute("create schema live_replica")
    conn.execute("set search_path to live_replica")
    try:
        conn.execute(old_sql)
        conn.execute("""insert into reviews (installation_id, repo, pr, head_sha, status, model)
                        values (1, 'o/r', 5, 'old', 'done', 'glm')""")
        conn.execute("""insert into comments (review_id, path, line, severity, category, message)
                        values (1, 'a.py', 3, 'high', 'bug', 'kept')""")
        db.init(conn)
        db.init(conn)  # a restart applies nothing twice
        assert [v for (v,) in conn.execute("select version from schema_migrations order by 1")] == [1, 2, 3, 4, 5]
        assert db.last_review(conn, "o/r", 5) == db.LastReview(sha="old", unreviewed=[])
        assert conn.execute("select message from comments").fetchone() == ("kept",)
        rls = dict(conn.execute("""select c.relname, c.relrowsecurity from pg_class c
                                   join pg_namespace n on n.oid = c.relnamespace
                                   where n.nspname = 'live_replica' and c.relkind = 'r'""").fetchall())
        assert rls == {"reviews": True, "comments": True, "schema_migrations": True, "llm_usage": True,
                       "live_comments": True}
    finally:
        conn.execute("drop schema live_replica cascade")
        conn.close()


def test_live_progress_round_trip_and_reset_per_attempt(conns):
    from vibereview.review import Comment

    a, _ = conns
    add(a)
    job = db.claim(a)
    db.start_progress(a, job, "base1", None)
    c = Comment(path="x.py", line=2, severity="high", category="bug", message="m")
    db.record_progress(a, job, 1, 3, [c])
    view, comments = db.job_with_comments(a, job.id)
    assert (view.base_sha, view.since_sha, view.files_done, view.files_total) == ("base1", None, 1, 3)
    assert [(x.path, x.line) for x in comments] == [("x.py", 2)]
    db.start_progress(a, job, "base1", "s0")  # a retry starts clean
    assert db.job_with_comments(a, job.id)[1] == []
    assert [j.id for j in db.recent_jobs(a)] == [job.id]
    assert db.job_with_comments(a, 999) == (None, [])
