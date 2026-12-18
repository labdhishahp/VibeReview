"""Usage:
  python -m vibereview review <file.diff>   review a local diff, print JSON
  python -m vibereview action               review the PR of the current GitHub Actions run
"""

from __future__ import annotations

import json
import os
import sys

from dotenv import load_dotenv

from . import llm as llm_mod
from .github import GitHub, render_summary
from .review import review_diff


def run_action(env, llm, gh: GitHub) -> str:
    with open(env["GITHUB_EVENT_PATH"], encoding="utf-8") as fh:
        pr = json.load(fh)["pull_request"]
    repo, number = env["GITHUB_REPOSITORY"], pr["number"]
    result = review_diff(gh.pr_diff(repo, number), llm)
    body = render_summary(result)
    gh.post_review(repo, number, pr["head"]["sha"], body)
    return body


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
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
