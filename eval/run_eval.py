"""Score the reviewer on planted bugs.  python eval/run_eval.py [--mock]

One model request per case (8 in total), well inside the free tier's 50/day.
A planted bug counts as caught when a comment lands on its file within one line.
Results go to eval/results/<model>__<prompt version>.json so prompt or model
changes are compared on the same cases, never by feel.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from dotenv import load_dotenv

from vibereview import llm as llm_mod
from vibereview.context import caller_context
from vibereview.review import PROMPT_VERSION, review_diff

HERE = Path(__file__).parent
REPO = str(HERE / "repo")


def hit(comment, expected) -> bool:
    return comment.path == expected["path"] and abs(comment.line - expected["line"]) <= 1


def main(argv: list[str]) -> int:
    load_dotenv()
    llm = llm_mod.MockLLM() if "--mock" in argv else llm_mod.from_env()
    llm.retries = 0  # an eval needs every case answered; on the first refusal, stop instead of burning quota
    cases = json.loads((HERE / "cases.json").read_text())
    rows, caught, planted, matched, total, tokens = [], 0, 0, 0, 0, 0
    for name, expected in cases.items():
        diff = (HERE / "cases" / f"{name}.diff").read_text()
        # LLMAuthError propagates: a rejected key ends the run after one request.
        result = review_diff(diff, llm, context_for=lambda files: caller_context(REPO, files))
        unavailable = [s for s in result.skipped if s.transient]
        if unavailable:
            print(f"Stopped at {name}: {unavailable[0].path}: {unavailable[0].detail or unavailable[0].reason}\n"
                  "No results written; scores from a partial run would mislead.")
            return 1
        found = [e for e in expected if any(hit(c, e) for c in result.comments)]
        useful = [c for c in result.comments if any(hit(c, e) for e in expected)]
        caught, planted = caught + len(found), planted + len(expected)
        matched, total = matched + len(useful), total + len(result.comments)
        tokens += result.prompt_tokens + result.completion_tokens
        rows.append({"case": name, "caught": len(found), "planted": len(expected),
                     "false_alarms": len(result.comments) - len(useful), "skipped": [s.model_dump() for s in result.skipped],
                     "comments": [c.model_dump() for c in result.comments]})
        print(f"{name:<22} caught {len(found)}/{len(expected)}  false alarms {len(result.comments) - len(useful)}")
    summary = {"model": llm.model, "prompt_version": PROMPT_VERSION,
               "recall": round(caught / planted, 3), "precision": round(matched / total, 3) if total else None,
               "requests": len(cases), "tokens": tokens}
    print(json.dumps(summary))
    out = HERE / "results" / f"{llm.model.replace('/', '_')}__{PROMPT_VERSION}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "cases": rows}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
