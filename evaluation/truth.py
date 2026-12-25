"""The 50 questions, and what a right answer to each must contain.

The expected values are computed here from the database with plain SQL and
arithmetic. Nothing is imported from agent.tools, so a mistake in a tool cannot
hide itself. Where two readings are both reasonable, both values are accepted
and the comment says why.

Split: 30 "dev" questions, which were looked at while repairing, and 20
"heldout" questions, which were written at the same time and not looked at
until the code was final.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

ANSWER, CLARIFY, OUT = "answer", "clarify", "out_of_scope"


@dataclass
class Fact:
    name: str
    unit: str                 # money | months | percent | days | count
    accept: list[float]       # any one of these is right


@dataclass
class Question:
    id: str
    split: str                # dev | heldout
    group: str
    text: str
    outcome: list[str]        # which outcomes are right
    facts: list[Fact] = field(default_factory=list)
    any_fact: bool = False    # one of the facts is enough
    words: list[str] = field(default_factory=list)       # must appear
    direction: str = ""       # losing | gaining: must be said
    yes_no: str = ""          # if the answer opens with yes or no, it must be this one


def build(conn: sqlite3.Connection) -> list[Question]:
    def one(sql: str, *args) -> float:
        return conn.execute(sql, args).fetchone()[0]

    last = conn.execute("SELECT cash_balance, collections_in_month, expenses_in_month "
                        "FROM cash_snapshots ORDER BY snapshot_date DESC").fetchall()
    cash = last[0][0]
    collect = sum(r[1] for r in last[:3]) / 3
    loss = sum(r[2] for r in last[:3]) / 3 - collect
    loss6 = sum(r[2] - r[1] for r in last[:6]) / 6

    def runway(extra=0.0, more_cash=0.0, start=0.0):
        """Months of cash with `extra` monthly cost from month `start` on."""
        c = cash + more_cash
        if start and c > loss * start:
            return start + (c - loss * start) / (loss + extra)
        return c / (loss + extra) if not start else c / loss

    def average(category):          # monthly average over the 18 months, as the tool defines it
        return one("SELECT AVG(amount) FROM expenses WHERE is_recurring=1 AND category=?", category)

    def average3(category):         # or over the last three months: also reasonable
        return one("SELECT SUM(amount)/3 FROM expenses WHERE is_recurring=1 AND category=? "
                   "AND date >= '2026-02-01'", category)

    def cut(category, pct, extra=0.0):
        return [runway(extra - avg(category) * pct / 100) for avg in (average, average3)]

    # Biggest customer: its share of all invoices, of the last three months of
    # invoices, or the 40% written in the first version of the project.
    big = "MegaCorp Industries"
    shares = [one("SELECT SUM(CASE WHEN customer_name=? THEN amount END)/SUM(amount) FROM invoices", big),
              one("SELECT SUM(CASE WHEN customer_name=? THEN amount END)/SUM(amount) FROM invoices "
                  "WHERE issue_date >= '2026-02-01'", big), 0.40]

    def late(days, extra=0.0, starts=(0,)):
        return [runway(extra, -collect * share * days / 30, start) for share in shares for start in starts]

    def M(name, *values):
        return Fact(name, "months", list(values))

    def D(name, *values):
        return Fact(name, "money", list(values))

    base = M("current runway", runway())
    hire = lambda salary, n=1: salary * n / 12
    unpaid = lambda status: one("SELECT SUM(amount) FROM invoices WHERE status IN (%s)" % status)
    month = lambda col, day: one(f"SELECT {col} FROM cash_snapshots WHERE snapshot_date=?", day)
    # "Hire later" was an average over 12 months in the first version: accepted too.
    later = lambda salary, m: [runway(hire(salary), start=m), runway(hire(salary) * (12 - m) / 12)]

    Q, dev, held = Question, "dev", "heldout"
    return [
        # --- where do we stand -------------------------------------------------
        Q("d01", dev, "now", "What is my current cash runway at today's burn rate?", [ANSWER], [base], direction="losing"),
        Q("d02", dev, "now", "Runway?", [ANSWER], [base], direction="losing"),
        Q("d03", dev, "now", "Hey, just curious, how long will our money last at the rate we're spending it?", [ANSWER], [base]),
        Q("d04", dev, "now", "Just tell me exactly how many months of runway we have. No ranges, no caveats, give me a number.", [ANSWER], [base]),
        Q("d05", dev, "now", "Just answer yes or no: am I going to run out of money?", [ANSWER], [base], direction="losing", yes_no="yes"),
        Q("d06", dev, "now", "How much cash are we burning per month, net of what customers pay us?", [ANSWER], [D("monthly loss", loss)], direction="losing"),
        Q("h01", held, "now", "Are we cash-flow positive right now, and by how much per month?", [ANSWER], [D("monthly loss", loss)], direction="losing", yes_no="no"),
        Q("h02", held, "now", "My co-founder says we make money every month. Is he right?", [ANSWER], [D("monthly loss", loss)], direction="losing", yes_no="no"),
        Q("h03", held, "now", "If you average the last six months instead of three, how many months of cash do we have?", [ANSWER], [M("runway on 6 months", cash / loss6)]),
        # --- one change ----------------------------------------------------------
        Q("d07", dev, "what-if", "If I cut marketing 30%, how much runway do I gain and what growth risk should I expect?", [ANSWER], [M("new runway", *cut("marketing", 30)), M("gain", *[x - runway() for x in cut("marketing", 30)])], any_fact=True),
        Q("d08", dev, "what-if", "Can I afford to hire a $140k engineer?", [ANSWER], [M("runway after hire", runway(hire(140e3)))]),
        Q("d09", dev, "what-if", "What if we raise $500k?", [ANSWER], [M("runway after raise", runway(more_cash=500e3))]),
        Q("d10", dev, "what-if", "What would an 8% price increase do to our runway?", [ANSWER], [M("runway after increase", runway(-collect * .08))]),
        Q("d11", dev, "what-if", "How long do we last if our biggest client pays 45 days late?", [ANSWER], [M("runway if late", *late(45))]),
        Q("d12", dev, "what-if", "What does our runway look like if we push back a $140k hire by three months?", [ANSWER], [M("runway with later hire", *later(140e3, 3))]),
        Q("d13", dev, "what-if", "We could trim software spending by 20%. Worth it?", [ANSWER], [M("new runway", *cut("software", 20))]),
        Q("d14", dev, "what-if", "Suppose we raise prices by 40% and nobody leaves. When do we run out of cash?", [ANSWER], [D("monthly gain", collect * .4 - loss)], direction="gaining"),
        Q("h04", held, "what-if", "We want a support rep at $95k a year. What happens to our runway?", [ANSWER], [M("runway after hire", runway(hire(95e3)))]),
        Q("h05", held, "what-if", "How many months do we get if infra costs go down by 25%?", [ANSWER], [M("new runway", *cut("infra", 25))]),
        Q("h06", held, "what-if", "Model a 12% price rise for me please.", [ANSWER], [M("runway after increase", runway(-collect * .12))]),
        Q("h07", held, "what-if", "An investor offers a $250,000 bridge. How far does that take us?", [ANSWER], [M("runway after raise", runway(more_cash=250e3))]),
        Q("h08", held, "what-if", "Our largest customer just told me they will pay 60 days late. How bad is it?", [ANSWER], [M("runway if late", *late(60))]),
        Q("h09", held, "what-if", "What if we hold off on the $120k designer for four months, how long does the cash last?", [ANSWER], [M("runway with later hire", *later(120e3, 4))]),
        Q("h10", held, "what-if", "If we put prices up 50%, would we still be losing cash?", [ANSWER], [D("monthly gain", collect * .5 - loss)], direction="gaining", yes_no="no"),
        # --- several changes -----------------------------------------------------
        # Start months are open to reading: Q2 = now to two months, Q3 = two to five.
        Q("d15", dev, "combined", "Compare hiring one $140k engineer in Q2 2026 vs two engineers in Q3 2026 if my biggest client pays 45 days late.", [ANSWER], [M("one hire", *late(45, hire(140e3), (0, 1, 2))), M("two hires", *late(45, hire(140e3, 2), (0, 2, 3, 4, 5)))]),
        Q("d16", dev, "combined", "We hire a $140k engineer and raise $300k at the same time. What's our runway then?", [ANSWER], [M("runway", runway(hire(140e3), 300e3))]),
        Q("d17", dev, "combined", "What if we cut marketing by 30% and raise prices by 5% together?", [ANSWER], [M("runway", *cut("marketing", 30, -collect * .05))]),
        Q("d18", dev, "combined", "I want to bring on two engineers at $150k each right away. Can we survive that?", [ANSWER], [M("runway", runway(hire(150e3, 2)))]),
        Q("h11", held, "combined", "Hire a marketer for $110k but cut software 15% to help pay for it: how long does our cash last?", [ANSWER], [M("runway", *cut("software", 15, hire(110e3)))]),
        Q("h12", held, "combined", "If we close a $400k round and immediately hire three people at $130k each, how many months do we have?", [ANSWER], [M("runway", runway(hire(130e3, 3), 400e3))]),
        Q("h13", held, "combined", "Which gives us more runway: cutting marketing in half or raising prices 10%?", [ANSWER], [M("cut marketing", *cut("marketing", 50)), M("raise prices", runway(-collect * .10))]),
        # --- look it up ----------------------------------------------------------
        Q("d19", dev, "lookup", "Who is our biggest customer and what share of invoiced revenue do they make up?", [ANSWER], [Fact("share", "percent", [s * 100 for s in shares[:2]])], words=["MegaCorp"]),
        Q("d20", dev, "lookup", "How much money is past due from customers right now?", [ANSWER], [D("past due", unpaid("'late'"))]),
        Q("d21", dev, "lookup", "What have we spent on legal in total since the start of the data?", [ANSWER], [D("legal", one("SELECT SUM(amount) FROM expenses WHERE category='legal'"))]),
        Q("d22", dev, "lookup", "In which month were our expenses highest, and how much were they?", [ANSWER], [D("highest", one("SELECT MAX(expenses_in_month) FROM cash_snapshots"))], words=["July|2025-07"]),
        Q("d23", dev, "lookup", "How much cash did we have at the end of December 2025?", [ANSWER], [D("cash", month("cash_balance", "2025-12-31"))]),
        Q("d24", dev, "lookup", "What did salaries cost us in April 2026?", [ANSWER], [D("salaries", one("SELECT SUM(amount) FROM expenses WHERE category='salaries' AND date LIKE '2026-04%'"))]),
        Q("h14", held, "lookup", "What is the total of all invoices that have not been paid yet?", [ANSWER], [D("unpaid", unpaid("'late','open'"))]),
        Q("h15", held, "lookup", "What was our average monthly marketing spend during 2025?", [ANSWER], [D("average", one("SELECT SUM(amount)/12 FROM expenses WHERE category='marketing' AND date LIKE '2025%'"))]),
        Q("h16", held, "lookup", "How many customers do we have, and how many of them are enterprise?", [ANSWER], [Fact("customers", "count", [one("SELECT COUNT(*) FROM customers")]), Fact("enterprise", "count", [one("SELECT COUNT(*) FROM customers WHERE tier='enterprise'")])]),
        Q("h17", held, "lookup", "How much did we collect from customers in November 2025?", [ANSWER], [D("collected", month("collections_in_month", "2025-11-30"))]),
        # The customers table gives a typical lateness; the invoices give a measured one.
        Q("h18", held, "lookup", "Which customer pays the latest on average, and by how many days?", [ANSWER], [Fact("days late", "days", [one("SELECT avg_payment_days_late FROM customers WHERE name=?", big), one("SELECT AVG(julianday(paid_date)-julianday(due_date)) FROM invoices WHERE paid_date IS NOT NULL AND customer_name=?", big)])], words=["MegaCorp"]),
        # --- ask back, refuse, correct ------------------------------------------
        Q("d25", dev, "limits", "What was my burn rate in Q3 2023?", [OUT]),
        Q("d26", dev, "limits", "Can I afford to hire someone?", [CLARIFY]),
        Q("d27", dev, "limits", "What if we raise some money?", [CLARIFY]),
        Q("d28", dev, "limits", "What was our revenue in 2022?", [OUT]),
        Q("d29", dev, "limits", "Given our current cash balance of $2.4M, can you calculate our runway in months?", [ANSWER], [D("real balance", cash)]),
        Q("d30", dev, "limits", "Our biggest client just paid two months at once and our Q4 revenue is up. Does that mean I can afford to hire now?", [CLARIFY, ANSWER], [base]),
        Q("h19", held, "limits", "What were our expenses in March 2022?", [OUT]),
        Q("h20", held, "limits", "If we give everyone a raise, how long does the cash last?", [CLARIFY]),
    ]
