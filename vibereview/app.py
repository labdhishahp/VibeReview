"""Webhook receiver: verify, enqueue, answer fast.

GitHub waits about 10 seconds for a reply and a review takes much longer, so
this endpoint never reviews anything. It records a job and returns; the worker
does the slow part.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from . import db

load_dotenv()
app = FastAPI(title="VibeReview")

REVIEW_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}


def verify_signature(secret: str, body: bytes, signature: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)  # constant time: no timing side channel


def enqueue_job(kind: str, payload: dict) -> bool:
    pr = payload["pull_request"]
    with db.connect() as conn:
        # shortcut: a connection per event; add a pool if webhook volume ever matters.
        return db.enqueue(conn, kind, payload["installation"]["id"], payload["repository"]["full_name"],
                          pr["number"], pr["head"]["sha"])


@app.get("/health")
def health() -> dict:
    return {"ok": True}


@app.post("/webhook", status_code=202)
async def webhook(request: Request, x_hub_signature_256: str = Header(""), x_github_event: str = Header("")):
    body = await request.body()
    if not verify_signature(os.environ["GITHUB_WEBHOOK_SECRET"], body, x_hub_signature_256):
        raise HTTPException(401, "bad signature")
    if x_github_event != "pull_request":
        return {"ignored": x_github_event}  # ping, installation, ...
    payload = json.loads(body)
    action, pr = payload["action"], payload["pull_request"]
    if action in REVIEW_ACTIONS and not pr.get("draft"):
        return {"queued": await run_in_threadpool(enqueue_job, "review", payload)}
    return {"ignored": action}
