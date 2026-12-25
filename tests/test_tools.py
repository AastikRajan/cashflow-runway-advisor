"""The tools must say in words whether the company loses or gains cash."""
import sqlite3

import pytest

from agent.data import generate
from agent.tools import calculate_runway, simulate_scenario


@pytest.fixture(scope="module")
def losing():
    return generate().to_sqlite()


def company(collections, expenses, cash=100_000):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE cash_snapshots(snapshot_date, cash_balance, collections_in_month, expenses_in_month)")
    conn.executemany("INSERT INTO cash_snapshots VALUES (?,?,?,?)",
                     [(f"2026-0{m}-28", cash, collections, expenses) for m in (1, 2, 3)])
    return conn


def test_losing_company_says_so(losing):
    r = calculate_runway(losing)
    assert r["cash_direction"] == "losing cash"
    assert r["monthly_cash_loss"] == pytest.approx(34073.23) and r["monthly_cash_gain"] == 0
    assert r["runway_months"] == 6.48
    assert "LOSING $34,073" in r["summary"]
    assert r["runway_low"] < r["runway_months"] < r["runway_high"]


def test_profitable_company_says_so():
    r = calculate_runway(company(collections=50_000, expenses=40_000))
    assert r["cash_direction"] == "gaining cash"
    assert r["monthly_cash_gain"] == 10_000 and r["monthly_cash_loss"] == 0
    assert r["runway_months"] is None and r["below_safety_threshold"] is False
    assert "GAINING $10,000" in r["summary"] and "does not run out" in r["summary"]


def test_break_even():
    r = calculate_runway(company(40_000, 40_000))
    assert r["cash_direction"] == "break-even" and r["runway_months"] is None


def test_net_loss_is_refused_as_spending(losing):
    """The mistake behind "you are cash-flow positive" in the first version."""
    r = calculate_runway(losing, cash_balance=220778.18, monthly_spending=34073.23)
    assert r["status"] == "error" and "net loss" in r["error"]


def test_other_inputs_are_labelled_hypothetical(losing):
    r = calculate_runway(losing, cash_balance=2_400_000)
    assert r["summary"].startswith("HYPOTHETICAL") and "$220,778" in r["summary"]
    assert not calculate_runway(losing)["hypothetical"]


def test_no_field_leaves_the_sign_open(losing):
    assert not [k for k in calculate_runway(losing) if "net" in k]


def test_price_rise_that_turns_the_company_around(losing):
    r = simulate_scenario(losing, "price_increase", {"pct": 40})
    assert r["baseline"]["cash_direction"] == "losing cash"
    assert r["scenario"]["cash_direction"] == "gaining cash"
    assert r["verdict"] == "cash_does_not_run_out"


def test_cash_already_gone(losing):
    r = simulate_scenario(losing, "ar_delay", {"days": 365})
    assert r["scenario"]["runway_months"] == 0 and r["scenario"]["below_safety_threshold"]


def test_later_hire_is_counted_from_its_start(losing):
    r = simulate_scenario(losing, "delay_hire", {"salary_annual": 140_000, "delay_months": 3})
    cash, loss = 220778.18, 34073.23
    assert r["scenario"]["runway_months"] == pytest.approx(3 + (cash - 3 * loss) / (loss + 140_000 / 12), abs=.01)
    assert "0.76 months LONGER than hiring now" in r["change_in_words"]
    assert r["runway_months_if_hired_now"] < r["scenario"]["runway_months"] < 6.48


def test_combined_equals_one_calculation(losing):
    r = simulate_scenario(losing, "combined", {"actions": [
        {"action": "hire", "params": {"salary_annual": 140_000, "count": 2}},
        {"action": "raise_capital", "params": {"amount": 100_000}}]})
    assert r["scenario"]["runway_months"] == pytest.approx(320778.18 / (34073.23 + 280_000 / 12), abs=.01)


def test_combined_needs_a_list(losing):
    assert simulate_scenario(losing, "combined", {"actions": []})["status"] == "error"
