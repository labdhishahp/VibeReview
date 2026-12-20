# Deploying VibeReview on Railway

Two Railway services from this repository, one external Supabase database, one
GitHub App. Nothing here is applied automatically: Railway's old `railway.toml`
config-as-code is deprecated for new services and its replacement
(`.railway/railway.ts`) needs Node tooling, so the settings below are entered in
the Railway dashboard.

```
GitHub ──webhook──► web service (uvicorn, /webhook, /health, /, /stats)
                          │ insert job
                          ▼
                  Supabase Postgres ◄── worker service (python -m vibereview worker) ──► OpenRouter
                                                    └──────────────► GitHub API (reviews)
```

## 1. Credentials and variables

Check any environment with `python -m vibereview check web` or `... check worker`:
it prints variable names and problems, never values.

| Variable | Service | Required | What it is | Where to get it |
|---|---|---|---|---|
| `DATABASE_URL` | web, worker | yes | Supabase Postgres connection string | Supabase → project → **Connect** → **Session pooler** (port 5432, user `postgres.<project-ref>`). Not the direct `db.<ref>.supabase.co` host: it is IPv6-only |
| `GITHUB_WEBHOOK_SECRET` | web | yes | Verifies that webhooks come from GitHub | Generate 32+ random bytes (`python -c "import secrets; print(secrets.token_hex(32))"`); put the same value in the GitHub App settings |
| `GITHUB_APP_ID` | worker | yes | Numeric App ID, used to sign app JWTs | GitHub App settings page → **About** → App ID |
| `GITHUB_APP_PRIVATE_KEY` | worker | yes | The App's private key (PEM) | GitHub App settings → **Private keys** → *Generate*. Paste the PEM as is (multi-line) or with newlines written as `\n` |
| `OPENROUTER_API_KEY` | worker | yes | Model API key. Without it the worker refuses to start: it never posts mock reviews | openrouter.ai → **Keys** (free) |
| `DASHBOARD_TOKEN` | web | optional | Enables the live page `/live#t=<token>`. The web service then also needs `GITHUB_APP_ID` and `GITHUB_APP_PRIVATE_KEY` (it fetches diffs as the App) | Generate 32+ random characters, like the webhook secret |
| `ALLOWED_INSTALLATIONS` | web | recommended | Comma-separated installation ids allowed to use this deployment | The number at the end of the URL of the installation's *Configure* page |
| `LLM_MODEL` | worker | no | Default `nvidia/nemotron-3-ultra-550b-a55b:free` | openrouter.ai model list |
| `LLM_DAILY_REQUESTS` | worker | no | Model requests per UTC day, all workers together (default 45; free tier: 50) | your choice |
| `LLM_BASE_URL`, `LLM_MAX_OUTPUT_TOKENS`, `LLM_REASONING_EFFORT` | worker | no | Defaults: OpenRouter, 4000, `low` | your choice |
| `RUN_WORKER` | — | no | Leave **unset** on Railway: the worker is its own service | — |
| `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` | worker | recommended | Seconds between SIGTERM and SIGKILL on redeploy (Railway's default is 0) | set `60` |

Not needed: an installation ID variable (it arrives with each webhook) and any
GitHub personal token (the worker mints 1-hour installation tokens itself).

Use a Railway **shared variable** for `DATABASE_URL` and reference it from both
services, so the two can never point at different databases.

## 2. Supabase

- Nothing to create by hand. On first start, web or worker applies the numbered
  migrations in `vibereview/db.py` under an advisory lock and records them in
  `schema_migrations`. The live database was created by an early version; the
  test `test_live_database_from_stage4_upgrades_cleanly_and_keeps_its_data`
  replays that exact schema locally and proves the upgrade keeps existing rows.
- Migrations enable Row Level Security on every table, so Supabase's REST API
  (anon key) sees nothing. The app connects as the table owner and is unaffected.
- The Session pooler (5432) is recommended. The transaction pooler (6543) also
  works: the code disables prepared statements and only uses transaction-scoped
  locks.

## 3. GitHub App

GitHub → Settings → Developer settings → GitHub Apps → **New GitHub App**:

- **Webhook URL**: `https://<web-service-domain>/webhook`
- **Webhook secret**: the `GITHUB_WEBHOOK_SECRET` value
- **Repository permissions**: Pull requests: *Read and write*; Contents: *Read*;
  Metadata: *Read* (mandatory). Nothing else.
- **Subscribe to events**: *Pull request* only
- **Where can this GitHub App be installed?** *Only on this account*
- After creating it: note the App ID, generate a private key, install the app on
  **one test repository**, and note the installation id for `ALLOWED_INSTALLATIONS`.

## 4. Railway services

Create a project, add the repository twice (**New → GitHub Repo**), and name the
services **`web`** and **`worker`**. Nothing else is required in the dashboard:

- `requirements.txt` lists the pinned dependencies (kept equal to `pyproject.toml` by a
  test). Railpack installs it before copying the source, so it must not contain `.`;
  the app runs from the source tree.
- `railpack.json` sets one start command, `python -m vibereview start`. It runs the
  worker when Railway's `RAILWAY_SERVICE_NAME` contains "worker", otherwise the web
  server on `$PORT`. Set `VIBEREVIEW_ROLE=web|worker` to choose explicitly.
- Both roles validate their configuration before starting and exit with the names
  of missing or malformed variables.
- Python comes from `.python-version` (3.12).

Recommended dashboard settings:

| Setting | web | worker |
|---|---|---|
| Healthcheck path | `/health` | none (no HTTP server) |
| Public networking | generate a domain | none |
| Restart policy | On failure, max 3 retries | On failure, max 3 retries |
| Replicas | 1 | 1 (more are safe: jobs are claimed with `SKIP LOCKED`) |

Equivalent explicit commands, if you prefer to set them per service: start
`uvicorn vibereview.app:app --host 0.0.0.0 --port $PORT` (web) or
`python -m vibereview worker` (worker); pre-deploy `python -m vibereview check web|worker`.

Why these choices:

- **Configuration check at start**: a missing or malformed variable stops the
  new deployment with a named error; the previous deployment keeps running.
- **Restart policy with a retry limit**: a crash is retried, but a rejected
  model key (the worker exits on purpose) cannot restart forever.
- **Draining**: on SIGTERM the worker stops claiming jobs and finishes the one
  it has. If SIGKILL comes first, the job's lease expires (10 minutes) and the
  next worker resumes it; a review that was already posted is detected and not
  posted again.
- **Separate worker service**: the web service answers webhooks in milliseconds;
  a long review never delays or times out a webhook.

## 5. First deploy and verification

1. Deploy `worker`, then `web`. Both logs should show migrations applying once
   (the second process finds them done).
2. `GET https://<web-domain>/health` → `{"ok": true}`.
3. GitHub App → **Advanced** → *Recent Deliveries*: the `ping` delivery should be
   answered with 202 (`{"ignored": "ping"}`).
4. Open a small pull request in the test repository. Within about a minute the
   worker log shows the job, and one review appears with inline comments.
5. Push another commit: the next review covers only the new lines.
6. Close the pull request: a feedback job runs; `/stats` shows the counts.

## 6. Operations

- **Redeliver** a webhook GitHub could not deliver: App → Advanced → Recent
  Deliveries → *Redeliver*.
- **Failed jobs**: `select id, repo, pr, detail from reviews where status = 'failed'`
  in the Supabase SQL editor.
- **Model key rejected**: the worker logs it and exits; fix
  `OPENROUTER_API_KEY` and redeploy the worker.
- **Rollback**: redeploy the previous deployment in Railway. Migrations only add
  columns and tables, so older code keeps working against the newer schema.
- **Data policy**: free OpenRouter models may log prompts. Do not install the app
  on private or company repositories while using a free model (see README).
