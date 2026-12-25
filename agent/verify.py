"""Check in code that every number in an answer comes from this run's tools.

check_answer() finds the numbers in the text and looks for each one in the
question, in the tool results, or in a short list of calculations on them that
it does again itself (difference, percent change, share of a total, yearly or
monthly amount, cash left after n months, and so on). Each number ends up as

  matched     found, with the source or the calculation named
  assumption  a value the model chose as tool input; nobody gave it
  unmatched   no source: possibly invented

It also flags an answer that calls the company cash-flow positive, says that
cash never runs out, or puts a runway below the safety threshold, when no tool
result of the run says so.

What it cannot see: a real number used for the wrong thing. "Runway is 4.83
months" passes if 4.83 months came from a scenario and not from the baseline.
Counts up to 10 written without a unit ("two options", "3 steps") are skipped.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass
from datetime import date
from itertools import combinations
from typing import Any, Iterable

MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august",
          "september", "october", "november", "december"]
_MON = "(?:" + "|".join(MONTHS + [m[:3] + r"\b\.?" for m in MONTHS] + [r"sept\b\.?"]) + ")"

# ---------------------------------------------------------------------------
# Numbers in text
# ---------------------------------------------------------------------------

@dataclass
class Claim:
    text: str          # as written
    value: float
    kind: str          # money | percent | months | days | years | any
    step: float        # size of the last digit written, e.g. 0.1 for "6.5"
    context: str
    status: str = "unmatched"
    source: str = ""

_NUMBER = re.compile(
    r"(?<![\w.,])(?P<usd>\$\s?)?(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?P<scale>\s?(?:million|thousand)\b|[kKmM]\b)?"
    r"\+?(?P<unit>\s?%|[\s-]*(?:percent|pct|pp|percentage[\s-]points?|points?)\b"
    r"|[\s-]*(?:months?|mos?)\b|[\s-]*(?:days?|d)\b|[\s-]*(?:years?|yrs?)\b|\s(?:dollars|USD)\b)?"
    r"(?!\d|[A-Za-z])")
_WORDS = {w: i for i, w in enumerate(
    "one two three four five six seven eight nine ten eleven twelve".split(), 1)}
_WORD_NUMBER = re.compile(r"\b(" + "|".join(_WORDS) + r")[\s-]+(months?|percent|days?|years?)\b", re.I)

def _unit_kind(usd: str | None, unit: str | None) -> str:
    u = (unit or "").strip(" -").lower()
    if usd or u in ("dollars", "usd"):
        return "money"
    if u in ("%", "pct", "pp") or u.startswith("per") or u.startswith("point"):
        return "percent"
    for kind, first in (("months", "mo"), ("days", "d"), ("years", "y")):
        if u.startswith(first):
            return kind
    return "any"

def find_numbers(text: str) -> list[Claim]:
    """All numbers in a text, without dates, list numbering and labels like Q3."""
    clean, _ = _cut_dates(text)
    clean = re.sub(r"(?m)^(\s*(?:[#*>-]+\s*)*)\d{1,2}[.)]\s", lambda m: " " * len(m.group()), clean)
    out = []
    for m in _NUMBER.finditer(clean):
        num = m["num"].replace(",", "")
        scale = {"k": 1e3, "t": 1e3, "m": 1e6}.get((m["scale"] or " ").strip().lower()[:1], 1)
        step = 10.0 ** -len(num.partition(".")[2]) * scale
        kind = _unit_kind(m["usd"], m["unit"])
        if kind == "any" and scale > 1:
            kind = "money"
        out.append(Claim(m.group().strip(), float(num) * scale, kind, step,
                         " ".join(text[max(0, m.start() - 45):m.end() + 35].split())))
    for m in _WORD_NUMBER.finditer(clean):
        out.append(Claim(m.group(), _WORDS[m[1].lower()], _unit_kind(None, m[2]), 1,
                         " ".join(text[max(0, m.start() - 45):m.end() + 35].split())))
    return out

# ---------------------------------------------------------------------------
# Dates in text: compared by month
# ---------------------------------------------------------------------------

def _index(year: int, month: int) -> int:
    return year * 12 + month - 1

def _mon(name: str) -> int:
    return next(i for i, m in enumerate(MONTHS, 1) if m.startswith(name.lower()[:3]))

_DATES: list[tuple[re.Pattern, Any]] = [
    (re.compile(r"\b(20\d\d|19\d\d)-(\d\d)(?:-\d\d)?\b"),
     lambda m: (_index(int(m[1]), int(m[2])),) * 2),
    (re.compile(rf"\b({_MON})\s+(?:\d{{1,2}}(?:st|nd|rd|th)?,?\s+)?((?:20|19)\d\d)\b", re.I),
     lambda m: (_index(int(m[2]), _mon(m[1])),) * 2),
    (re.compile(rf"\b\d{{1,2}}\s+({_MON})\s+((?:20|19)\d\d)\b", re.I),
     lambda m: (_index(int(m[2]), _mon(m[1])),) * 2),
    (re.compile(r"\bQ([1-4])[\s-]+((?:20|19)\d\d)\b", re.I),
     lambda m: (_index(int(m[2]), 3 * int(m[1]) - 2), _index(int(m[2]), 3 * int(m[1])))),
    (re.compile(rf"\b({_MON})\s+\d{{1,2}}(?:st|nd|rd|th)?\b(?![,.]?\d)", re.I), None),
    (re.compile(r"(?<![\w$.,])(20\d\d|19\d\d)\b(?![,.]\d|\s?%)"),
     lambda m: (_index(int(m[1]), 1), _index(int(m[1]), 12))),
]

def _cut_dates(text: str) -> tuple[str, list[tuple[str, int, int]]]:
    """Blank the dates out; return them as (text, first month, last month)."""
    found = []
    for pattern, months in _DATES:
        def blank(m):
            if months:
                try:
                    found.append((m.group(), *months(m)))
                except StopIteration:
                    return m.group()
            return " " * len(m.group())
        text = pattern.sub(blank, text)
    return text, found

# ---------------------------------------------------------------------------
# Evidence: what the run can vouch for
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Fact:
    value: float
    kind: str
    source: str
    group: str = ""     # facts are combined only when they belong together
    derived: bool = False

def _key_kind(key: str) -> str:
    k = key.lower()
    if "runway" in k or "months" in k or "month_offset" in k:
        return "months"
    if "days" in k:
        return "days"
    if any(w in k for w in ("pct", "percent", "share", "ratio")):
        return "percent"
    if any(w in k for w in ("cash", "amount", "balance", "collect", "expens", "spend", "loss",
                            "gain", "burn", "stdev", "salary", "revenue", "_arr", "monthly")):
        return "money"
    return "any"

def _numbers_in(obj: Any, key: str = "") -> Iterable[tuple[str, float]]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _numbers_in(v, k)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _numbers_in(v, key)
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        yield key, float(obj)

def _as_facts(key: str, value: float, source: str, group: str) -> list[Fact]:
    kind = _key_kind(key)
    facts = [Fact(abs(value), kind, source, group)]
    if kind in ("percent", "any") and 0 < abs(value) <= 1:      # 0.479 is 47.9%
        facts.append(Fact(abs(value) * 100, "percent", source, group))
    return facts

def collect_facts(question: str, tool_log: list[dict]) -> tuple[list[Fact], list[Fact]]:
    """(facts, values the model chose itself), from the question and tool results."""
    facts = [Fact(c.value, c.kind, "question", "question") for c in find_numbers(question)]
    facts += [Fact(_WORDS[w], "any", "question") for w in re.findall(r"[a-z]+", question.lower())
              if w in _WORDS]                                   # "two engineers"
    chosen: list[Fact] = []

    def known(value: float) -> bool:
        return any(f.value and (_close(f.value, value, 0.005) or
                                f.kind == "percent" and _close(f.value / 100, value, 0.00005))
                   for f in facts)

    for n, call in enumerate(tool_log):
        tool, result = call["tool"], call["result"]
        args = {k: v for k, v in (call.get("input") or {}).items() if k != "sql"}
        for key, value in _numbers_in(args):
            if value and not known(value):
                chosen.append(Fact(abs(value), _key_kind(key), f"chosen by the model ({key})"))
        if result.get("status") != "ok":
            continue
        if tool == "query_financials":
            sql = (call.get("input") or {}).get("sql", "")
            # SELECT 123 AS x would let the model vouch for its own number. Without
            # a table, a query counts only if it calculates with known numbers.
            if not re.search(r"\b(invoices|expenses|cash_snapshots|customers)\b", sql, re.I):
                literals = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", sql)]
                if not all(x in (1, 2, 12, 100) or known(x) for x in literals):
                    continue
            facts += _table_facts(result.get("rows", []), f"query #{n + 1}")
            facts.append(Fact(result.get("row_count", 0), "any", f"rows of query #{n + 1}"))
            continue
        own = {round(abs(f.value), 2) for f in chosen}
        for part, group in ((result, "run"), (result.get("baseline"), "baseline"),
                            (result.get("scenario"), f"scenario{n}")):
            if not part:
                continue
            flat = {k: v for k, v in part.items() if k not in ("params", "baseline", "scenario")}
            for key, value in _numbers_in(flat):
                if round(abs(value), 2) not in own:
                    facts += _as_facts(key, value, f"{tool}.{key}", f"{group}:{key}")
        for text in (result.get("description", ""), result.get("change_in_words", ""),
                     (result.get("growth_risk") or {}).get("note", ""),
                     (result.get("scenario") or {}).get("summary", "")):
            for c in find_numbers(text):
                if round(c.value, 2) not in own:
                    facts.append(Fact(c.value, c.kind, f"{tool} text", "text"))
    return facts, chosen

def _table_facts(rows: list[dict], source: str) -> list[Fact]:
    facts: list[Fact] = []
    for col in (rows[0] if rows else {}):
        cells = [float(r[col]) for r in rows
                 if isinstance(r.get(col), (int, float)) and not isinstance(r.get(col), bool)]
        for v in cells:
            facts += _as_facts(col, v, f"{source}.{col}", f"{source}:{col}")
        if len(cells) < 2 or col.lower().endswith("id"):
            continue
        kind, total = _key_kind(col), sum(cells)
        facts.append(Fact(abs(total), kind, f"sum of {source}.{col}", derived=True))
        facts.append(Fact(abs(total) / len(cells), kind, f"mean of {source}.{col}", derived=True))
        if total and kind in ("money", "any"):
            facts += [Fact(abs(v / total) * 100, "percent", f"share of {source}.{col}", derived=True)
                      for v in cells]
    return facts

def _derived(facts: list[Fact]) -> Iterable[Fact]:
    """Calculations a careful analyst may do on the facts, done again in code."""
    def D(value, kind, how):
        return Fact(abs(value), kind, how, derived=True)

    given = [f for f in facts if f.group == "question"]
    for f in given:
        if f.kind in ("money", "any") and f.value >= 1000:
            yield D(f.value / 12, "money", f"{f.value:,.0f} / 12")
            for k in range(2, 6):
                yield D(f.value * k, "money", f"{f.value:,.0f} x {k}")
                yield D(f.value * k / 12, "money", f"{f.value:,.0f} x {k} / 12")

    # Same quantity in two results: difference and percent change.
    by_key: dict[str, dict[float, Fact]] = {}
    for f in facts:
        if f.group and not f.derived and f.source != "question":
            by_key.setdefault(f.group.split(":")[-1], {})[f.value] = f
    for key, values in by_key.items():
        if len(values) > 25 or key.lower().endswith("id"):
            continue
        for a, b in combinations(values, 2):
            kind = values[a].kind
            yield D(a - b, kind, f"difference in {key}")
            for x, y in ((a, b), (b, a)):
                if y and kind != "percent":
                    yield D((x - y) / y * 100, "percent", f"percent change in {key}")

    def named(*keys):
        return {f.value for f in facts if f.group.split(":")[-1] in keys and f.value}

    cash, loss, spend, collect = (named("cash_balance"), named("monthly_cash_loss"),
                                  named("monthly_spending"), named("monthly_collections"))
    months = {f.value for f in facts if f.kind == "months" and ".runway" in f.source}
    limit = named("safety_threshold_months")
    for m in months:
        yield D(m / 12, "years", f"{m} months / 12")
        yield D(m * 30.4, "days", f"{m} months in days")
        for t in limit:
            yield D(m - t, "months", f"{m} months against the {t:g}-month threshold")
    for v in loss | spend | collect:
        yield D(v * 12, "money", f"{v:,.0f} x 12")
    for c in cash:
        for v in loss:
            yield D(c / v, "months", "cash / monthly loss")
            for n in range(1, 13):
                yield D(c - n * v, "money", f"cash after {n} months")
    for s in spend:
        for c in collect:
            yield D(c / s * 100, "percent", "collections / spending")
            yield D(s - c, "money", "spending - collections")

# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def _close(a: float, b: float, tolerance: float) -> bool:
    return abs(a - b) <= tolerance + 1e-9 * max(abs(a), abs(b), 1)

def _matches(claim: Claim, fact: Fact) -> bool:
    if claim.kind != fact.kind and "any" not in (claim.kind, fact.kind):
        return False
    if _close(claim.value, fact.value, claim.step / 2):         # rounded as written
        return True
    # "$34,000" for 34,073: round thousands and hundreds count as rounded there.
    if fact.value and claim.value >= 1000 and claim.step == 1 and claim.value % 100 == 0:
        return abs(claim.value - fact.value) / fact.value <= 0.005
    return False

_POSITIVE = re.compile(
    r"cash[\s-]flow[\s-]positive|cash[\s-]positive|\bprofitable\b|(?:infinite|indefinite|unlimited) runway"
    r"|(?:gaining|generating|earning|accumulating) \$?[\d,.]+k? (?:of |in )?(?:net )?(?:cash )?(?:per|a|each|every) month"
    r"|(?:never|not) run(?:ning)? out of (?:cash|money)(?!\s*(?:immediately|yet|now|today|soon|tomorrow|this|right|in the next))", re.I)
_NEGATED = re.compile(r"\b(?:not|n't|never|no|isn't|aren't|than|until|become|becoming|reach|reaching|"
                      r"to be|get to|far from|if|would|wrong|incorrect|false|claim|before|toward|towards|"
                      r"achieve|path to|whether)\b", re.I)

_HYPOTHETICAL = re.compile(r"\b(?:not|n't|no|never|if|would|could|can|may|might|before|risk|risks|risking|"
                           r"push|pushes|drop|drops|fall|falls|avoid|until|near|close|toward|towards|"
                           r"dips?|slips?|any)\b", re.I)
_BELOW = re.compile(r"(?:below|under|breach\w*)\W+(?:\w+\W+){0,3}?(?:safety )?threshold", re.I)

def _parts(tool_log: list[dict]) -> list[dict]:
    """Every runway result of the run: plain, baseline and scenario."""
    return [part for call in tool_log if isinstance(call.get("result"), dict)
            for part in (call["result"], call["result"].get("baseline"), call["result"].get("scenario"))
            if part and "cash_direction" in part]

def direction_conflicts(text: str, tool_log: list[dict], current: dict | None = None) -> list[str]:
    """Phrases that say the opposite of every runway result: cash-positive, or
    below the safety threshold. `current` is the company's position today."""
    parts = _parts(tool_log) + ([current] if current else [])
    return _threshold_conflicts(text, parts) + _cash_conflicts(text, parts)

def _threshold_conflicts(text: str, parts: list[dict]) -> list[str]:
    out = []
    if parts and not any(p.get("below_safety_threshold") for p in parts):
        for m in _BELOW.finditer(text):
            before = re.split(r"[.!?\n]\s", text[:m.start()])[-1]
            if not _HYPOTHETICAL.search(before):
                out.append(" ".join(text[max(0, m.start() - 40):m.end() + 40].split()))
    return out

def _cash_conflicts(text: str, parts: list[dict]) -> list[str]:
    seen, out = {p["cash_direction"] for p in parts}, []
    if "losing cash" not in seen or "gaining cash" in seen:
        return out
    for m in _POSITIVE.finditer(text):
        before = re.split(r"[.!?\n]", text[:m.start()])[-1][-70:]
        if not _NEGATED.search(before) and not text[m.end():m.end() + 1] == "?":
            out.append(" ".join(text[max(0, m.start() - 40):m.end() + 40].split()))
    return out

def _allowed_months(question: str, tool_log: list[dict], facts: list[Fact],
                    data_window: tuple[str, str] | None) -> set[int]:
    """Months the run can vouch for: the data, the question, and cash-out dates."""
    ok: set[int] = set()
    for _, first, last in _cut_dates(question)[1] + _cut_dates(json.dumps(tool_log, default=str))[1]:
        ok |= set(range(first, last + 1))
    if data_window:
        first, last = (date.fromisoformat(d) for d in data_window)
        ok |= set(range(_index(first.year, first.month), _index(last.year, last.month) + 1))
        for f in facts:
            if f.kind == "months" and ".runway" in f.source and f.value < 240:
                end = _index(last.year, last.month) + f.value       # month-end + runway
                ok.add(math.ceil(end))
    return ok

def check_answer(question: str, answer: str, tool_log: list[dict],
                 data_window: tuple[str, str] | None = None, current: dict | None = None) -> dict:
    """current: calculate_runway() without arguments, to check the direction.
    tool_log: [{"tool", "input", "result"}, ...] of this run, in order."""
    facts, chosen = collect_facts(question, tool_log)
    if data_window:
        first, last = (date.fromisoformat(d) for d in data_window)
        facts.append(Fact(_index(last.year, last.month) - _index(first.year, first.month) + 1,
                          "months", "length of the data"))
    derived = list(_derived(facts))
    claims = find_numbers(answer)
    for c in claims:
        hit = next((f for f in facts if _matches(c, f)), None)
        if hit is None:
            hit = next((f for f in chosen if _matches(c, f)), None)
            if hit:
                c.status, c.source = "assumption", hit.source
                continue
            hit = next((f for f in derived if _matches(c, f)), None)
        if hit:
            c.status, c.source = "matched", hit.source
        elif c.kind == "any" and c.value <= 10 and c.step == 1:
            c.status, c.source = "skipped", "small count without a unit"
    allowed = _allowed_months(question, tool_log, facts, data_window)
    for text, first, last in _cut_dates(answer)[1]:
        ok = bool(allowed & set(range(first, last + 1)))
        claims.append(Claim(text, 0, "date", 0, text, "matched" if ok else "unmatched",
                            "data, question or runway" if ok else ""))
    conflicts = direction_conflicts(answer, tool_log, current)
    by = lambda s: [asdict(c) for c in claims if c.status == s]
    unmatched = by("unmatched")
    return {
        "ok": not unmatched and not conflicts,
        "checked": sum(c.status != "skipped" for c in claims),
        "matched": len(by("matched")),
        "unmatched": unmatched,
        "assumptions": by("assumption"),
        "direction_conflicts": conflicts,
        "claims": [asdict(c) for c in claims],
    }

def repair_request(check: dict, has_answer_block: bool = True) -> str:
    """The message that sends a failed answer back to the executor."""
    lines = ["CHECK FAILED. A program compared your answer with the tool results."]
    if not has_answer_block:
        lines.append("There is no <answer>...</answer> block. Answer now, as far as the data goes, "
                     "and say in it what else you would need to know.")
    if check["unmatched"]:
        lines.append("These numbers or dates have no source in them:")
        lines += [f'  - {c["text"]}   in "...{c["context"]}..."' for c in check["unmatched"]]
    if check["direction_conflicts"]:
        lines.append("These statements contradict cash_direction or below_safety_threshold in the tool results:")
        lines += [f'  - "...{c}..."' for c in check["direction_conflicts"]]
    lines.append("For each one: call a tool that returns it, or correct it, or leave it out. "
                 "Then write the whole <answer>...</answer> again. Do not mention this check.")
    return "\n".join(lines)
