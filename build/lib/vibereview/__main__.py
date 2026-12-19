"""Usage:
  python -m vibereview review <file.diff>   review a local diff, print JSON
  python -m vibereview action               review the PR of the current GitHub Actions run
  python -m vibereview worker [--mock]      process queued reviews (GitHub App mode)
"""

from __future__ import annotations

import json
import logging
import os
import sys

from dotenv import load_dotenv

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
    if argv and argv[0] == "worker":
        if isinstance(llm, llm_mod.MockLLM) and "--mock" not in argv:
            print("OPENROUTER_API_KEY not set; pass --mock to post mock reviews.")
            return 2
        from .worker import run_forever  # imported here: the CLI and Action never need psycopg

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        try:
            run_forever(llm)
        except llm_mod.LLMAuthError as e:
            print(f"Stopping: {e}. Fix OPENROUTER_API_KEY, then restart the worker.")
            return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
