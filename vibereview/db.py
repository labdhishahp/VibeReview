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
LEASE_SECONDS = 300

SCHEMA = """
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
    error           text,
    created_at      timestamptz not null default now(),
    finished_at     timestamptz,
    unique (repo, pr, head_sha, kind)
);
create index if not exists reviews_queue on reviews (available_at) where status in ('queued', 'running');
"""


class Job(BaseModel):
    id: int
    kind: str
    installation_id: int
    repo: str
    pr: int
    head_sha: str
    attempts: int
    created_at: datetime


def connect(url: str | None = None) -> psycopg.Connection:
    # prepare_threshold=None: Supabase's transaction pooler cannot hold prepared statements.
    return psycopg.connect(url or os.environ["DATABASE_URL"], autocommit=True, prepare_threshold=None)


def init(conn: psycopg.Connection) -> None:
    conn.execute(SCHEMA)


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
        """update reviews set status = 'failed', error = coalesce(error, 'worker lost the job too many times'),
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
               returning id, kind, installation_id, repo, pr, head_sha, attempts, created_at""",
            (LEASE_SECONDS, MAX_ATTEMPTS),
        )
        return cur.fetchone()


def finish(conn, job_id: int, error: str | None = None) -> None:
    conn.execute(
        "update reviews set status = 'done', error = %s, lease_until = null, finished_at = now() where id = %s",
        (error, job_id),
    )


def fail(conn, job: Job, error: str, retry: bool) -> None:
    """Retry later with exponential backoff (30s, 60s, ...), or give up for good."""
    if retry and job.attempts < MAX_ATTEMPTS:
        conn.execute(
            """update reviews set status = 'queued', error = %s, lease_until = null,
                      available_at = now() + make_interval(secs => %s) where id = %s""",
            (error, 30 * 2 ** (job.attempts - 1), job.id),
        )
    else:
        conn.execute(
            "update reviews set status = 'failed', error = %s, lease_until = null, finished_at = now() where id = %s",
            (error, job.id),
        )
