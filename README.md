# VibeReview

An AI pull request reviewer that comments on the exact changed lines, only when
something is actually wrong, and measures whether developers found it useful.

Open a PR, and within a minute VibeReview posts one GitHub review: inline
comments marked 🔴 high / 🟠 medium / 🟡 low with a category (bug, security,
performance, maintainability), plus a summary that says honestly what it did
not review and why. When the PR closes, it records which comments developers
acted on.

Design and trade-offs: [docs/architecture.md](docs/architecture.md).

## How it works

```
GitHub ──webhook──► FastAPI /webhook ──insert job──► Postgres (Supabase)
                     (verify signature,                  ▲
                      reply 202 at once)                 │ claim (SKIP LOCKED, lease)
                                                         │
                     Worker ── PR diff + usages of changed functions ──► LLM (OpenRouter)
                        │                                                  │
                        └── one GitHub review with inline comments ◄──── validated JSON
```

What makes the comments trustworthy:

- **Line numbers are real.** The diff is rendered as `L12 + code`; a comment on
  a line that is not in the diff is dropped before posting.
- **Context beyond the diff.** Usages of changed functions elsewhere in the repo
  are found with `git grep` and shown to the model, so "this signature change
  breaks a caller in api.py" is catchable.
- **Secrets never reach the model.** They are redacted and get a deterministic comment.
- **Re-reviews judge only new commits**, so a push never repeats old comments.

## Watching reviews live

With `DASHBOARD_TOKEN` set, `https://<host>/live#t=<DASHBOARD_TOKEN>` shows each
incoming pull request as it is queued and reviewed: progress per file batch, the
whole-PR diff, the diff since the previous review, and comments appearing on their
lines as each batch finishes, before the review is posted to GitHub. Diffs are
fetched from GitHub when viewed and never stored; the token sits in the URL
fragment, which browsers do not send to servers. Unset, the page does not exist.

## Two ways to run it

| Mode | Setup | Good for |
|---|---|---|
| **GitHub Action** (`.github/workflows/vibereview.yml`) | add `OPENROUTER_API_KEY` as a repo secret | one repo, no server |
| **GitHub App** (`vibereview.app` + worker) | register an app, deploy, install on any repo | many repos, metrics, feedback |

## Setup

Requires Python 3.12+ and git.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env      # fill in what you need; see the table below
pytest                    # database tests run on a throwaway local Postgres (pgserver), never DATABASE_URL
```

Full reference with sources for every value: [docs/deployment.md](docs/deployment.md).

| Variable | Needed for |
|---|---|
| `OPENROUTER_API_KEY` | required by the worker and the Action; only `review <file.diff>` falls back to a mock without it |
| `LLM_MODEL`, `LLM_MAX_OUTPUT_TOKENS`, `LLM_REASONING_EFFORT`, `LLM_BASE_URL` | optional; default `nvidia/nemotron-3-ultra-550b-a55b:free`, 4000, `low`, OpenRouter |
| `DATABASE_URL` | App mode; Supabase **Session pooler** string |
| `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_WEBHOOK_SECRET` | App mode |
| `RUN_WORKER=1` | run the worker inside the web process (single-service hosting; leave unset on Railway) |
| `DASHBOARD_TOKEN` | enables the live page at `/live#t=<token>` (32+ random characters; needs the App credentials on the web service) |
| `ALLOWED_INSTALLATIONS` | comma-separated installation ids allowed to use this deployment (unset: all) |
| `LLM_DAILY_REQUESTS` | model requests per UTC day across all workers (default 45; free tier allows 50) |

Any OpenAI-compatible endpoint works: set `LLM_BASE_URL` and `LLM_MODEL`.

CI (`.github/workflows/ci.yml`) runs the tests against a Postgres service and the
eval harness with the mock model on every push; it needs no secrets. Direct
dependencies are pinned in `pyproject.toml`; bump them deliberately and rerun.

## Usage

```bash
# Review a local diff (prints JSON)
git diff main > change.diff
python -m vibereview review change.diff

# App mode, locally
uvicorn vibereview.app:app --port 8000     # webhook + dashboard at http://localhost:8000
python -m vibereview worker                # or set RUN_WORKER=1 above

# Measure review quality on planted bugs (8 model requests)
python eval/run_eval.py
```

### Deploying

Railway (web service + worker service), Supabase and the GitHub App are set up in
[docs/deployment.md](docs/deployment.md): every variable, where to get it, the
exact Railway settings, and a verification checklist. Check a configuration with
`python -m vibereview check web` or `python -m vibereview check worker`.

## Data policy

Diffs and short snippets of surrounding code are sent to the configured model
provider. OpenRouter's free (`:free`) models are often served by providers that
log prompts or train on them. **Do not install VibeReview on private or company
repositories while using a free model.** For those, use a paid model with a
no-retention policy (set `LLM_MODEL` / `LLM_BASE_URL`). Secrets matching known
patterns are redacted from everything sent, but redaction is a safety net, not a
guarantee.

## Assumptions

- Reviewing what changed is the job; the base branch is assumed reviewed already.
- Free model tier: requests are the scarce resource (50/day), so several files share one request.
- Reviews are advisory (`COMMENT`), never `REQUEST_CHANGES`: the bot cannot block a merge.

## Known limitations

- Usages are found by name (`git grep -w`), so common names can match unrelated code.
- Diffs over GitHub's limit (~20k lines) cannot be fetched; such PRs get a one-line "too large" notice.
- Token counts are estimated at ~4 characters per token.
- A host that sleeps when idle (e.g. Railway's serverless option) makes the first event after a quiet spell slow; keep it off for the web service.
- The evaluation set is small (8 cases): it catches regressions, it does not prove accuracy.
- A webhook GitHub could not deliver (e.g. while a free host was waking up) is not
  retried automatically; redeliver it from the app's "Advanced" settings page.
- A retry after a model failure re-runs every batch, including ones that succeeded.
- Only direct dependencies are pinned; transitive ones resolve at install time.

## Future improvements

- Cache checkouts per commit for large repositories.
- Language-aware symbol extraction (tree-sitter) instead of a definition regex.
- Grow the eval set from real PR comments developers marked 👍 / 👎.
- Per-repo settings (strictness, ignored paths) from a `.vibereview.yml`.
