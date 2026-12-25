"""Three deterministic tools the agent will call.

Design rules:
  1. Every tool returns structured JSON-serializable output (never just a string).
  2. Every tool validates inputs and returns an explicit error envelope on bad input
     so the agent can recover instead of crashing the loop.
  3. Numeric calculations live HERE, not in the LLM (per ADR: AI vs Rule-Based).
"""

from __future__ import annotations

import sqlite3
from typing import Any

import pandas as pd

# ----------- shared helpers --------------------------------------------------

def _ok(**payload) -> dict:
    return {"status": "ok", **payload}

def _err(message: str, **extra) -> dict:
    return {"status": "error", "error": message, **extra}

def _safe_select(sql: str) -> bool:
    """Reject anything that isn't a single SELECT statement.

    Defense-in-depth: even though the agent is supposed to behave, we don't want
    a hallucinated DROP/UPDATE to corrupt the in-memory database.
    """
    s = sql.strip().rstrip(";").lower()
    if ";" in s:
        return False
    if not s.startswith(("select", "with ")):
        return False
    forbidden = ("insert", "update", "delete", "drop", "alter", "create",
                 "attach", "pragma", "replace ", "vacuum")
    return not any(tok in s for tok in forbidden)

# ----------- Tool 1: query_financials ---------------------------------------

def query_financials(conn: sqlite3.Connection, sql: str, max_rows: int = 50) -> dict:
    """Run a read-only SQL query against the in-memory accounting DB.

    Tables available:
      invoices(invoice_id, customer_id, customer_name, amount,
               issue_date, due_date, paid_date, status)
      expenses(expense_id, date, category, amount, description, is_recurring)
      cash_snapshots(snapshot_date, cash_balance,
                     collections_in_month, expenses_in_month)
      customers(customer_id, name, tier, monthly_arr,
                avg_payment_days_late, lateness_jitter)
    """
    if not isinstance(sql, str) or not sql.strip():
        return _err("empty SQL")
    if not _safe_select(sql):
        return _err("only single SELECT statements are permitted")
    try:
        df = pd.read_sql_query(sql, conn)
    except Exception as e:
        return _err(f"SQL execution failed: {e}", sql=sql)

    truncated = len(df) > max_rows
    if truncated:
        df = df.head(max_rows)
    rows = df.to_dict(orient="records")
    # Round floats so the LLM doesn't choke on noisy decimals
    for r in rows:
        for k, v in list(r.items()):
            if isinstance(v, float):
                r[k] = round(v, 2)
    return _ok(rows=rows, row_count=len(rows), truncated=truncated, columns=list(df.columns))

# ----------- Tool 2: calculate_runway ---------------------------------------
#
# No field here is called "burn", and none carries its meaning in a plus or
# minus sign. The first version had an input `monthly_burn` that meant gross
# spending. The model filled in the net burn it had worked out itself (34,073),
# the tool took collections off a second time, and the company looked as if it
# gained 59,371 a month.

LOSING, GAINING, EVEN = "losing cash", "gaining cash", "break-even"

def _direction(net_loss: float) -> str:
    if net_loss > 0.005:
        return LOSING
    if net_loss < -0.005:
        return GAINING
    return EVEN

def _months_until_empty(cash: float, net_loss: float,
                        later_costs: list[tuple[float, float]] = ()) -> float | None:
    """Months until cash reaches zero, or None if it never does.

    later_costs: (start_month, extra monthly cost) pairs, e.g. a hire that
    starts in three months. Costs are applied from the month they start.
    """
    if cash <= 0:
        return 0.0
    now = 0.0
    for start, extra in sorted(later_costs):
        span = max(0.0, start - now)
        if net_loss > 0 and cash <= net_loss * span:
            return now + cash / net_loss
        cash -= net_loss * span
        now += span
        net_loss += extra
    if _direction(net_loss) != LOSING:
        return None
    return now + cash / net_loss

def _describe(cash: float, spending: float, collections: float,
              net_loss: float, runway: float | None, threshold: float) -> str:
    flow = f"spends ${spending:,.0f} and collects ${collections:,.0f} per month"
    direction = _direction(net_loss)
    if direction == LOSING:
        tail = ("Cash is already used up." if runway == 0 else
                f"At this rate cash of ${cash:,.0f} RUNS OUT after {runway:.2f} months, "
                f"{'BELOW' if runway < threshold else 'ABOVE'} the {threshold:g}-month safety threshold.")
        return f"The company is LOSING ${net_loss:,.0f} of cash per month ({flow}). {tail}"
    if direction == GAINING:
        return (f"The company is GAINING ${-net_loss:,.0f} of cash per month ({flow}). "
                "Cash does not run out at this rate, so there is no runway figure.")
    return f"The company breaks even ({flow}). Cash does not run out at this rate."

def calculate_runway(
    conn: sqlite3.Connection,
    cash_balance: float | None = None,
    monthly_spending: float | None = None,
    scenario_deltas: dict | None = None,
    burn_window_months: int = 3,
    safety_threshold_months: float = 6.0,
) -> dict:
    """Compute runway off a rolling window, with sensitivity bounds.

    Conventions:
      monthly_spending    = average gross expenses over the trailing window
      monthly_collections = average collections over the same window
      cash_direction      = "losing cash" | "gaining cash" | "break-even"
      monthly_cash_loss   = spending - collections if losing, else 0
      monthly_cash_gain   = collections - spending if gaining, else 0
      runway_months       = cash / monthly_cash_loss; null when not losing cash

    scenario_deltas may include any of:
      cash_delta              -> add to cash_balance
      monthly_expense_delta   -> add to spending (e.g. +11_667 for $140k hire)
      monthly_collection_delta-> add to monthly_collections
      ar_delay_days           -> defer N days of all collections (one-time cash hit)
      later_expenses          -> [{"start_month": 3, "monthly": 11667}, ...]
    """
    try:
        snap = pd.read_sql_query(
            "SELECT * FROM cash_snapshots ORDER BY snapshot_date DESC", conn
        )
    except Exception as e:
        return _err(f"could not read cash_snapshots: {e}")

    if snap.empty:
        return _err("no cash snapshots available")

    real_cash = float(snap.iloc[0]["cash_balance"])
    instead = []        # what the caller put in place of the company's own figures
    if cash_balance is None:
        cash_balance = real_cash
    elif abs(cash_balance - real_cash) > 1:
        instead.append(f"cash of ${cash_balance:,.0f} instead of the real ${real_cash:,.0f}")

    window = snap.head(max(1, burn_window_months))
    window_expenses = window["expenses_in_month"].astype(float)
    collections = float(window["collections_in_month"].astype(float).mean())
    spending = real_spending = float(window_expenses.mean())
    if monthly_spending is not None:
        spending = float(monthly_spending)
        if spending < 0.5 * real_spending:
            return _err(
                f"monthly_spending is ALL spending before customer payments; the real figure is "
                f"{real_spending:,.0f}. {spending:,.0f} looks like a net loss. Leave the field out "
                f"for the current runway; for a cut use simulate_scenario.")
        if abs(spending - real_spending) > 1:
            instead.append(f"spending of ${spending:,.0f} instead of the real ${real_spending:,.0f}")
    stdev = float(window_expenses.std(ddof=0)) if len(window_expenses) > 1 else 0.0

    deltas = scenario_deltas or {}
    if not isinstance(deltas, dict):
        return _err("scenario_deltas must be an object")

    cash_balance += float(deltas.get("cash_delta", 0) or 0)
    spending += float(deltas.get("monthly_expense_delta", 0) or 0)
    collections += float(deltas.get("monthly_collection_delta", 0) or 0)

    ar_delay = float(deltas.get("ar_delay_days", 0) or 0)
    if ar_delay > 0:
        # AR delay is a timing issue, not a revenue loss: customers eventually
        # pay, but the cash arrives ar_delay days later. Model as a one-time
        # hit to opening cash equal to ar_delay/30 months of collections.
        # Average go-forward collections are unchanged.
        cash_balance -= collections * (ar_delay / 30.0)

    later = [(float(x["start_month"]), float(x["monthly"]))
             for x in deltas.get("later_expenses") or []]
    net_now = spending - collections
    runway = _months_until_empty(cash_balance, net_now, later)
    low = _months_until_empty(cash_balance, net_now + stdev, later)
    high = _months_until_empty(cash_balance, net_now - stdev, later)

    # Figures below describe the steady state, once every later cost has begun.
    spending += sum(extra for _, extra in later)
    net_loss = spending - collections

    def _r(x):
        return None if x is None else round(x, 2)

    return _ok(
        as_of=str(snap.iloc[0]["snapshot_date"]),
        summary=(f"HYPOTHETICAL, with {' and '.join(instead)}: " if instead else "") + _describe(cash_balance, spending, collections, net_loss, runway,
                          safety_threshold_months),
        cash_direction=_direction(net_loss),
        cash_balance=_r(cash_balance),
        monthly_spending=_r(spending),
        monthly_collections=_r(collections),
        monthly_cash_loss=_r(max(0.0, net_loss)),
        monthly_cash_gain=_r(max(0.0, -net_loss)),
        runway_months=_r(runway),
        runway_low=_r(low),      # pessimistic: spending one std higher
        runway_high=_r(high),    # optimistic: spending one std lower
        spending_stdev=_r(stdev),
        hypothetical=bool(instead),
        burn_window_months=burn_window_months,
        safety_threshold_months=safety_threshold_months,
        below_safety_threshold=runway is not None and runway < safety_threshold_months,
    )

# ----------- Tool 3: simulate_scenario --------------------------------------

KNOWN_ACTIONS = {
    "hire":            "Add headcount; params: salary_annual, count (default 1), start_month_offset (default 0)",
    "delay_hire":      "Postpone a hire; params: salary_annual, delay_months, count (default 1)",
    "cut_spend":       "Cut a recurring category by %; params: category, pct",
    "ar_delay":        "A customer pays late; params: days, customer_share (0-1, default: the biggest customer's real share)",
    "price_increase":  "Raise prices; params: pct (applies to monthly collections)",
    "raise_capital":   "One-time injection; params: amount",
    "combined":        "Several of the above at once; params: actions = [{action, params}, ...]",
}

def biggest_customer(conn: sqlite3.Connection) -> tuple[str, float]:
    """Name of the biggest customer and its share of everything invoiced."""
    name, share = conn.execute(
        "SELECT customer_name, SUM(amount) / (SELECT SUM(amount) FROM invoices) "
        "FROM invoices GROUP BY customer_name ORDER BY 2 DESC LIMIT 1").fetchone()
    return name, float(share)

def _effects(conn: sqlite3.Connection, action: str, params: dict) -> dict:
    """Translate one named action into scenario_deltas, or an error envelope."""
    growth_risk: dict = {}

    if action in ("hire", "delay_hire"):
        salary = float(params.get("salary_annual") or 0)
        count = int(params.get("count") or 1)
        start = float(params.get("delay_months" if action == "delay_hire"
                                 else "start_month_offset") or 0)
        if salary <= 0 or count <= 0:
            return _err(f"{action} requires salary_annual > 0")
        if start < 0 or (action == "delay_hire" and start == 0):
            return _err("delay_hire requires delay_months > 0")
        monthly = salary * count / 12
        who = f"{count} hires at ${salary:,.0f}/yr each" if count > 1 else f"Hire at ${salary:,.0f}/yr"
        when = f", starting in {start:g} months" if start else ""
        description = f"{who} (+${monthly:,.0f}/month spending){when}"
        deltas = ({"later_expenses": [{"start_month": start, "monthly": monthly}]} if start
                  else {"monthly_expense_delta": monthly})

    elif action == "cut_spend":
        category = str(params.get("category") or "").lower()
        pct = float(params.get("pct") or 0)
        if not category or not 0 < pct <= 100:
            return _err("cut_spend requires category and 0 < pct <= 100")
        df = pd.read_sql_query(
            "SELECT category, AVG(amount) AS avg_amt "
            "FROM expenses WHERE is_recurring = 1 GROUP BY category", conn)
        match = df[df["category"].str.lower() == category]
        if match.empty:
            return _err(f"category '{category}' not found in recurring expenses",
                        available=df["category"].tolist())
        cur_monthly = float(match.iloc[0]["avg_amt"])
        savings = cur_monthly * (pct / 100.0)
        deltas = {"monthly_expense_delta": -savings}
        description = (f"Cut {category} by {pct:g}% (~${savings:,.0f}/month savings, "
                       f"baseline ${cur_monthly:,.0f}/month)")
        if category == "marketing":
            risk_pct = round((savings / 1_000) * 0.5, 1)
            growth_risk = {
                "growth_risk_pct_per_month": risk_pct,
                "pipeline_recovery_months": 3,
                "note": (
                    f"Cutting ${savings:,.0f}/mo from marketing is estimated to"
                    f" reduce MoM revenue growth by ~{risk_pct} pp for ~3 months."
                    " This is a rule of thumb built into the tool ($1k/mo cut = 0.5 pp"
                    " growth drag), not something measured in this company's data."
                ),
            }

    elif action == "ar_delay":
        days = float(params.get("days") or 0)
        name, real_share = biggest_customer(conn)
        given = params.get("customer_share")
        share = real_share if given is None else float(given)
        if days <= 0 or not (0 < share <= 1):
            return _err("ar_delay requires days > 0 and 0 < customer_share <= 1")
        deltas = {"ar_delay_days": days * share}
        whose = (f"{name}, " if given is None else "" if abs(share - real_share) < 0.01 else
                 f"HYPOTHETICAL share instead of the real {real_share*100:.1f}% of {name}: ")
        description = f"{whose}{share*100:.1f}% of revenue, pays {days:g} days later (one-time cash hit)"

    elif action == "price_increase":
        pct = float(params.get("pct") or 0)
        if pct <= 0:
            return _err("price_increase requires pct > 0")
        baseline = calculate_runway(conn)
        if baseline["status"] != "ok":
            return baseline
        uplift = baseline["monthly_collections"] * (pct / 100.0)
        deltas = {"monthly_collection_delta": uplift}
        description = f"Price increase {pct:g}% (+${uplift:,.0f}/month collections)"

    elif action == "raise_capital":
        amount = float(params.get("amount") or 0)
        if amount <= 0:
            return _err("raise_capital requires amount > 0")
        deltas = {"cash_delta": amount}
        description = f"Raise ${amount:,.0f} (one-time cash injection)"

    elif action == "combined":
        parts = params.get("actions")
        if not isinstance(parts, list) or len(parts) < 2:
            return _err("combined requires params.actions, a list of at least two {action, params}")
        deltas, descriptions = {}, []
        for part in parts:
            if not isinstance(part, dict) or part.get("action") in (None, "combined"):
                return _err("each item of actions must be {action, params}")
            one = _effects(conn, part["action"], part.get("params") or {})
            if one["status"] != "ok":
                return one
            for key, value in one["deltas"].items():     # numbers add up, lists join
                deltas[key] = deltas[key] + value if key in deltas else value
            descriptions.append(one["description"])
            growth_risk = one["growth_risk"] or growth_risk
        description = " AND ".join(descriptions)

    else:
        return _err(f"unknown action '{action}'", known_actions=KNOWN_ACTIONS)

    return _ok(deltas=deltas, description=description, growth_risk=growth_risk)

def simulate_scenario(
    conn: sqlite3.Connection,
    action: str,
    params: dict | None = None,
    timeframe_months: int = 12,
) -> dict:
    """Compare the baseline runway with the runway after one or more actions.

    Returns a structured comparison so the agent can interpret the trade-off
    instead of guessing at numbers itself. timeframe_months is accepted for
    older callers and no longer changes the result.
    """
    params = params or {}
    effect = _effects(conn, action, params)
    if effect["status"] != "ok":
        return effect
    baseline = calculate_runway(conn)
    if baseline["status"] != "ok":
        return baseline
    scenario = calculate_runway(conn, scenario_deltas=effect["deltas"])
    if scenario["status"] != "ok":
        return scenario

    shown = ("summary", "cash_direction", "runway_months", "monthly_cash_loss",
             "monthly_cash_gain", "cash_balance", "below_safety_threshold")
    b, s = baseline["runway_months"], scenario["runway_months"]
    change = None if b is None or s is None else round(s - b, 2)
    result = dict(
        action=action,
        description=effect["description"],
        params=params,
        baseline={k: baseline[k] for k in shown},
        scenario={k: scenario[k] for k in shown},
        runway_change_months=change,
        change_in_words=_change_in_words(change, scenario),
        safety_threshold_months=baseline["safety_threshold_months"],
        verdict=_verdict(baseline, scenario),
        growth_risk=effect["growth_risk"],
    )
    if action == "delay_hire":
        now = simulate_scenario(conn, "hire", {k: v for k, v in params.items() if k != "delay_months"})
        now_months = now["scenario"]["runway_months"]
        result["runway_months_if_hired_now"] = now_months
        if s is not None and now_months is not None:
            result["change_in_words"] = (
                f"Waiting makes runway {s - now_months:.2f} months LONGER than hiring now "
                f"({s:.2f} against {now_months:.2f}). Compared with not hiring at all, "
                + result["change_in_words"] + ".")
    return _ok(**result)

def _change_in_words(change: float | None, scenario: dict) -> str:
    if change is None:
        return ("cash no longer runs out" if scenario["runway_months"] is None
                else f"cash now runs out, after {scenario['runway_months']} months")
    if change == 0:
        return "runway does not change"
    return f"runway gets {abs(change):.2f} months {'longer' if change > 0 else 'shorter'}"

def _verdict(baseline: dict, scenario: dict) -> str:
    b, s = baseline["runway_months"], scenario["runway_months"]
    if s is None:
        return "cash_does_not_run_out"
    if scenario["below_safety_threshold"] and not baseline["below_safety_threshold"]:
        return "warning_breaches_safety_threshold"
    if b is not None and s >= b:
        return "improves_or_neutral"
    if scenario["below_safety_threshold"]:
        return "warning_below_safety_threshold"
    return "acceptable_but_shorter_runway"

# ----------- Anthropic tool schemas (single source of truth) -----------------

TOOL_SCHEMAS = [
    {
        "name": "query_financials",
        "description": (
            "Run a read-only SQL SELECT against the in-memory accounting database. "
            "Tables: invoices, expenses, cash_snapshots, customers. "
            "Use this when you need raw numbers, lists, or aggregates. "
            "invoices(invoice_id, customer_id, customer_name, amount, issue_date, "
            "due_date, paid_date, status: 'paid' | 'open' = not yet due | 'late' = past due and unpaid). "
            "expenses(expense_id, date, category, amount, description, is_recurring). "
            "cash_snapshots(snapshot_date = month end, cash_balance, collections_in_month, expenses_in_month). "
            "customers(customer_id, name, tier, monthly_arr = invoiced per month, avg_payment_days_late, lateness_jitter). "
            "Dates are text, YYYY-MM-DD. Do sums, averages and shares in the SQL, not in your head. "
            "Only one SELECT (or WITH...SELECT) statement at a time."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "A single SQLite SELECT statement.",
                },
            },
            "required": ["sql"],
        },
    },
    {
        "name": "calculate_runway",
        "description": (
            "Deterministically compute cash runway in months from the latest "
            "cash snapshot and a rolling 3-month burn window. Optionally apply "
            "scenario_deltas to model what-ifs WITHOUT calling simulate_scenario. "
            "Returns cash_direction ('losing cash' or 'gaining cash'), the monthly loss "
            "or gain, runway_months (null if cash does not run out) and low/high bounds. "
            "Prefer simulate_scenario for named actions like hire/cut_spend; use this "
            "tool when you want raw numeric control."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "cash_balance": {"type": "number", "description": "Leave out: the tool reads the real balance. Only for a what-if with a different balance that the user names."},
                "monthly_spending": {"type": "number", "description": "Leave out: the tool reads the real spending. Only for a what-if with a different total monthly spending (before customer payments, NOT the net loss) that the user names."},
                "scenario_deltas": {
                    "type": "object",
                    "description": (
                        "Optional adjustments. Keys: cash_delta, "
                        "monthly_expense_delta, monthly_collection_delta, ar_delay_days."
                    ),
                },
                "burn_window_months": {"type": "integer", "description": "Trailing months to average. Default 3."},
                "safety_threshold_months": {"type": "number", "description": "Months considered 'safe'. Default 6."},
            },
        },
    },
    {
        "name": "simulate_scenario",
        "description": (
            "Compare the baseline runway against a named action. Returns a "
            "structured comparison (baseline, scenario, change in words, verdict). "
            "Use this for hire/delay_hire/cut_spend/ar_delay/price_increase/raise_capital, "
            "and action='combined' when several of them happen together: never add up "
            "separate results yourself."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(KNOWN_ACTIONS.keys()),
                    "description": "Named scenario type.",
                },
                "params": {
                    "type": "object",
                    "description": (
                        "Action-specific parameters. "
                        "hire: salary_annual, count, start_month_offset. "
                        "delay_hire: salary_annual, delay_months, count. "
                        "cut_spend: category, pct. "
                        "ar_delay: days, customer_share (0-1; leave out unless the user states a share: the tool knows the biggest customer's real one). "
                        "price_increase: pct. "
                        "raise_capital: amount. "
                        "combined: actions = [{\"action\": ..., \"params\": {...}}, ...]."
                    ),
                },
            },
            "required": ["action"],
        },
    },
]

def dispatch(conn: sqlite3.Connection, name: str, tool_input: dict) -> dict:
    """Single entry point used by the executor agent's tool_use loop."""
    try:
        if name == "query_financials":
            return query_financials(conn, **tool_input)
        if name == "calculate_runway":
            return calculate_runway(conn, **tool_input)
        if name == "simulate_scenario":
            return simulate_scenario(conn, **tool_input)
        return _err(f"unknown tool '{name}'")
    except TypeError as e:
        return _err(f"bad arguments for {name}: {e}", received=tool_input)
    except Exception as e:
        return _err(f"{name} crashed: {e}")
