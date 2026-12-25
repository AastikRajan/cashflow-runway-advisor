"""Multi-agent orchestrator:
Planner (Sonnet) -> Executor (Haiku) -> number check (code) -> Judge (Sonnet).

run_task() is the whole run. The web app and the evaluation both call it, so
what is measured is what the user gets.

Track B / Claude Agent SDK style: we manually drive the tool_use loop instead
of using a framework. The loop is deterministic and bounded.

Guardrails (hard kill switches):
  - max_iterations: caps the executor's tool_use cycles.
  - max_total_tokens: caps cumulative input+output tokens per task.
  - tool_timeout_s: per-tool wall clock cap.

Telemetry:
  - Every step (planner thought, tool call, tool result, model message, error)
    is appended to a Trace with monotonic timestamps. The app
    streams them; the evaluation saves them.

FinOps:
  - CostTracker estimates $ from input/output token counts using a per-model
    pricing table. Numbers are estimates; the user can swap in real list
    prices in PRICES.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from anthropic import Anthropic

from .tools import TOOL_SCHEMAS, biggest_customer, calculate_runway, dispatch
from .verify import check_answer, repair_request

# ----------------------------------------------------------------------------
# Pricing (USD per 1M tokens) -- swap with current list prices as needed.
# ----------------------------------------------------------------------------
PRICES = {
    "claude-opus-4-7":            {"input": 15.0, "output": 75.0},
    "claude-sonnet-4-6":          {"input": 3.0,  "output": 15.0},
    "claude-haiku-4-5-20251001":  {"input": 1.0,  "output": 5.0},
    # Fallback for anything else:
    "_default":                   {"input": 3.0,  "output": 15.0},
}

PLANNER_MODEL  = "claude-sonnet-4-6"
EXECUTOR_MODEL = "claude-haiku-4-5-20251001"
JUDGE_MODEL    = "claude-sonnet-4-6"

# ----------------------------------------------------------------------------
# Telemetry
# ----------------------------------------------------------------------------

@dataclass
class TraceStep:
    ts: float
    kind: str          # "planner" | "executor_msg" | "tool_call" | "tool_result" | "answer" | "error" | "guardrail"
    payload: dict

@dataclass
class Trace:
    task_id: str
    user_question: str
    steps: list[TraceStep] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    on_event: "Any | None" = field(default=None, repr=False)

    def add(self, kind: str, **payload):
        self.steps.append(TraceStep(ts=time.time() - self.started_at, kind=kind, payload=payload))
        if self.on_event:
            try:
                self.on_event({"type": kind, **payload})
            except Exception:
                pass

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "user_question": self.user_question,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "wall_seconds": (self.finished_at or time.time()) - self.started_at,
            "steps": [s.__dict__ for s in self.steps],
        }

# ----------------------------------------------------------------------------
# Cost tracking
# ----------------------------------------------------------------------------

@dataclass
class CostTracker:
    by_model: dict[str, dict[str, int]] = field(default_factory=dict)
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cost_usd: float = 0.0
    inference_seconds: float = 0.0
    tool_seconds: float = 0.0

    def record_call(self, model: str, input_tokens: int, output_tokens: int, latency_s: float):
        bucket = self.by_model.setdefault(model, {"input": 0, "output": 0, "calls": 0, "seconds": 0.0})
        bucket["input"] += input_tokens
        bucket["output"] += output_tokens
        bucket["calls"] += 1
        bucket["seconds"] += latency_s
        self.total_input_tokens += input_tokens
        self.total_output_tokens += output_tokens
        self.inference_seconds += latency_s
        price = PRICES.get(model, PRICES["_default"])
        self.total_cost_usd += (input_tokens / 1e6) * price["input"]
        self.total_cost_usd += (output_tokens / 1e6) * price["output"]

    def record_tool(self, seconds: float):
        self.tool_seconds += seconds

    def snapshot(self) -> dict:
        return {
            "total_input_tokens": self.total_input_tokens,
            "total_output_tokens": self.total_output_tokens,
            "total_cost_usd": round(self.total_cost_usd, 6),
            "inference_seconds": round(self.inference_seconds, 3),
            "tool_seconds": round(self.tool_seconds, 3),
            "by_model": self.by_model,
        }

# ----------------------------------------------------------------------------
# Guardrails
# ----------------------------------------------------------------------------

@dataclass
class Guardrails:
    max_iterations: int = 7
    max_total_tokens: int = 60_000
    tool_timeout_s: float = 10.0
    max_wall_seconds: float = 60.0

# What the web app and the evaluation use. The defaults above are the notebook's.
APP_GUARDRAILS = Guardrails(max_iterations=14, max_total_tokens=180_000,
                            max_wall_seconds=180.0, tool_timeout_s=15.0)

class GuardrailBreach(Exception):
    pass

def make_client():
    """The Anthropic API client, or `claude -p` when CASHFLOW_BACKEND=cli."""
    if os.environ.get("CASHFLOW_BACKEND", "api").lower() == "cli":
        from .cli_client import ClaudeCLIClient
        return ClaudeCLIClient()
    return Anthropic()

def _run_with_timeout(fn: Callable, timeout: float):
    """Run fn() with a wall-clock timeout. Returns (result, error)."""
    box: dict[str, Any] = {}
    def runner():
        try:
            box["result"] = fn()
        except Exception as e:
            box["error"] = e
    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return None, TimeoutError(f"tool exceeded {timeout}s")
    if "error" in box:
        return None, box["error"]
    return box.get("result"), None

# ----------------------------------------------------------------------------
# Prompt registry (Prompt Version Control)
# ----------------------------------------------------------------------------

# v4 = current. v1 to v3 are documented in the notebook.
PLANNER_SYSTEM_V4 = """You are the PLANNER agent of a Cash Flow Runway Advisor.

Your job is NOT to answer the user. Your job is to produce a short, structured
plan that the EXECUTOR agent will follow.

The database already holds the company's invoices, expenses, month-end cash and
customers (see DATA below). Never ask the user for something that is in it, such
as the cash balance, spending, collections or who the biggest customer is.

The EXECUTOR has these tools (you do NOT call them):
  - query_financials(sql): read-only SQL on invoices, expenses, cash_snapshots, customers
  - calculate_runway(...): current runway, monthly cash loss or gain, low/high bounds
  - simulate_scenario(action, params): one what-if against the baseline.
    actions: hire (salary_annual, count, start_month_offset), delay_hire,
    cut_spend (category, pct), ar_delay (days), price_increase (pct),
    raise_capital (amount), combined (several of these at once)

DECISION RULES (apply in order):
  1. action="out_of_scope" if the question is about a period outside the data,
     or is not about this company's finances. Say in out_of_scope_reason what
     the data does cover and offer the nearest question you can answer. Give no
     other figures.
  2. action="clarify", with 1-3 concrete questions, ONLY if the question asks for
     the effect of a change whose size is missing and cannot be looked up: a hire
     without a salary, a cut or a price rise without a percentage, a raise without
     an amount, a late payment without days. Do NOT invent the size, and give no
     example figures. Questions
     about the present or the past are never "clarify": "will we run out of
     money?", however short or pressing, is answered from the data.
  3. Otherwise action="execute" with an ordered list of steps, as few as needed.
     If the user states a figure that the database can check, plan to check it.
  4. For a what-if, compare the scenario with the baseline (simulate_scenario
     returns both). If several changes happen together, use ONE "combined" step.
     If the user compares alternatives, use one step for each alternative.
  5. End with a synthesis step.

OUTPUT FORMAT (valid JSON, no prose outside the JSON):
{
  "action": "execute" | "clarify" | "out_of_scope",
  "rationale": "<1-2 sentences on why this plan>",
  "clarifying_questions": ["..."],   // only if action=clarify
  "out_of_scope_reason": "...",      // only if action=out_of_scope
  "steps": [                         // only if action=execute
    {"tool": "simulate_scenario", "intent": "...", "action_hint": "hire"},
    {"tool": "synthesize", "intent": "compare results, flag risks, recommend"}
  ],
  "scenarios_to_compare": ["baseline", "hire"]   // optional
}
""".strip()

EXECUTOR_SYSTEM_V4 = """You are the EXECUTOR agent of a Cash Flow Runway Advisor.

You will receive:
  (1) the user's original question
  (2) a JSON plan from the PLANNER

You execute the plan by calling the provided tools. Follow these rules:

NUMBERS
  - A program compares every number and date in your answer with the tool results
    and sends the answer back if one has no source there. So take each figure from
    a tool result. Do not estimate, and do not do arithmetic in your head: let the
    SQL or a tool do it.
  - All currency is USD. Round money to whole dollars; give runway to two decimals.
  - Do not add outside benchmarks, targets, deadlines or cash-out dates of your own.
  - The planner's text is not a source.

DIRECTION OF CASH
  - The tools return cash_direction: "losing cash" or "gaining cash". Say it in
    these words. A monthly_cash_loss is money going out. runway_months = null
    means that cash does not run out at this rate.
  - The summary in each result says whether that runway is ABOVE or BELOW the
    safety threshold. Repeat it for the same scenario only: a baseline above the
    threshold stays above it when a scenario falls below.
  - "Will we run out of money?" is Yes when cash is being lost, and the runway
    says when; it is No only when cash does not run out.

TOOL USE
  - calculate_runway without any input for the company as it is today. Never pass
    it a balance or spending that you looked up or worked out: it reads them itself.
  - simulate_scenario for what-ifs. Changes that happen together go into ONE call
    with action="combined"; alternatives get one call each.
  - query_financials for raw facts (customers, invoices, categories, past months).
  - If a tool returns status="error", fix the input and retry, or report the gap.
  - If the user states a figure that the tools contradict, say so and use the
    figure from the tools.
  - Keep any text before a tool call to one short sentence.

FINAL ANSWER FORMAT
  - Wrap the final answer in <answer>...</answer> tags. Inside:
      * One or two sentences that answer the question directly, with the key
        figure. Keep this even if the user demands only yes or no.
      * A "Numbers" block, one "Label: value" per line, naming what each figure
        belongs to (baseline or which scenario).
      * A "Trade-offs" block, only if scenarios are compared.
      * A "Risks" block with one or two risks that the tool results support.
      * A "Recommendation" block: 1-3 sentences. If a runway you report is below
        the 6-month safety threshold, say so explicitly.
  - For a plain lookup, the direct sentence and "Numbers" are enough.
""".strip()

JUDGE_SYSTEM_V4 = """You review the answer of a cash-flow advisor before the user relies on it.

You receive the DATA description, the company's CURRENT POSITION, the user's
question, the plan, every tool call with its result, and the final answer.
CURRENT POSITION is computed by the program and is right. The tools calculate
correctly, but the agent chooses their inputs, and a wrong input gives a wrong
result. A program has already checked that each number in the answer occurs in
the tool results, so do not check arithmetic. Judge what it cannot see:

  1. answers_question: does it answer what was asked? If the outcome is a
     clarifying question, was it needed, i.e. is the size of a change missing that
     the data cannot supply? If it is "out of scope", is it really?
  2. right_figures: is each key figure used for the thing it belongs to (baseline
     or scenario, the right customer, category, month, loss or gain)? Did the tool
     calls model what the user described, or did the agent put in a value that
     nobody gave? An answer about today that contradicts CURRENT POSITION fails.
     A company that is losing cash WILL run out of money at this rate: "No" to
     that question is wrong, however long the runway.
  3. sound_advice: does the conclusion follow from the figures, with a warning
     where runway is under the safety threshold, and without invented facts?

Verdict:
  PASS     all three hold. Missing polish or detail is no reason to withhold it.
  PARTIAL  the main figure and direction are right, but something the user would
           want corrected is wrong or missing.
  FAIL     the main figure, the direction of cash or the conclusion is wrong, or the
           question is not answered.

Return VALID JSON ONLY:
{
  "answers_question": {"ok": true | false, "why": "..."},
  "right_figures":    {"ok": true | false, "why": "..."},
  "sound_advice":     {"ok": true | false, "why": "..."},
  "verdict": "PASS" | "PARTIAL" | "FAIL",
  "note": "one plain sentence for the user"
}
""".strip()

@dataclass(frozen=True)
class DataContext:
    """What the agents are told about the database, read from the database."""
    first_day: str
    last_day: str
    text: str
    current: dict       # calculate_runway(): today's position, for the checks

    @classmethod
    def from_db(cls, conn: sqlite3.Connection) -> "DataContext":
        first = conn.execute("SELECT MIN(issue_date) FROM invoices").fetchone()[0]
        last = conn.execute("SELECT MAX(snapshot_date) FROM cash_snapshots").fetchone()[0]
        cats = [r[0] for r in conn.execute("SELECT DISTINCT category FROM expenses ORDER BY 1")]
        return cls(first, last, (
            f"DATA\n  Period covered: {first} to {last}. Today is {last}: \"now\" and "
            f"\"current\" mean this date, and nothing later has happened yet.\n"
            f"  Biggest customer: {biggest_customer(conn)[0]}.\n"
            f"  Expense categories: {', '.join(cats)}."),
            calculate_runway(conn))

# ----------------------------------------------------------------------------
# Planner
# ----------------------------------------------------------------------------

def run_planner(
    client: Anthropic,
    user_question: str,
    trace: Trace,
    cost: CostTracker,
    model: str = PLANNER_MODEL,
    max_tokens: int = 1024,
    data: DataContext | None = None,
) -> dict:
    t0 = time.time()
    resp = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=[{"type": "text", "text": PLANNER_SYSTEM_V4 + (f"\n\n{data.text}" if data else ""),
                 "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": user_question}],
    )
    dt = time.time() - t0
    cost.record_call(model, resp.usage.input_tokens, resp.usage.output_tokens, dt)

    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    plan = _parse_plan_json(text)

    trace.add("planner",
              model=model,
              raw_text=text,
              parsed_plan=plan,
              input_tokens=resp.usage.input_tokens,
              output_tokens=resp.usage.output_tokens,
              latency_s=round(dt, 3))
    return plan

def _parse_plan_json(text: str) -> dict:
    plan = _parse_json(text)
    if plan is None or plan.get("action") not in ("execute", "clarify", "out_of_scope"):
        return {"action": "execute", "rationale": "fallback (planner JSON unparseable)",
                "steps": [{"tool": "synthesize", "intent": "answer best-effort"}],
                "_unparseable": text[:1000]}
    return plan

def _parse_json(text: str) -> dict | None:
    """The JSON object in a model reply, also when fenced or wrapped in prose."""
    i, j = text.find("{"), text.rfind("}")
    try:
        obj = json.loads(text[i:j + 1])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None

# ----------------------------------------------------------------------------
# Executor (drives the tool_use loop)
# ----------------------------------------------------------------------------

def run_executor(
    client: Anthropic,
    conn: sqlite3.Connection,
    user_question: str,
    plan: dict,
    trace: Trace,
    cost: CostTracker,
    guardrails: Guardrails,
    model: str = EXECUTOR_MODEL,
    max_tokens: int = 2000,
    data: DataContext | None = None,
    messages: list[dict] | None = None,
    tool_log: list[dict] | None = None,
) -> dict:
    """Run the tool_use loop until the executor produces a final answer or
    a guardrail trips. Returns final_text, stopped_reason, iterations, and the
    messages and tool_log, which can be passed in again to continue the run."""

    system = EXECUTOR_SYSTEM_V4 + (f"\n\n{data.text}" if data else "")
    tool_log = [] if tool_log is None else tool_log
    if messages is None:
        messages = [{"role": "user", "content": (
            f"USER QUESTION:\n{user_question}\n\n"
            f"PLANNER OUTPUT (JSON):\n{json.dumps(plan, indent=2)}")}]
    iterations = 0
    stop_reason = None
    final_text = ""
    started = time.time()

    def _force_final_synthesis() -> str:
        """When a guardrail trips, do ONE last call asking the executor to write
        an <answer> block from whatever data it already gathered. Tools disabled.
        This rescues the run from showing nothing to the user."""
        synth_msgs = messages + [{
            "role": "user",
            "content": (
                "GUARDRAIL: you have used up your tool-call budget. STOP calling "
                "tools. Using ONLY the tool results already in this conversation, "
                "produce the final <answer>...</answer> block now with Numbers / "
                "Trade-offs / Risks / Recommendation. If a number isn't available, "
                "say so explicitly — do not invent values."
            ),
        }]
        try:
            t0 = time.time()
            r = client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=[{"type": "text", "text": system,
                         "cache_control": {"type": "ephemeral"}}],
                messages=synth_msgs,
            )
            dt = time.time() - t0
            cost.record_call(model, r.usage.input_tokens, r.usage.output_tokens, dt)
            return _extract_text(r.content)
        except Exception as e:
            trace.add("error", stage="forced_synthesis", message=str(e))
            return ""

    while True:
        iterations += 1

        # ---- guardrail: max iterations
        if iterations > guardrails.max_iterations:
            stop_reason = "max_iterations"
            trace.add("guardrail", reason=stop_reason, iterations=iterations)
            final_text = _force_final_synthesis()
            break

        # ---- guardrail: token budget
        if cost.total_input_tokens + cost.total_output_tokens > guardrails.max_total_tokens:
            stop_reason = "token_budget"
            trace.add("guardrail", reason=stop_reason,
                      tokens_so_far=cost.total_input_tokens + cost.total_output_tokens)
            final_text = _force_final_synthesis()
            break

        # ---- guardrail: wall clock
        if time.time() - started > guardrails.max_wall_seconds:
            stop_reason = "wall_clock"
            trace.add("guardrail", reason=stop_reason,
                      seconds=round(time.time() - started, 2))
            final_text = _force_final_synthesis()
            break

        t0 = time.time()
        resp = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=[{"type": "text", "text": system,
                     "cache_control": {"type": "ephemeral"}}],
            tools=TOOL_SCHEMAS,
            messages=messages,
        )
        dt = time.time() - t0
        cost.record_call(model, resp.usage.input_tokens, resp.usage.output_tokens, dt)
        trace.add("executor_msg",
                  iteration=iterations,
                  stop_reason=resp.stop_reason,
                  input_tokens=resp.usage.input_tokens,
                  output_tokens=resp.usage.output_tokens,
                  latency_s=round(dt, 3),
                  content_summary=_summarize_blocks(resp.content))

        if resp.stop_reason == "end_turn":
            final_text = _extract_text(resp.content)
            messages.append({"role": "assistant", "content": final_text or "(empty)"})
            stop_reason = "end_turn"
            break

        if resp.stop_reason == "tool_use":
            messages.append({"role": "assistant", "content": [b.model_dump() for b in resp.content]})

            tool_results = []
            for block in resp.content:
                if getattr(block, "type", "") != "tool_use":
                    continue
                name = block.name
                tool_input = block.input or {}
                trace.add("tool_call", tool=name, input=tool_input, tool_use_id=block.id)

                t_tool = time.time()
                result, err = _run_with_timeout(
                    lambda n=name, ti=tool_input: dispatch(conn, n, ti),
                    guardrails.tool_timeout_s,
                )
                tool_dt = time.time() - t_tool
                cost.record_tool(tool_dt)

                if err is not None:
                    payload = {"status": "error", "error": str(err), "exception_type": type(err).__name__}
                else:
                    payload = result

                tool_log.append({"tool": name, "input": tool_input, "result": payload})
                trace.add("tool_result",
                          tool=name,
                          is_error=payload.get("status") == "error",
                          tool_use_id=block.id,
                          latency_s=round(tool_dt, 3),
                          result_preview=_preview(payload))

                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": json.dumps(payload, default=str),
                    "is_error": payload.get("status") == "error",
                })

            messages.append({"role": "user", "content": tool_results})
            continue

        # other stop reasons (max_tokens, etc) - bail
        stop_reason = resp.stop_reason or "unknown"
        final_text = _extract_text(resp.content)
        trace.add("error", stop_reason=stop_reason, partial=final_text[:200])
        break

    trace.add("answer", stopped_reason=stop_reason, iterations=iterations,
              final_text=final_text)
    return {"final_text": final_text, "stopped_reason": stop_reason, "iterations": iterations,
            "messages": messages, "tool_log": tool_log}

def _extract_text(blocks) -> str:
    parts = []
    for b in blocks:
        if getattr(b, "type", "") == "text":
            parts.append(b.text)
    return "\n".join(parts).strip()

def _summarize_blocks(blocks) -> list[dict]:
    out = []
    for b in blocks:
        t = getattr(b, "type", "")
        if t == "text":
            out.append({"type": "text", "chars": len(b.text)})
        elif t == "tool_use":
            out.append({"type": "tool_use", "name": b.name, "input_keys": list((b.input or {}).keys())})
        else:
            out.append({"type": t})
    return out

def _preview(payload: dict, max_chars: int = 600) -> str:
    s = json.dumps(payload, default=str)
    return s if len(s) <= max_chars else s[:max_chars] + "...<truncated>"

# ----------------------------------------------------------------------------
# Number check with one repair, and the judge
# ----------------------------------------------------------------------------

def answer_part(final_text: str) -> str:
    """What the user sees: the inside of <answer>, or everything without one."""
    m = re.search(r"<answer>(.*?)(?:</answer>|$)", final_text, re.S)
    return (m.group(1) if m else final_text).strip()

def check_and_repair(client, conn, user_question: str, plan: dict, ex: dict, trace: Trace,
                     cost: CostTracker, guardrails: Guardrails, data: DataContext) -> tuple[dict, dict]:
    """Check the answer in code; if it fails, send it back once. Returns the
    executor result to use and its check, with what the first draft failed on."""
    window = (data.first_day, data.last_day)
    check = check_answer(user_question, answer_part(ex["final_text"]), ex["tool_log"], window, data.current)
    trace.add("check", stage="draft", ok=check["ok"], unmatched=check["unmatched"],
              direction_conflicts=check["direction_conflicts"])
    first_draft = {"ok": check["ok"], "text": ex["final_text"], "unmatched": check["unmatched"],
                   "direction_conflicts": check["direction_conflicts"]}
    has_block = _classify_success(ex["final_text"], ex["stopped_reason"])[0]
    if ex["stopped_reason"] == "end_turn" and not (check["ok"] and has_block):
        messages = ex["messages"] + [{"role": "user", "content": repair_request(check, has_block)}]
        try:
            again = run_executor(client, conn, user_question, plan, trace, cost, guardrails,
                                 data=data, messages=messages, tool_log=ex["tool_log"])
        except Exception as e:
            trace.add("error", stage="repair", message=str(e))
        else:
            recheck = check_answer(user_question, answer_part(again["final_text"]),
                                   again["tool_log"], window, data.current)
            # Keep the draft if the second try is not a complete answer.
            if _classify_success(again["final_text"], again["stopped_reason"])[0]:
                ex, check = again, recheck
            trace.add("check", stage="repair", ok=check["ok"], unmatched=check["unmatched"],
                      direction_conflicts=check["direction_conflicts"])
    check["first_draft"] = first_draft
    return ex, check

def run_judge(client, user_question: str, plan: dict, tool_log: list[dict], final_text: str,
              trace: Trace, cost: CostTracker, data: DataContext,
              model: str = JUDGE_MODEL, max_tokens: int = 700) -> dict:
    """Grade the finished answer. Never raises: a missing verdict is a verdict."""
    calls = "\n\n".join(
        f"#{i} {c['tool']}({json.dumps(c['input'])})\n{json.dumps(c['result'], default=str)}"
        for i, c in enumerate(tool_log, 1)) or "(none)"
    t0 = time.time()
    try:
        resp = client.messages.create(
            model=model, max_tokens=max_tokens,
            system=[{"type": "text", "text": JUDGE_SYSTEM_V4,
                     "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": (
                f"{data.text}\n\nCURRENT POSITION:\n{data.current.get('summary')}\n\nUSER QUESTION:\n{user_question}\n\nPLAN:\n{json.dumps(plan)}\n\n"
                f"TOOL CALLS AND RESULTS:\n{calls}\n\nFINAL ANSWER:\n{final_text}\n\n"
                "Return the JSON verdict only.")}],
        )
        cost.record_call(model, resp.usage.input_tokens, resp.usage.output_tokens, time.time() - t0)
        verdict = _parse_json(_extract_text(resp.content)) or {}
    except Exception as e:
        trace.add("error", stage="judge", message=str(e))
        verdict = {"error": str(e)}
    if verdict.get("verdict") not in ("PASS", "PARTIAL", "FAIL"):
        verdict = {"verdict": "UNAVAILABLE", "note": "The reviewer gave no usable verdict.", **{
            k: v for k, v in verdict.items() if k == "error"}}
    trace.add("judge", model=model, **verdict)
    return verdict

# ----------------------------------------------------------------------------
# Public entry point: run a single task end-to-end
# ----------------------------------------------------------------------------

@dataclass
class TaskResult:
    task_id: str
    user_question: str
    plan: dict
    final_text: str
    stopped_reason: str
    iterations: int
    trace: Trace
    cost: CostTracker
    success: bool
    success_reason: str
    tool_log: list[dict] = field(default_factory=list)
    check: dict = field(default_factory=dict)
    verdict: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "user_question": self.user_question,
            "plan": self.plan,
            "final_text": self.final_text,
            "stopped_reason": self.stopped_reason,
            "iterations": self.iterations,
            "success": self.success,
            "success_reason": self.success_reason,
            "tool_log": self.tool_log,
            "check": self.check,
            "verdict": self.verdict,
            "trace": self.trace.to_dict(),
            "cost": self.cost.snapshot(),
        }

def run_task(
    client: Anthropic,
    conn: sqlite3.Connection,
    user_question: str,
    guardrails: Guardrails | None = None,
    task_id: str | None = None,
    on_event: Callable[[dict], None] | None = None,
) -> TaskResult:
    """End-to-end: planner -> executor -> check and repair -> judge.

    on_event receives every trace step as it happens; "final" carries the answer
    for the user, and "judge" follows it."""
    guardrails = guardrails or Guardrails()
    task_id = task_id or uuid.uuid4().hex[:8]
    trace = Trace(task_id=task_id, user_question=user_question, on_event=on_event)
    cost = CostTracker()
    data = DataContext.from_db(conn)

    def result(plan, text, stopped, iterations=0, success=False, reason="", **extra) -> TaskResult:
        trace.finished_at = time.time()
        return TaskResult(task_id, user_question, plan, text, stopped, iterations,
                          trace, cost, success, reason, **extra)

    try:
        plan = run_planner(client, user_question, trace, cost, data=data)
    except Exception as e:
        trace.add("error", stage="planner", message=str(e))
        return result({"action": "error"}, f"Planner failed: {e}", "planner_error",
                      reason="planner_exception")

    action = plan["action"]
    if action in ("clarify", "out_of_scope"):
        body = ("\n".join(f"- {q}" for q in plan.get("clarifying_questions") or [])
                if action == "clarify" else plan.get("out_of_scope_reason") or "")
        text = f"<{action}>\n{body}\n</{action}>"
        tool_log, iterations = [], 0
        success, reason = bool(body), f"{action}_by_planner"
        stopped = action
        check = check_answer(user_question, body, [], (data.first_day, data.last_day), data.current)
    else:
        try:
            ex = run_executor(client, conn, user_question, plan, trace, cost, guardrails, data=data)
        except Exception as e:
            trace.add("error", stage="executor", message=str(e))
            return result(plan, f"Executor failed: {e}", "executor_error", reason="executor_exception")
        ex, check = check_and_repair(client, conn, user_question, plan, ex, trace, cost, guardrails, data)
        text, stopped = ex["final_text"], ex["stopped_reason"]
        tool_log, iterations = ex["tool_log"], ex["iterations"]
        success, reason = _classify_success(text, stopped)

    trace.add("final", action=action, text=text, stopped_reason=stopped, success=success,
              check={k: check[k] for k in ("ok", "checked", "matched", "unmatched",
                                           "assumptions", "direction_conflicts")},
              questions=plan.get("clarifying_questions") or [],
              reason=plan.get("out_of_scope_reason") or "")
    verdict = run_judge(client, user_question, plan, tool_log, text, trace, cost, data)
    return result(plan, text, stopped, iterations, success, reason,
                  tool_log=tool_log, check=check, verdict=verdict)

def _classify_success(final_text: str, stopped_reason: str) -> tuple[bool, str]:
    if stopped_reason == "end_turn" and "<answer>" in final_text and "</answer>" in final_text:
        return True, "answer_block_present"
    if stopped_reason in {"max_iterations", "token_budget", "wall_clock"}:
        return False, f"guardrail_{stopped_reason}"
    if stopped_reason == "end_turn":
        return False, "no_answer_block"
    return False, f"stopped_{stopped_reason}"
