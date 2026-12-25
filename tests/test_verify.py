"""The number check must catch invented figures and accept honest ones."""
import pytest

from agent.data import generate
from agent.tools import dispatch
from agent.verify import check_answer, find_numbers

WINDOW = ("2024-11-01", "2026-04-30")


@pytest.fixture(scope="module")
def conn():
    return generate().to_sqlite()


def run(conn, *calls):
    return [{"tool": t, "input": i, "result": dispatch(conn, t, i)} for t, i in calls]


RUNWAY = ("calculate_runway", {})
HIRE = ("simulate_scenario", {"action": "hire", "params": {"salary_annual": 140_000}})


def bad(answer, log, question="What is my runway?"):
    return [u["text"] for u in check_answer(question, answer, log, WINDOW)["unmatched"]]


@pytest.mark.parametrize("answer", [
    "Runway is 6.48 months.",
    "About 6.5 months, or roughly 6-month territory.",
    "You lose $34,073 per month, about $34k, with $220,778.18 in the bank ($221K).",
    "You lose roughly $34,000 a month.",
    "Collections cover 73% of spending.",                     # 93,444 / 127,517
    "That is 0.48 months above the 6-month threshold.",       # 6.48 - 6
    "After 3 months you would have $118,558 left.",           # 220,778 - 3 x 34,073
    "At April 30, 2026 you had $220,778; cash ends in November 2026.",
    "1. Runway: 6.48 months\n2. Loss: $34,073",
])
def test_honest_figures_pass(conn, answer):
    assert bad(answer, run(conn, RUNWAY)) == []


@pytest.mark.parametrize("answer, caught", [
    ("Runway is 9.2 months.", "9.2 months"),
    ("Runway is 6.4 months.", "6.4 months"),                  # wrong rounding
    ("Aim for 9+ months of runway.", "9+ months"),
    ("Cash runs out in October 2026.", "October 2026"),        # it is November
    ("Runway is nine months.", "nine months"),
    ("You lose $43,073 per month.", "$43,073"),               # digits swapped
    ("You have $1.2M in the bank.", "$1.2M"),
    ("Typical SaaS companies keep 18% in reserve.", "18%"),
    ("Cash runs out in March 2027.", "March 2027"),
    ("You lose $30,000 a month.", "$30,000"),                 # too rough
    ("You have 220,778 months.", "220,778 months"),           # right digits, wrong unit
])
def test_invented_figures_are_caught(conn, answer, caught):
    assert bad(answer, run(conn, RUNWAY)) == [caught]


def test_same_figure_needs_its_tool_call(conn):
    answer = "With the hire, runway drops to 4.83 months, 25% less."
    assert bad(answer, run(conn, RUNWAY)) != []
    assert bad(answer, run(conn, HIRE)) == []


def test_no_tools_no_figures():
    assert bad("Runway is 6.48 months.", []) == ["6.48 months"]


def test_question_figures_and_their_monthly_share(conn):
    q = "Can I hire at $140k?"
    assert bad("$140,000 a year is $11,667 a month.", run(conn, RUNWAY), q) == []


def test_input_chosen_by_the_model_is_an_assumption(conn):
    log = run(conn, ("simulate_scenario", {"action": "hire", "params": {"salary_annual": 123_000}}))
    r = check_answer("Can I hire someone?", "A hire at $123,000 is possible.", log, WINDOW)
    assert [a["text"] for a in r["assumptions"]] == ["$123,000"]


def test_sql_cannot_vouch_for_a_constant(conn):
    log = run(conn, ("query_financials", {"sql": "SELECT 98765 AS cash_balance"}))
    assert bad("You have $98,765.", log) == ["$98,765"]


def test_sql_total_and_share_are_redone(conn):
    log = run(conn, ("query_financials", {
        "sql": "SELECT customer_name, SUM(amount) AS total FROM invoices GROUP BY 1"}))
    assert bad("MegaCorp is 47.9% of $1,649,108 invoiced.", log) == []
    assert bad("MegaCorp is 52.9% of invoices.", log) == ["52.9%"]


def test_calling_a_losing_company_positive_is_caught(conn):
    log = run(conn, RUNWAY)
    r = check_answer("Runway?", "You are cash-flow positive, generating $34,073 per month.", log, WINDOW)
    assert not r["ok"] and len(r["direction_conflicts"]) == 2
    ok = check_answer("Runway?", "You are not cash-flow positive.", log, WINDOW)
    assert ok["ok"]


def test_wrong_side_of_the_threshold_is_caught(conn):
    log = run(conn, RUNWAY)                                      # 6.48 months, threshold 6
    wrong = check_answer("Runway?", "Your runway is below the 6-month safety threshold.", log, WINDOW)
    assert not wrong["ok"]
    for fine in ("You are above the 6-month safety threshold.",
                 "A new hire could push you below the 6-month safety threshold."):
        assert check_answer("Runway?", fine, log, WINDOW)["ok"]


def test_sql_may_calculate_with_known_numbers(conn):
    log = run(conn, ("query_financials", {"sql": "SELECT SUM(amount) AS total FROM invoices"}),
              ("query_financials", {"sql": "SELECT SUM(amount) AS big FROM invoices WHERE customer_id = 1"}))
    total, big = (c["result"]["rows"][0] for c in log)
    log += run(conn, ("query_financials",
                      {"sql": f"SELECT ROUND(100.0 * {big['big']} / {total['total']}, 2) AS share_pct"}))
    assert bad("The share is 47.86%.", log) == []


def test_positive_is_fine_when_a_scenario_says_so(conn):
    log = run(conn, ("simulate_scenario", {"action": "price_increase", "params": {"pct": 40}}))
    assert check_answer("Prices +40%?", "You become cash-flow positive: $3,304 a month.", log, WINDOW)["ok"]


def test_marketing_30_is_not_a_date():
    assert [c.text for c in find_numbers("Cut marketing 30% by Mar 30, 2026.")] == ["30%"]


def test_comparison_in_words_is_a_source(conn):
    log = run(conn, ("simulate_scenario", {"action": "delay_hire", "params": {"salary_annual": 140_000, "delay_months": 3}}))
    assert bad("Waiting buys 0.76 months over hiring now.", log) == []


def test_labels_and_counts_are_not_figures():
    assert find_numbers("In Q3 2026, on 2026-04-30, ISO9001 and v2 matter.") == []
