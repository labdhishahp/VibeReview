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

| Variable | Needed for |
|---|---|
| `OPENROUTER_API_KEY` | real reviews (unset: a mock model, no network) |
| `LLM_MODEL`, `LLM_MAX_OUTPUT_TOKENS`, `LLM_REASONING_EFFORT`, `LLM_BASE_URL` | optional; default `nvidia/nemotron-3-ultra-550b-a55b:free`, 4000, `low`, OpenRouter |
| `DATABASE_URL` | App mode; Supabase **Session pooler** string |
| `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_WEBHOOK_SECRET` | App mode |
| `RUN_WORKER=1` | run the worker inside the web process (free hosting) |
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

### Registering the GitHub App

1. GitHub → Settings → Developer settings → GitHub Apps → New.
2. Webhook URL: `https://<your-host>/webhook`; set a webhook secret (`GITHUB_WEBHOOK_SECRET`).
3. Permissions: **Pull requests: read & write**, **Contents: read**, **Metadata: read**. Nothing else.
4. Subscribe to the **Pull request** event.
5. Generate a private key; put its PEM text in `GITHUB_APP_PRIVATE_KEY` (newlines as `\n`) and the App ID in `GITHUB_APP_ID`.
6. Install the app on a repository and open a PR.

### Deploying (Render, free)

`render.yaml` defines one free web service that also runs the worker. Create it
from the blueprint, set the secrets in the dashboard, and point the GitHub App's
webhook at it. The dashboard is at `/`, JSON metrics at `/stats`, health at `/health`.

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
- On free hosting the service sleeps when idle; the first event after a quiet spell is slow.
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
