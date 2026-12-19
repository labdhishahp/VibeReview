-- Schema the live Supabase database was created with (commit bf42375, Stage 4 smoke test).
-- Used to prove the current migrations upgrade it safely, without touching it.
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
