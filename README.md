# Cash Flow Runway Advisor

A web app where Claude agents answer cash questions for a small company, such as "What is my runway?" or "Can I afford to hire a $140k engineer?". The figures come from tools that query a database and do the arithmetic in code; the model plans, calls the tools and writes the answer. A program then checks every number in the answer against the tool results, and a second model reviews the finished answer.

A team project of three for the Generative AI course at Johns Hopkins University, 2026: **Xing Wang, Yi Lu, Aastik Rajan**. The first version is the work of all three; the number check, the judge in the app and the evaluation below were added in December 2026 by Aastik Rajan.

The company, OrbitSaaS, is fictional: 18 months of invoices, expenses and cash balances made by `agent/data.py` with a fixed seed. It loses $34,073 a month and has 6.5 months of runway, 4.8 after a $140k hire.

## How it works

1. **Planner** (Claude Sonnet 4.6) reads the question and decides: answer it, ask for a missing detail, or say it is out of scope.
2. **Executor** (Claude Haiku 4.5) follows the plan and calls three tools: `query_financials` (read-only SQL on SQLite), `calculate_runway` (3-month average, with a low and high case) and `simulate_scenario` (hire, cut spending, late payment and others, alone or combined, against the baseline).
3. **Number check** (code, `agent/verify.py`) looks for each number and date of the answer in the tool results, the question, or a fixed list of calculations on them that it does again itself. An answer with a number it cannot place goes back to the executor once. If that does not help, the number is shown to the user as unverified.
4. **Judge** (Claude Sonnet 4.6) reviews what code cannot see: whether the question was answered and the right figure used for the right thing. The app shows its verdict under the answer.

The web app streams every step to the browser as it happens. Each question has caps on model turns, tokens, total time and time per tool.

## Results

50 questions, run on 25 December 2026. The right figures are computed from the database by separate code that uses neither the agents nor their tools. 30 questions were used for repairs; the other 20 were left alone until the code was final, and are the ones that count.

| | First version | This version |
|---|---:|---:|
| **Right, 20 untouched questions** | 15 | **18** (repeats: 18 and 17) |
| Right, 30 questions used for repairs | 21 | 30 |
| Answers with a number that has no source, all 50 | 41 | 0 |

With 20 questions the step from 15 to 18 is small and could partly be chance. The clear gain is in the numbers: the check sent 16 of the 50 first drafts back, and none of the final answers had an unmatched number.

What it still gets wrong:

- **The judge is lenient.** In three runs of the 20 untouched questions 7 answers were wrong, and it passed 5 of them.
- **The number check does not see a right figure used for the wrong thing.** When correct figures in the saved answers were changed at random, it caught 87% (98% of dollar amounts, 82% of months, 72% of percentages); the rest happened to equal another accepted figure.
- For "our largest customer pays late" the executor sometimes sets the customer's share of revenue itself instead of leaving it to the tool. One run used 100% and gave 0.99 months instead of 3.8 (the judge caught that one).
- Asked "would we still be losing cash?", it opened with "Yes" in all three runs and then explained correctly that the company would gain cash.
- One answer had the right figures and still called the present runway of 6.48 months "below the 6-month threshold". Neither the check nor the judge noticed.

One fictional company, no login, no memory between questions. Not financial advice. Details: [evaluation](PERFORMANCE_REPORT.md), [design decisions](ARCHITECTURE.md).

## Run it

```bash
pip install -r requirements_web.txt
export ANTHROPIC_API_KEY=...        # your own key; about 3 to 4 cents a question at list price
python -m uvicorn app:app --port 8000
# open http://localhost:8000
```

With Claude Code installed and logged in, `CASHFLOW_BACKEND=cli` runs the agents through `claude -p` instead of an API key. The results above were made this way.

```bash
pip install pytest httpx
python -m pytest tests                                   # no model calls
python -m evaluation.run after && python -m evaluation.grade after
```

The saved questions, answers, tool results and verdicts are in `evaluation/results/`. `evaluation.run` skips questions that are already there, so use a new name for a new run. `cash_flow_runway_advisor-5.ipynb` is the course notebook with the first version (made for Colab).

## Tech

Python, FastAPI, server-sent events, SQLite, pandas, Anthropic API. The code was written with the help of an AI coding agent (Claude Code).
