"""Usage:
  python -m vibereview review <file.diff>   review a local diff, print JSON
  python -m vibereview action               review the PR of the current GitHub Actions run
  python -m vibereview worker               process queued reviews (GitHub App mode)
  python -m vibereview check web|worker     validate configuration (prints names, never values)
  python -m vibereview start                web or worker, chosen by VIBEREVIEW_ROLE or the Railway service name
"""

from __future__ import annotations

import json
import logging
import os
import sys

from dotenv import load_dotenv

from . import env
from . import llm as llm_mod
from .context import caller_context
from .github import GitHub, render_summary
from .review import review_diff


def run_action(env, llm, gh: GitHub) -> str:
    with open(env["GITHUB_EVENT_PATH"], encoding="utf-8") as fh:
        pr = json.load(fh)["pull_request"]
    repo, number = env["GITHUB_REPOSITORY"], pr["number"]
    # The Action already checked the repo out: grep the workspace for usages.
    workspace = env.get("GITHUB_WORKSPACE")
    context_for = (lambda files: caller_context(workspace, files)) if workspace else None
    result = review_diff(gh.pr_diff(repo, number), llm, context_for=context_for)
    gh.post_review(repo, number, pr["head"]["sha"], result)
    return render_summary(result)


def role() -> str:
    """VIBEREVIEW_ROLE wins; otherwise a Railway service named like "worker" is the worker.
    One start command for both services, so the host needs no per-service command."""
    explicit = os.environ.get("VIBEREVIEW_ROLE", "").strip().lower()
    if explicit:
        return explicit
    return "worker" if "worker" in os.environ.get("RAILWAY_SERVICE_NAME", "").lower() else "web"


def main(argv: list[str]) -> int:
    load_dotenv()
    llm = llm_mod.from_env()
    if len(argv) == 2 and argv[0] == "review":
        with open(argv[1], encoding="utf-8") as fh:
            print(review_diff(fh.read(), llm).model_dump_json(indent=2))
        return 0
    if argv == ["action"]:
        if isinstance(llm, llm_mod.MockLLM):
            # Fork PRs get no secrets; posting mock comments on a real PR would be noise.
            print("OPENROUTER_API_KEY not set; skipping review.")
            return 0
        print(run_action(os.environ, llm, GitHub(os.environ["GITHUB_TOKEN"])))
        return 0
    if len(argv) == 2 and argv[0] == "check" and argv[1] in env.ROLES:
        errors, warnings = env.check(argv[1])
        for line in [*(f"error: {e}" for e in errors), *(f"warning: {w}" for w in warnings)]:
            print(line)
        print(f"{argv[1]} configuration {'INVALID' if errors else 'OK'}")
        return 1 if errors else 0
    if argv == ["start"]:
        if role() == "worker":
            return main(["worker"])
        if role() != "web":
            print(f"VIBEREVIEW_ROLE must be web or worker, not {role()!r}")
            return 2
        errors, _ = env.check("web")
        if errors:
            print("invalid web configuration: " + "; ".join(errors))
            return 2
        # exec, not a child process: uvicorn becomes PID 1 and receives the host's SIGTERM directly.
        os.execvp("uvicorn", ["uvicorn", "vibereview.app:app", "--host", "0.0.0.0",
                              "--port", os.environ.get("PORT", "8000")])
    if argv == ["worker"]:
        import threading

        from .worker import run_forever, stop_on_signals  # imported here: the CLI and Action never need psycopg

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        try:
            for warning in env.require("worker"):  # no key means mock reviews: refuse to start
                logging.warning(warning)
        except RuntimeError as e:
            print(e)
            return 2
        stop = threading.Event()
        stop_on_signals(stop)
        try:
            run_forever(llm, stop=stop)
        except llm_mod.LLMAuthError as e:
            print(f"Stopping: {e}. Fix OPENROUTER_API_KEY, then restart the worker.")
            return 1
        return 0  # clean shutdown after SIGTERM
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
