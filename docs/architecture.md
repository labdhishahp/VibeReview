# VibeReview architecture

## 1. Problem

Code review spends senior attention on basic issues: a hardcoded credential, an
unguarded `None`, a signature change that breaks a caller. An LLM can catch many
of these first, but only if it is trustworthy: comments on the right line,
little noise, no leaked secrets, no duplicate reviews, and evidence that it helps.

## 2. System overview

```
                 ┌─────────────── GitHub ───────────────┐
                 │  PR opened / pushed / closed          │
                 └──────┬───────────────────▲────────────┘
            signed webhook                  │ REST: diff, compare, review, reactions
                        ▼                   │
  ┌──────────────── web (FastAPI) ───┐      │
  │ /webhook: verify HMAC, insert    │      │
  │   job, reply 202 (< 1 s)         │      │
  │ /, /stats: aggregates only       │      │
  └──────────────┬───────────────────┘      │
                 ▼                           │
  ┌────── Postgres (Supabase) ───────┐      │
  │ reviews: jobs + metrics          │      │
  │ comments: posted + feedback      │      │
  └──────────────┬───────────────────┘      │
                 ▼ claim: FOR UPDATE SKIP LOCKED, lease
  ┌───────────── worker ─────────────────────┴──────────┐
  │ 1. skip if superseded / closed                       │
  │ 2. diff → parse → filter → secrets → risk order      │
  │ 3. lines new since last review (compare API)         │
  │ 4. shallow checkout → git grep usages (context)      │
  │ 5. batches ≤ 8k tokens → LLM → validate → post once  │
  │ 6. record tokens, latency, comment ids               │
  └──────────────────────────────────────────────────────┘
```

| Module | Responsibility |
|---|---|
| `diff.py` | Unified diff → per-file added/removed lines with real line numbers |
| `review.py` | Filtering, budget, batching, prompt, reply validation |
| `scrub.py` | Secret detection and redaction |
| `context.py` | Usages of changed functions; token-safe shallow checkout |
| `llm.py` | OpenAI-compatible client with an explicit failure policy; mock |
| `github.py` | REST calls, App authentication, comment rendering |
| `db.py` | Schema, job queue, metrics, feedback, stats |
| `app.py` / `worker.py` | Webhook receiver / job processing |

## 3. Key decisions and trade-offs

**Central service instead of per-repo scripts.** The Action mode works but copies
the prompt, model choice and key into every repo and cannot keep metrics. The
App keeps one key, one prompt, one dashboard; repos only install the app.

**Acknowledge, then work.** GitHub waits ~10 s for a webhook reply; a review takes
30 s or more. The endpoint verifies the signature (constant-time compare),
inserts a row and returns 202. All slow work happens in the worker.

**Postgres as the queue, not Redis/Celery.** A job is a row. `UNIQUE (repo, pr,
head_sha, kind)` makes a redelivered event a no-op; `FOR UPDATE SKIP LOCKED`
gives each job to exactly one worker; a lease (`lease_until`) lets another
worker take over a job whose worker died. Retries back off 30 s, 60 s and stop
after 3 attempts. Trade-off: far lower throughput than a broker, which is
irrelevant at a few reviews per minute, against one fewer service to run.

**One posted review per commit.** Four guards, each for a different failure:
1. The lease is renewed before every model batch and before posting, with the
   job's attempt number as a fencing token: a worker whose job was reclaimed
   finds out (`renew_lease` returns false) and stops without posting.
2. The GitHub review id is stored (`github_review_id`) immediately after the
   POST; a job reclaimed after a crash sees it and does not post again.
3. A crash between the POST and that write is covered on retry: the worker looks
   for its own review (`### VibeReview` on the same commit) and adopts it.
4. After posting, later failures (comment ids, metrics) are logged, never retried.
The remaining window is a crash between GitHub accepting the POST and the
response arriving, which guard 3 also catches on the next attempt.

**Line-number honesty.** The model sees `L<n> + code`. Comments are validated
against the parsed diff; invented paths or lines are dropped, because GitHub
rejects them and a wrong-line comment is worse than none. If GitHub still
rejects the inline comments (e.g. the PR moved on), the findings are posted in
the summary instead of being lost.

**Batching for a request-limited free tier.** OpenRouter's free models allow 50
requests per day. Files are risk-ordered (source before tests and docs, larger
changes first) and packed into batches of ≤ 8k tokens. Trade-off: a malformed
reply loses the whole batch, which is reported as "not reviewed".

**Context by grep, not an index.** For functions the diff defines or changes,
`git grep -w` finds usages in a shallow checkout of the PR commit; up to 1.5k
characters per file go to the model as read-only evidence. No build step and
any language, at the cost of name collisions, which the model filters well.

**Incremental re-review.** After a push, only lines added since the last
reviewed commit (from the compare API) stay marked as added; earlier lines are
shown as context. The model cannot repeat itself, and an empty increment costs
no model call. After a force-push the compare fails and a full review runs.
Files the last posted review did not cover (`reviews.unreviewed`) are added to
the scope in full, so a skipped file is never lost to incremental review. A
review with model failures is not posted while retries remain, so a commit is
only ever a baseline for what it actually reviewed.

**Model choice.** `nvidia/nemotron-3-ultra-550b-a55b:free` (55B active of 550B,
1M context): it caught all 6 planted bugs with no comments on the clean cases.
`z-ai/glm-5.3:free` was the first pick on coding benchmarks and JSON support, but
its free tier was rate-limited upstream on two attempts; a free model that is not
available reviews nothing. Nemotron has no JSON mode, so every reply is still
validated and a malformed one is reported, not posted. Reasoning effort is `low`
and output capped at 4k tokens; the model is one `LLM_MODEL` line in `.env`.
`openrouter/free` was rejected because it routes to a random model, which makes
quality unmeasurable.

**Live page.** `/live` shows each job's progress, the whole-PR diff
(`base...head`), the diff since the previous review (`since...head`) and the
comments of the current attempt as each batch finishes (`live_comments`, written
by the worker's `after_batch` hook and cleared when an attempt restarts). Diffs
are fetched from GitHub on view and cached in memory per commit pair, so no code
is stored. Access needs `DASHBOARD_TOKEN`, carried in the URL fragment and sent
as a bearer header; the page renders everything as text under a strict CSP.
Polling every 2 s instead of server-sent events: simpler, and fast enough to watch.

## 4. Failure handling

| Failure | Behaviour |
|---|---|
| Forged webhook | 401, nothing stored |
| Duplicate webhook | unique constraint; no second job |
| LLM 429 / 5xx / network | 2 in-call retries; then nothing is posted and the job retries (30 s, 60 s). On the last attempt the partial review is posted and its missing files are carried into the next push |
| LLM key rejected | job failed, worker stops: one wasted request, not a queue's worth |
| Malformed model reply | same as above: a retry may succeed |
| File too large / budget used up | posted at once (a retry would skip it again), listed as not reviewed, carried into the next push |
| GitHub 5xx / 429 / rate-limit 403 before posting | job retried with backoff |
| GitHub 404 / other 403 (repo gone, permission removed) | job failed at once: a retry cannot succeed |
| Diff too large for GitHub (406) | one "too large to review" notice, no retry |
| Daily model request budget spent (`llm_usage`) | job deferred to the next UTC day without using an attempt |
| Inline comments rejected (422) | findings posted in the summary |
| Worker crash | lease expires, another worker resumes; a posted review is adopted, not reposted |
| Database connection lost | worker reconnects with backoff (1 s .. 60 s) instead of exiting |
| Worker thread dead or stalled (`RUN_WORKER=1`) | `/health` returns 503 so the host restarts the service |
| `RUN_WORKER=1` without app credentials | startup fails, so the deploy fails visibly |
| Newer commit pushed | old job ends as "superseded" without a model call |
| Checkout fails | review continues without usages |
| Bug in our code | job marked failed, never retried |

## 5. Security

- Webhooks are HMAC-verified. App tokens are minted per installation for one
  hour from a JWT signed with the app's private key; no long-lived token exists.
- The checkout passes the token in an HTTP header, never in the URL, so it
  cannot leak through error messages or `.git/config`.
- Secrets are redacted from everything sent to the model (added, context and
  removed lines, and usages from other files). Secrets the PR adds also get a
  deterministic comment; the model's own comment on that line is dropped.
- The diff is untrusted input: the prompt says so, the model has no tools, and
  its output is only ever parsed into comments. Model text is neutralized before
  posting (`@mentions`, markdown links and images, autolinks, HTML), so a crafted
  PR cannot make the bot ping people or post phishing links under its name.
- Provider error text never appears on a PR; it goes to logs and the database.
- `ALLOWED_INSTALLATIONS` limits which installations can spend the model quota;
  the GitHub App should also be registered as private ("Only on this account").
- Free model providers may retain prompts: see the README's data policy.
- App permissions: pull requests read/write, contents read, metadata read.
- `/stats` exposes aggregates only, never repo names or code.

## 6. Measuring quality

`eval/run_eval.py` reviews 8 small diffs, 6 with a planted bug (removed
parameter with a live caller, SQL injection, hardcoded secret, off-by-one,
`None` dereference, mutable default) and 2 clean ones, against a fixture repo so
usage context is exercised. It reports recall (planted bugs caught within one
line) and precision (comments that matched a planted bug), saved per model and
prompt version. A prompt or model change ships only if it does not regress.

In production, the dashboard's main number is the **acted-on rate**: comments
whose line was edited before merge or that got a 👍. Cost per review alone says
nothing about value; a cheap bot nobody listens to is worthless.

## 7. Testing

Tests never call a model: a scripted fake and a mock stand in, and GitHub is
faked with `httpx.MockTransport`. Queue semantics (dedupe, `SKIP LOCKED`, lease
recovery, backoff, metrics, migrations, RLS) run against a throwaway local
Postgres (pgserver) or CI's Postgres service, never the live database.

Schema changes are numbered migrations in `db.MIGRATIONS`, applied once under an
advisory lock (web and worker may start together) and recorded in
`schema_migrations`. Row Level Security is on for every table: Supabase serves
the public schema over its REST API, and with no policies that API sees nothing,
while the app, as table owner, is unaffected.

## 8. What I would improve with more time

- Run the eval on a larger, real-world set built from 👍 / 👎 feedback.
- Language-aware symbol extraction (tree-sitter) instead of a regex.
- Cache checkouts by commit; review very large PRs in multiple jobs.
- A dedicated worker process and a connection pool once traffic justifies them.
