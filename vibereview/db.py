"""Postgres (Supabase) storage and job queue.

The queue is a table, not Redis: a review job is a row, so "enqueue exactly once"
is a UNIQUE constraint and "claim exactly once" is FOR UPDATE SKIP LOCKED. One
fewer service to run; a few jobs per minute is far below what Postgres handles.
"""

from __future__ import annotations

import os
from datetime import datetime

import psycopg
from psycopg.rows import class_row
from pydantic import BaseModel

MAX_ATTEMPTS = 3
# Renewed before every model batch and before posting, so it only has to outlast one
# step: a checkout (<= 120 s) or one batch (90 s timeout x 3 tries).
LEASE_SECONDS = 600

# Versioned, append-only: never edit an applied migration; add the next number.
# Migration 1 uses IF NOT EXISTS so a database created before migrations existed adopts it cleanly.
BASELINE = """
create table if not exists reviews (
    id              bigserial primary key,
    kind            text not null default 'review' check (kind in ('review', 'feedback')),
    installation_id bigint not null,
    repo            text not null,
    pr              int not null,
    head_sha        text not null,
    status          text not null default 'queued'
                    check (status in ('queued', 'running', 'done', 'failed')),
    attempts        int not null default 0,
    available_at    timestamptz not null default now(),
    lease_until     timestamptz,
    detail          text,   -- last error, or why a job ended without posting
    created_at      timestamptz not null default now(),
    finished_at     timestamptz,
    -- metrics, filled when a review is posted
    model           text,
    prompt_version  text,
    prompt_tokens   int,
    completion_tokens int,
    duration_ms     int,
    unique (repo, pr, head_sha, kind)
);
create index if not exists reviews_queue on reviews (available_at) where status in ('queued', 'running');
-- Files a posted review did not cover; the next push reviews them in full. (Added after
-- the first deploy of this table, hence the idempotent ALTER.)
alter table reviews add column if not exists unreviewed text[] not null default '{}';

-- One row per posted comment. Feedback lives here too: it is one-to-one with the
-- comment, so a separate table would only add a join.
create table if not exists comments (
    id                bigserial primary key,
    review_id         bigint not null references reviews (id) on delete cascade,
    path              text not null,
    line              int not null,
    severity          text not null,
    category          text not null,
    message           text not null,
    github_comment_id bigint,
    thumbs_up         int,
    thumbs_down       int,
    line_changed      boolean,  -- edited before merge: the strongest "it was useful" signal
    collected_at      timestamptz
);
create index if not exists comments_review on comments (review_id);
"""

MIGRATIONS: list[tuple[int, str]] = [
    (1, BASELINE),
    # Supabase also serves the public schema over its REST API. With RLS on and no policies,
    # that API sees nothing; the app connects as the table owner, which RLS does not restrict.
    (2, """alter table reviews enable row level security;
           alter table comments enable row level security;
           alter table schema_migrations enable row level security;"""),
    # Set the moment a review is posted: a job reclaimed after a crash must not post again.
    (3, "alter table reviews add column if not exists github_review_id bigint;"),
    # Model requests per UTC day: free tiers cap requests, and a shared counter is the
    # only way several workers can respect that cap together.
    (4, """create table if not exists llm_usage (day date primary key, requests int not null);
           alter table llm_usage enable row level security;"""),
    # Live page: what a review covers and how far it got, plus comments as each batch
    # finishes (before the review is posted). Diffs are not stored: the page fetches them.
    (5, """alter table reviews add column if not exists base_sha text;
           alter table reviews add column if not exists since_sha text;
           alter table reviews add column if not exists files_total int;
           alter table reviews add column if not exists files_done int;
           create table if not exists live_comments (
               id         bigserial primary key,
               review_id  bigint not null references reviews (id) on delete cascade,
               attempt    int not null,
               path       text not null,
               line       int not null,
               severity   text not null,
               category   text not null,
               message    text not null,
               created_at timestamptz not null default now());
           create index if not exists live_comments_review on live_comments (review_id, attempt);
           alter table live_comments enable row level security;"""),
]


class Job(BaseModel):
    id: int
    kind: str
    installation_id: int
    repo: str
    pr: int
    head_sha: str
    attempts: int  # also the fencing token: a reclaimed job has a higher number
    created_at: datetime
    github_review_id: int | None = None


def connect(url: str | None = None) -> psycopg.Connection:
    # prepare_threshold=None: Supabase's transaction pooler cannot hold prepared statements.
    return psycopg.connect(url or os.environ["DATABASE_URL"], autocommit=True, prepare_threshold=None)


def init(conn: psycopg.Connection) -> None:
    """Apply pending migrations once, even when web and worker start at the same moment."""
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(724301)")  # serializes concurrent starters
        conn.execute("""create table if not exists schema_migrations (
                            version int primary key, applied_at timestamptz not null default now())""")
        applied = {v for (v,) in conn.execute("select version from schema_migrations")}
        for version, sql in MIGRATIONS:
            if version not in applied:
                conn.execute(sql)
                conn.execute("insert into schema_migrations (version) values (%s)", (version,))


def enqueue(conn, kind: str, installation_id: int, repo: str, pr: int, head_sha: str) -> bool:
    """False when this exact job already exists: GitHub redelivered the event."""
    cur = conn.execute(
        """insert into reviews (kind, installation_id, repo, pr, head_sha) values (%s, %s, %s, %s, %s)
           on conflict (repo, pr, head_sha, kind) do nothing""",
        (kind, installation_id, repo, pr, head_sha),
    )
    return cur.rowcount == 1


def claim(conn) -> Job | None:
    """Take the oldest ready job, or one whose worker died (lease expired)."""
    conn.execute(
        """update reviews set status = 'failed', detail = coalesce(detail, 'worker lost the job too many times'),
                  finished_at = now()
           where status = 'running' and lease_until < now() and attempts >= %s""",
        (MAX_ATTEMPTS,),
    )
    with conn.cursor(row_factory=class_row(Job)) as cur:
        cur.execute(
            """update reviews set status = 'running', attempts = attempts + 1,
                      lease_until = now() + make_interval(secs => %s)
               where id = (
                   select id from reviews
                   where available_at <= now() and attempts < %s
                     and (status = 'queued' or (status = 'running' and lease_until < now()))
                   order by available_at
                   for update skip locked
                   limit 1)
               returning id, kind, installation_id, repo, pr, head_sha, attempts, created_at, github_review_id""",
            (LEASE_SECONDS, MAX_ATTEMPTS),
        )
        return cur.fetchone()


class LastReview(BaseModel):
    sha: str
    unreviewed: list[str]


class PendingFeedback(BaseModel):
    id: int
    github_comment_id: int
    path: str
    line: int
    review_sha: str


def renew_lease(conn, job: Job) -> bool:
    """Extend our lease; False if another worker reclaimed the job (it bumped attempts)."""
    cur = conn.execute(
        """update reviews set lease_until = now() + make_interval(secs => %s)
           where id = %s and status = 'running' and attempts = %s""",
        (LEASE_SECONDS, job.id, job.attempts),
    )
    return cur.rowcount == 1


def spend_request(conn) -> int:
    """Count one model request against today's (UTC) budget; returns today's total."""
    return conn.execute(
        """insert into llm_usage (day, requests) values ((now() at time zone 'utc')::date, 1)
           on conflict (day) do update set requests = llm_usage.requests + 1 returning requests"""
    ).fetchone()[0]


def defer_to_tomorrow(conn, job: Job, detail: str) -> None:
    """Requeue for the next UTC day without using up an attempt."""
    conn.execute(
        """update reviews set status = 'queued', attempts = attempts - 1, lease_until = null, detail = %s,
                  available_at = date_trunc('day', now() at time zone 'utc') at time zone 'utc' + interval '1 day'
           where id = %s""",
        (detail, job.id),
    )


class JobView(BaseModel):
    id: int
    kind: str
    repo: str
    pr: int
    head_sha: str
    status: str
    attempts: int
    detail: str | None
    created_at: datetime
    finished_at: datetime | None
    installation_id: int
    base_sha: str | None
    since_sha: str | None  # set when only the changes since this commit were reviewed
    files_total: int | None
    files_done: int | None
    github_review_id: int | None


class LiveComment(BaseModel):
    path: str
    line: int
    severity: str
    category: str
    message: str


def start_progress(conn, job: Job, base_sha: str, since_sha: str | None) -> None:
    """A new attempt starts from scratch: its earlier live comments are dropped."""
    with conn.transaction():
        conn.execute("""update reviews set base_sha = %s, since_sha = %s, files_total = null, files_done = 0
                        where id = %s""", (base_sha, since_sha, job.id))
        conn.execute("delete from live_comments where review_id = %s", (job.id,))


def record_progress(conn, job: Job, files_done: int, files_total: int, comments: list) -> None:
    with conn.transaction():
        conn.execute("update reviews set files_done = %s, files_total = %s where id = %s",
                     (files_done, files_total, job.id))
        with conn.cursor() as cur:
            cur.executemany(
                """insert into live_comments (review_id, attempt, path, line, severity, category, message)
                   values (%s, %s, %s, %s, %s, %s, %s)""",
                [(job.id, job.attempts, c.path, c.line, c.severity, c.category, c.message) for c in comments])


JOB_COLUMNS = """id, kind, repo, pr, head_sha, status, attempts, detail, created_at, finished_at, installation_id,
                 base_sha, since_sha, files_total, files_done, github_review_id"""


def recent_jobs(conn, limit: int = 30) -> list[JobView]:
    with conn.cursor(row_factory=class_row(JobView)) as cur:
        cur.execute(f"select {JOB_COLUMNS} from reviews order by id desc limit %s", (limit,))
        return cur.fetchall()


def job_with_comments(conn, job_id: int) -> tuple[JobView | None, list[LiveComment]]:
    with conn.cursor(row_factory=class_row(JobView)) as cur:
        job = cur.execute(f"select {JOB_COLUMNS} from reviews where id = %s", (job_id,)).fetchone()
    if job is None:
        return None, []
    with conn.cursor(row_factory=class_row(LiveComment)) as cur:
        comments = cur.execute(
            """select path, line, severity, category, message from live_comments
               where review_id = %s order by id""", (job_id,)).fetchall()
    return job, comments


def mark_posted(conn, job_id: int, github_review_id: int) -> None:
    conn.execute("update reviews set github_review_id = %s where id = %s", (github_review_id, job_id))


def finish(conn, job_id: int, detail: str | None = None) -> None:
    conn.execute(
        "update reviews set status = 'done', detail = %s, lease_until = null, finished_at = now() where id = %s",
        (detail, job_id),
    )


def save_review(conn, job_id: int, model: str, prompt_version: str, prompt_tokens: int,
                completion_tokens: int, duration_ms: int, posted: list[tuple], unreviewed: list[str]) -> None:
    """posted: (Comment, github_comment_id or None). One transaction: metrics and comments together."""
    with conn.transaction():
        conn.execute(
            """update reviews set model = %s, prompt_version = %s, prompt_tokens = %s,
                      completion_tokens = %s, duration_ms = %s, unreviewed = %s where id = %s""",
            (model, prompt_version, prompt_tokens, completion_tokens, duration_ms, unreviewed, job_id),
        )
        with conn.cursor() as cur:
            cur.executemany(
                """insert into comments (review_id, path, line, severity, category, message, github_comment_id)
                   values (%s, %s, %s, %s, %s, %s, %s)""",
                [(job_id, c.path, c.line, c.severity, c.category, c.message, gid) for c, gid in posted],
            )


def last_review(conn, repo: str, pr: int) -> LastReview | None:
    """The latest posted review of this PR: its commit, and the files it did not cover."""
    with conn.cursor(row_factory=class_row(LastReview)) as cur:
        cur.execute(
            """select head_sha as sha, unreviewed from reviews
               where repo = %s and pr = %s and kind = 'review' and model is not null
               order by finished_at desc limit 1""",
            (repo, pr),
        )
        return cur.fetchone()


def pending_feedback(conn, repo: str, pr: int) -> list[PendingFeedback]:
    with conn.cursor(row_factory=class_row(PendingFeedback)) as cur:
        cur.execute(
            """select c.id, c.github_comment_id, c.path, c.line, r.head_sha as review_sha
               from comments c join reviews r on r.id = c.review_id
               where r.repo = %s and r.pr = %s and c.github_comment_id is not null and c.collected_at is null""",
            (repo, pr),
        )
        return cur.fetchall()


def save_feedback(conn, rows: list[tuple[int, int, int, bool | None]]) -> None:
    """rows: (comment id, thumbs_up, thumbs_down, line_changed)."""
    with conn.cursor() as cur:
        cur.executemany(
            """update comments set thumbs_up = %s, thumbs_down = %s, line_changed = %s, collected_at = now()
               where id = %s""",
            [(up, down, changed, cid) for cid, up, down, changed in rows],
        )


def stats(conn) -> dict:
    """Aggregates only: no repo names or code leave the database."""
    reviews = conn.execute(
        """select count(*) filter (where status = 'done' and model is not null),
                  count(*) filter (where status = 'failed'),
                  count(*) filter (where status in ('queued', 'running')),
                  coalesce(round(avg(duration_ms) filter (where model is not null)), 0)::int,
                  coalesce(sum(prompt_tokens), 0)::int, coalesce(sum(completion_tokens), 0)::int
           from reviews where kind = 'review'"""
    ).fetchone()
    comments = conn.execute(
        """select count(*), count(*) filter (where collected_at is not null),
                  count(*) filter (where line_changed or thumbs_up > 0),
                  coalesce(sum(thumbs_up), 0)::int, coalesce(sum(thumbs_down), 0)::int
           from comments"""
    ).fetchone()
    keys = ["reviews_posted", "reviews_failed", "reviews_pending", "avg_duration_ms", "prompt_tokens", "completion_tokens"]
    out = dict(zip(keys, reviews))
    total, collected, acted, up, down = comments
    out |= {"comments": total, "comments_with_feedback": collected, "thumbs_up": up, "thumbs_down": down,
            "acted_on_rate": round(acted / collected, 3) if collected else None}
    return out


def fail(conn, job: Job, error: str, retry: bool) -> None:
    """Retry later with exponential backoff (30s, 60s, ...), or give up for good."""
    if retry and job.attempts < MAX_ATTEMPTS:
        conn.execute(
            """update reviews set status = 'queued', detail = %s, lease_until = null,
                      available_at = now() + make_interval(secs => %s) where id = %s""",
            (error, 30 * 2 ** (job.attempts - 1), job.id),
        )
    else:
        conn.execute(
            "update reviews set status = 'failed', detail = %s, lease_until = null, finished_at = now() where id = %s",
            (error, job.id),
        )
