"""How often does the number check notice a wrong number?

  python -m evaluation.catch_rate after

Takes the saved answers, changes one correct figure at a time by 5% to 100%, in
the same format, and counts how often check_answer() reports it. A miss means
that the changed figure happens to equal another figure, or a calculation, that
the check accepts. No model is called.
"""
from __future__ import annotations

import json
import random
import re
import sys
from collections import Counter

from agent.orchestrator import answer_part
from agent.verify import check_answer

from .grade import RESULTS, WINDOW, rename


def rewrite(written: str, value: float) -> str | None:
    """`written` with its number replaced, same decimals and separators."""
    m = re.search(r"\d[\d,]*(?:\.\d+)?", written)
    if not m:
        return None
    decimals = len(m.group().partition(".")[2])
    new = f"{value:{',' if ',' in m.group() else ''}.{decimals}f}"
    return None if new == m.group() else written[:m.start()] + new + written[m.end():]


def main(name: str, tries: int = 5) -> None:
    rng, seen, caught = random.Random(1), Counter(), Counter()
    for path in sorted((RESULTS / name).glob("*.json")):
        run = json.loads(path.read_text(encoding="utf-8"))
        question, text, log = run["user_question"], answer_part(run["final_text"]), rename(run["tool_log"])
        for claim in check_answer(question, text, log, WINDOW)["claims"]:
            if claim["status"] != "matched" or claim["kind"] == "date":
                continue
            shown = re.search(r"\d[\d,]*(?:\.\d+)?", claim["text"])
            for _ in range(tries if shown else 0):
                factor = rng.uniform(1.05, 2.0) if rng.random() < .5 else rng.uniform(.5, .95)
                wrong = rewrite(claim["text"], float(shown.group().replace(",", "")) * factor)
                if wrong is None:
                    continue
                kind = claim["kind"]
                seen[kind] += 1
                caught[kind] += bool(check_answer(question, f"The figure is {wrong}.", log, WINDOW)["unmatched"])
    total = {k: {"changed": seen[k], "caught": caught[k], "rate": round(caught[k] / seen[k], 3)} for k in seen}
    total["all"] = {"changed": sum(seen.values()), "caught": sum(caught.values()),
                    "rate": round(sum(caught.values()) / max(1, sum(seen.values())), 3)}
    (RESULTS / f"{name}_catch_rate.json").write_text(json.dumps(total, indent=1), encoding="utf-8")
    print(json.dumps(total, indent=1))


if __name__ == "__main__":
    main(sys.argv[1])
