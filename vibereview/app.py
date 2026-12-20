"""Webhook receiver: verify, enqueue, answer fast.

GitHub waits about 10 seconds for a reply and a review takes much longer, so
this endpoint never reviews anything. It records a job and returns; the worker
does the slow part.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from . import db, env
from .github import GitHubError

load_dotenv()
log = logging.getLogger("vibereview.app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    for warning in env.require("web"):  # fail the deploy loudly on bad configuration
        log.warning(warning)
    # Idempotent: web and worker can start in any order on a fresh database.
    with db.connect() as conn:
        db.init(conn)
    if os.environ.get("RUN_WORKER") == "1":
        # Free hosting has no background-worker service: run the worker beside the web app.
        from . import llm as llm_mod
        from . import worker

        app.state.stop = threading.Event()
        app.state.worker = threading.Thread(target=worker.run_forever, args=(llm_mod.from_env(),),
                                            kwargs={"stop": app.state.stop}, daemon=True, name="worker")
        app.state.worker.start()
    yield
    if getattr(app.state, "stop", None):  # uvicorn got SIGTERM: let the worker finish its job
        app.state.stop.set()
        app.state.worker.join(timeout=25)


app = FastAPI(title="VibeReview", lifespan=lifespan)

REVIEW_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}


def verify_signature(secret: str, body: bytes, signature: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)  # constant time: no timing side channel


def installation_allowed(installation_id: int) -> bool:
    """ALLOWED_INSTALLATIONS="123,456" limits who can spend this deployment's model quota.
    Unset allows all: keep the GitHub App itself private ("Only on this account") then."""
    allowed = os.environ.get("ALLOWED_INSTALLATIONS", "").strip()
    return not allowed or str(installation_id) in {a.strip() for a in allowed.split(",")}


def enqueue_job(kind: str, payload: dict) -> bool:
    pr = payload["pull_request"]
    with db.connect() as conn:
        # shortcut: a connection per event; add a pool if webhook volume ever matters.
        return db.enqueue(conn, kind, payload["installation"]["id"], payload["repository"]["full_name"],
                          pr["number"], pr["head"]["sha"])


WORKER_STALL_SECONDS = 900  # longer than any single step, which all call worker.beat()


@app.get("/health")
def health(request: Request):
    thread = getattr(request.app.state, "worker", None)
    if thread is None:
        return {"ok": True}
    from . import worker

    stalled = time.monotonic() - worker.last_beat > WORKER_STALL_SECONDS
    if not thread.is_alive() or stalled:
        # 503 makes the host restart the service instead of queueing reviews nobody processes.
        return JSONResponse({"ok": False, "worker": "dead" if not thread.is_alive() else "stalled"}, 503)
    return {"ok": True, "worker": "running"}


@app.post("/webhook", status_code=202)
async def webhook(request: Request, x_hub_signature_256: str = Header(""), x_github_event: str = Header("")):
    body = await request.body()
    if not verify_signature(os.environ["GITHUB_WEBHOOK_SECRET"], body, x_hub_signature_256):
        raise HTTPException(401, "bad signature")
    if x_github_event != "pull_request":
        return {"ignored": x_github_event}  # ping, installation, ...
    payload = json.loads(body)
    if not installation_allowed(payload["installation"]["id"]):
        return {"ignored": "installation not allowed"}
    action, pr = payload["action"], payload["pull_request"]
    if action in REVIEW_ACTIONS and not pr.get("draft"):
        return {"queued": await run_in_threadpool(enqueue_job, "review", payload)}
    if action == "closed":  # merged or not: the developer's verdict on our comments is final
        return {"queued": await run_in_threadpool(enqueue_job, "feedback", payload)}
    return {"ignored": action}


def read_stats() -> dict:
    with db.connect() as conn:
        return db.stats(conn)


@app.get("/stats")
async def stats() -> dict:
    return await run_in_threadpool(read_stats)


@app.get("/", response_class=HTMLResponse)
async def dashboard() -> str:
    s = await run_in_threadpool(read_stats)
    rate = "n/a" if s["acted_on_rate"] is None else f"{s['acted_on_rate']:.0%}"
    rows = "".join(f"<tr><td>{html.escape(k.replace('_', ' '))}</td><td>{v}</td></tr>" for k, v in s.items())
    return (f"<!doctype html><title>VibeReview</title><style>body{{font:15px system-ui;max-width:40em;margin:3em auto}}"
            f"td{{padding:.3em 1em;border-bottom:1px solid #ddd}}</style><h1>VibeReview</h1>"
            f"<p>Comments developers acted on: <b>{rate}</b> (edited the line or gave 👍)</p><table>{rows}</table>")


# --- live page: token-protected, diffs fetched from GitHub on demand -------------------

LIVE_PAGE = Path(__file__).with_name("live.html")
MAX_DIFF_CHARS = 500_000
# The page only talks to this origin and renders everything as text: no third-party code.
LIVE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                               "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
_tokens = None


def dashboard_token() -> str:
    return os.environ.get("DASHBOARD_TOKEN", "").strip()


def require_dashboard(authorization: str = Header("")) -> None:
    token = dashboard_token()
    if not token:
        raise HTTPException(404)  # feature off: do not reveal that it exists
    if not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "bad token")


def github_for(installation_id: int):
    global _tokens
    if _tokens is None:
        from .worker import TokenCache
        _tokens = TokenCache(os.environ["GITHUB_APP_ID"], env.private_key())
    return _tokens.github(installation_id)


@lru_cache(maxsize=64)  # shortcut: per-process cache; a diff between two fixed commits never changes
def cached_diff(installation_id: int, repo: str, base: str, head: str) -> str:
    return github_for(installation_id).compare_diff(repo, base, head)


@app.get("/live", response_class=HTMLResponse)
def live_page():
    if not dashboard_token():
        raise HTTPException(404)
    return HTMLResponse(LIVE_PAGE.read_text(encoding="utf-8"), headers=LIVE_HEADERS)


@app.get("/api/jobs", dependencies=[Depends(require_dashboard)])
def api_jobs() -> list[dict]:
    with db.connect() as conn:
        return [j.model_dump(mode="json") for j in db.recent_jobs(conn)]


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_dashboard)])
def api_job(job_id: int) -> dict:
    with db.connect() as conn:
        job, comments = db.job_with_comments(conn, job_id)
    if job is None:
        raise HTTPException(404)
    truncated = False

    def diff(base: str | None) -> str | None:
        nonlocal truncated
        if not base:
            return None  # not started yet, or a full review (no "since" diff)
        try:
            text = cached_diff(job.installation_id, job.repo, base, job.head_sha)
        except GitHubError as e:
            log.warning("diff for job %s unavailable: GitHub %s", job.id, e.status)
            return f"(diff unavailable: GitHub returned {e.status})"
        truncated |= len(text) > MAX_DIFF_CHARS
        return text[:MAX_DIFF_CHARS]

    return {"job": job.model_dump(mode="json"), "comments": [c.model_dump() for c in comments],
            "pr_diff": diff(job.base_sha), "since_diff": diff(job.since_sha), "truncated": truncated}
