"""Environment validation per process role. Reports variable names, never values.

Both processes check at startup, so a misconfigured deploy fails at once with a
clear message instead of crashing on the first webhook or job.
`python -m vibereview check web|worker` runs the same checks by hand.
"""

from __future__ import annotations

import os
import re

ROLES = {
    "web": ["DATABASE_URL", "GITHUB_WEBHOOK_SECRET"],
    # No OPENROUTER_API_KEY means the mock model: never acceptable for real pull requests.
    "worker": ["DATABASE_URL", "GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY", "OPENROUTER_API_KEY"],
}
POSITIVE_INTS = ["LLM_DAILY_REQUESTS", "LLM_MAX_OUTPUT_TOKENS"]


def private_key() -> str:
    return os.environ.get("GITHUB_APP_PRIVATE_KEY", "").replace("\\n", "\n")  # .env stores the PEM on one line


def check(role: str) -> tuple[list[str], list[str]]:
    """(errors, warnings) for a role: "web" (also checks the worker when RUN_WORKER=1) or "worker"."""
    names = list(ROLES[role])
    if role == "web" and os.environ.get("RUN_WORKER") == "1":
        names += [n for n in ROLES["worker"] if n not in names]
    if role == "web" and os.environ.get("DASHBOARD_TOKEN", "").strip():
        # The live page fetches diffs from GitHub as the App.
        names += [n for n in ("GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY") if n not in names]
    get = lambda n: os.environ.get(n, "").strip()  # noqa: E731
    errors = [f"{n} is not set" for n in names if not get(n)]
    warnings = []

    url = get("DATABASE_URL")
    if url and not re.match(r"postgres(ql)?://", url):
        errors.append("DATABASE_URL is not a postgresql:// URL")
    if url.split("/", 3)[2:3] and url.split("/", 3)[2].count("@") > 1:
        # The driver splits at the first "@" and resolves the rest of the password as a host.
        errors.append("DATABASE_URL password contains '@' or another reserved character: percent-encode it (@ -> %40)")
    if re.search(r"@db\.[a-z0-9]+\.supabase\.co\b", url):
        warnings.append("DATABASE_URL uses Supabase's direct host (IPv6 only); use the Session pooler string")
    if "GITHUB_APP_ID" in names and get("GITHUB_APP_ID") and not get("GITHUB_APP_ID").isdigit():
        errors.append("GITHUB_APP_ID must be the numeric App ID")
    if "GITHUB_APP_PRIVATE_KEY" in names and get("GITHUB_APP_PRIVATE_KEY") and not re.search(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----\n.+\n-----END [A-Z ]*PRIVATE KEY-----", private_key(), re.S):
        errors.append("GITHUB_APP_PRIVATE_KEY is not a PEM private key (newlines may be written as \\n)")
    if "GITHUB_WEBHOOK_SECRET" in names and 0 < len(get("GITHUB_WEBHOOK_SECRET")) < 16:
        warnings.append("GITHUB_WEBHOOK_SECRET is short; use at least 32 random characters")
    if 0 < len(get("DASHBOARD_TOKEN")) < 32:
        warnings.append("DASHBOARD_TOKEN is short; use at least 32 random characters")
    allowed = get("ALLOWED_INSTALLATIONS")
    if allowed and not all(a.strip().isdigit() for a in allowed.split(",")):
        errors.append("ALLOWED_INSTALLATIONS must be comma-separated numeric installation ids")
    for n in POSITIVE_INTS:
        if get(n) and not (get(n).isdigit() and int(get(n)) > 0):
            errors.append(f"{n} must be a positive integer")
    return errors, warnings


def require(role: str) -> list[str]:
    """Raise on errors; return warnings for the caller to log."""
    errors, warnings = check(role)
    if errors:
        raise RuntimeError(f"invalid {role} configuration: " + "; ".join(errors))
    return warnings
