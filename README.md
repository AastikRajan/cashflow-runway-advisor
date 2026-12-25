# Cash Flow Runway Advisor

A web app where Claude agents answer cash questions for a small company, such as "What is my runway?" or "Can I afford to hire a $140k engineer?". The figures come from tools that query a database and do the arithmetic in code; the model plans, calls the tools and writes the answer.

A team project of three for the Generative AI course at Johns Hopkins University, 2026: **Xing Wang, Yi Lu, Aastik Rajan**.

The company, OrbitSaaS, is fictional: 18 months of invoices, expenses and cash balances made by `agent/data.py` with a fixed seed. For it the tools give a runway of 6.5 months, and 4.8 months after a $140k hire.

## How it works

1. **Planner** (Claude Sonnet) reads the question and decides: answer it, ask for a missing detail, or say it is out of scope.
2. **Executor** (Claude Haiku) follows the plan and calls three tools: `query_financials` (read-only SQL on SQLite), `calculate_runway` (3-month average burn, with a low and high case) and `simulate_scenario` (hire, cut spending, late payment and others against the baseline).
3. **Judge** (Claude Sonnet) grades finished answers on six points, with the correct figures at hand. It runs in the evaluation notebook, not in the web app.

The web app streams every step to the browser as it happens. Each question has caps on model turns, tokens, total time and time per tool.

## Run it

```bash
pip install -r requirements_web.txt
export ANTHROPIC_API_KEY=...        # your own key; each question costs a few cents
python -m uvicorn app:app --port 8000
# open http://localhost:8000
```

`cash_flow_runway_advisor-5.ipynb` runs the agents and the judge step by step (made for Colab).

## Results and limits

- In the saved notebook run the judge passed none of the five test questions: one was partly right and four failed. On the simplest one the agent misread the sign of the burn and called the company cash-flow positive; two others hit the turn limit. The planned 50-question evaluation was stopped before it finished, so there is no success rate to report.
- The caps in the web app were set higher than in that run (14 turns instead of 7). It has not been evaluated again since.
- "Use only figures from tool results" is an instruction to the model. The code does not check it, so a wrong figure can still reach the user.
- One fictional company, no login, no memory between questions. Not financial advice.

More: [design decisions](ARCHITECTURE.md), [evaluation and red-team findings](PERFORMANCE_REPORT.md).

## Tech

Python, FastAPI, server-sent events, SQLite, pandas, Anthropic API. The code was written with the help of an AI coding agent (Claude Code).

## License

MIT
