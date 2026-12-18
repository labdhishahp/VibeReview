"""CLI: python -m vibereview review <file.diff>"""

from __future__ import annotations

import sys

from dotenv import load_dotenv

from . import llm as llm_mod
from .review import review_diff


def main(argv: list[str]) -> int:
    load_dotenv()
    if len(argv) == 2 and argv[0] == "review":
        with open(argv[1], encoding="utf-8") as fh:
            result = review_diff(fh.read(), llm_mod.from_env())
        print(result.model_dump_json(indent=2))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
