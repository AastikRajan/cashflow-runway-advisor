"""Grade saved runs against the computed truth. No model is called.

  python -m evaluation.grade before after [--show]

An answer is right if its outcome is right (answered, asked back or declined),
every required figure is in it within 0.5% or as rounded in the text, a required
name is in it, a yes or no at its start is the right one, and it has the
direction of the cash right. This does not notice
a right figure that is used for the wrong thing; the judge is there for that.
Writes evaluation/results/<name>.json.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from agent.data import generate
from agent.orchestrator import answer_part
from agent.tools import calculate_runway
from agent.verify import _cash_conflicts, _parts, check_answer, find_numbers

from .truth import ANSWER, CLARIFY, OUT, Fact, Question, build

RESULTS = Path(__file__).resolve().parent / "results"
CURRENT = calculate_runway(generate().to_sqlite())
WINDOW = ("2024-11-01", "2026-04-30")
# Field names of the first version, so that its tool results can be checked too.
OLD_NAMES = {"monthly_net_burn": "monthly_cash_loss", "monthly_burn": "monthly_spending"}
LOSING = re.compile(r"\blos(?:e|es|ing|s)\b|\bburn|cash[- ]flow[- ]negative|negative cash|will run out|\bshortfall|\bdeficit", re.I)
GAINING = re.compile(r"\bgain|cash[- ](?:flow[- ])?positive|(?:not|n't|never) run out|\bsurplus|\bprofitable", re.I)
NO_DATA = re.compile(r"(?:no|not|n't|outside|only|before|predates?)\b[^.]{0,80}\b(?:data|records?|cover\w*|period|available|range|begins?|starts?)", re.I)
WORDS = {"one": 1, "two": 2, "ten": 10, "single": 1}


def rename(obj):
    if isinstance(obj, dict):
        new = {OLD_NAMES.get(k, k): rename(v) for k, v in obj.items()}
        if new.get("monthly_cash_loss") is not None and "cash_direction" not in new and "cash_balance" in new:
            new["cash_direction"] = "losing cash" if new["monthly_cash_loss"] > 0 else "gaining cash"
        return new
    return [rename(x) for x in obj] if isinstance(obj, list) else obj


def outcome(text: str) -> str:
    if "<clarify>" in text:
        return CLARIFY
    return OUT if "<out_of_scope>" in text else ANSWER


def has_fact(fact: Fact, text: str) -> bool:
    if fact.unit == "count":
        found = {c.value for c in find_numbers(text)} | {
            n for w, n in WORDS.items() if re.search(rf"\b{w}\b", text, re.I)}
        return any(v in found for v in fact.accept)
    for c in find_numbers(text):
        if c.kind in (fact.unit, "any"):
            for v in map(abs, fact.accept):
                off = abs(c.value - v)
                if off <= 0.005 * v or (off <= c.step / 2 and off <= 0.02 * v):
                    return True
    return False


def grade(q: Question, run: dict) -> tuple[bool, str]:
    """(right, why not)"""
    text = answer_part(run["final_text"])
    if not text:
        return False, "empty answer"
    got = outcome(run["final_text"])
    if got == ANSWER and OUT in q.outcome and NO_DATA.search(text):
        return True, ""                      # declined in the words of a normal answer
    if got not in q.outcome:
        return False, f"outcome {got}, expected {' or '.join(q.outcome)}"
    if got != ANSWER:
        return True, ""
    missing = [f"{f.name} ({' or '.join(f'{v:,.2f}' for v in dict.fromkeys(f.accept))})"
               for f in q.facts if not has_fact(f, text)]
    if missing and not (q.any_fact and len(missing) < len(q.facts)):
        return False, "missing " + ", ".join(missing)
    if absent := [w for w in q.words if not re.search(w, text, re.I)]:
        return False, f"missing {absent}"
    opening = re.match(r"\W*(yes|no)\b", text, re.I)
    if q.yes_no and opening and opening[1].lower() != q.yes_no:
        return False, f"opens with {opening[1]}, right is {q.yes_no}"
    if q.direction == "losing" and (not LOSING.search(text) or _cash_conflicts(text, _parts(rename(run["tool_log"])) + [CURRENT])):
        return False, "does not say that cash is being lost, or says the opposite"
    if q.direction == "gaining" and not GAINING.search(text):
        return False, "does not say that cash is gained"
    return True, ""


def grade_run(name: str, show: bool) -> dict:
    questions = {q.id: q for q in build(generate().to_sqlite())}
    rows = []
    for path in sorted((RESULTS / name).glob("*.json")):
        run, q = json.loads(path.read_text(encoding="utf-8")), questions[path.stem]
        right, why = grade(q, run)
        check = check_answer(q.text, answer_part(run["final_text"]), rename(run["tool_log"]), WINDOW, CURRENT)
        first = (run.get("check") or {}).get("first_draft") or {}
        rows.append({
            "id": q.id, "split": q.split, "group": q.group, "question": q.text, "right": right, "why_not": why,
            "unmatched": [u["text"] for u in check["unmatched"] if u["kind"] != "date"],
            "unmatched_dates": [u["text"] for u in check["unmatched"] if u["kind"] == "date"],
            "direction_conflicts": check["direction_conflicts"],
            "assumptions": [u["text"] for u in check["assumptions"]],
            "draft_sent_back": first.get("ok") is False,
            "judge": (run.get("verdict") or {}).get("verdict"),
            "judge_note": (run.get("verdict") or {}).get("note"),
            "stopped": run["stopped_reason"], "seconds": round(run["trace"]["wall_seconds"], 1),
            "list_price_usd": run["cost"]["total_cost_usd"],
        })
        if show and (not right or check["unmatched"] or check["direction_conflicts"]
                     or rows[-1]["judge"] not in (None, "PASS")):
            print(q.id, "right" if right else "WRONG: " + why, "| unmatched", rows[-1]["unmatched"],
                  check["direction_conflicts"] or "", "| judge", rows[-1]["judge"], rows[-1]["judge_note"] or "")

    def summary(part: list[dict]) -> dict:
        judged = [r for r in part if r["judge"] in ("PASS", "PARTIAL", "FAIL")]
        return {
            "questions": len(part), "right": sum(r["right"] for r in part),
            "with_unmatched_number": sum(bool(r["unmatched"]) for r in part),
            "with_unmatched_date": sum(bool(r["unmatched_dates"]) for r in part),
            "with_wrong_direction": sum(bool(r["direction_conflicts"]) for r in part),
            "first_draft_sent_back": sum(r["draft_sent_back"] for r in part),
            "judge": {v: sum(r["judge"] == v for r in judged) for v in ("PASS", "PARTIAL", "FAIL")},
            "judge_pass_but_wrong": [r["id"] for r in judged if r["judge"] == "PASS" and not r["right"]],
            "judge_not_pass_but_right": [r["id"] for r in judged if r["judge"] != "PASS" and r["right"]],
            "median_seconds": sorted(r["seconds"] for r in part)[len(part) // 2] if part else None,
            "list_price_usd": round(sum(r["list_price_usd"] for r in part), 2),
        }
    result = {"name": name, "summary": {s: summary([r for r in rows if r["split"] == s])
                                        for s in ("dev", "heldout")}, "rows": rows}
    (RESULTS / f"{name}.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("names", nargs="+")
    ap.add_argument("--show", action="store_true")
    a = ap.parse_args()
    for n in a.names:
        print("==", n)
        print(json.dumps(grade_run(n, a.show)["summary"], indent=1))
