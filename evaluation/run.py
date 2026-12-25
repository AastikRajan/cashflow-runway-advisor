"""Ask the evaluation questions and save every run. Grading is in grade.py.

  python -m evaluation.run after --split dev            # this code
  python -m evaluation.run before --code <old checkout> # another version

Each finished question is written at once to evaluation/results/<name>/<id>.json
and skipped the next time, so a run that stops can go on. The runs go through
`claude -p` unless CASHFLOW_BACKEND=api is set.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("--split", choices=["dev", "heldout"])
    ap.add_argument("--ids", help="comma-separated")
    ap.add_argument("--code", type=Path, default=HERE.parent, help="checkout whose agent/ is tested")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    sys.path.insert(0, str(args.code.resolve()))
    from agent import orchestrator
    from agent.data import generate
    truth = load("evaluation_truth", HERE / "truth.py")
    if os.environ.get("CASHFLOW_BACKEND", "cli") == "cli":
        cli = load("evaluation_cli", HERE.parent / "agent" / "cli_client.py")
        client = cli.ClaudeCLIClient()
    else:
        client = orchestrator.Anthropic()

    out = HERE / "results" / args.name
    out.mkdir(parents=True, exist_ok=True)
    data = generate()
    todo = [q for q in truth.build(data.to_sqlite())
            if (not args.split or q.split == args.split)
            and (not args.ids or q.id in args.ids.split(","))
            and not (out / f"{q.id}.json").exists()]
    limits = orchestrator.Guardrails(max_iterations=14, max_total_tokens=180_000,
                                     max_wall_seconds=180.0, tool_timeout_s=15.0)
    stop = threading.Event()

    # Keep whole tool results also for versions that only save previews of them.
    real_dispatch = orchestrator.dispatch
    logs: dict[int, list] = {}

    def dispatch(conn, name, tool_input):
        result = real_dispatch(conn, name, tool_input)
        logs[id(conn)].append({"tool": name, "input": tool_input, "result": result})
        return result
    orchestrator.dispatch = dispatch

    def ask(q) -> None:
        if stop.is_set():
            return
        conn = data.to_sqlite()
        logs[id(conn)] = []
        r = orchestrator.run_task(client, conn, q.text, guardrails=limits, task_id=q.id).to_dict()
        errors = [s["payload"].get("message", "") for s in r["trace"]["steps"]
                  if s["kind"] == "error" and "claude -p" in str(s["payload"].get("message"))]
        if errors:                     # no answer from the model service: ask again later
            print(q.id, "NOT SAVED", errors[0][:200], flush=True)
            if "limit" in errors[0].lower():
                stop.set()
            return
        r["tool_log"] = logs.pop(id(conn))
        r["models"] = {"planner": orchestrator.PLANNER_MODEL, "executor": orchestrator.EXECUTOR_MODEL,
                       "judge": orchestrator.JUDGE_MODEL}
        (out / f"{q.id}.json").write_text(json.dumps(r, indent=1, default=str), encoding="utf-8")
        print(q.id, r["stopped_reason"], f"{r['trace']['wall_seconds']:.0f}s", flush=True)

    with ThreadPoolExecutor(args.workers) as pool:
        list(pool.map(ask, todo))


if __name__ == "__main__":
    main()
