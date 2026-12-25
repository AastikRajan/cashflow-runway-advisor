"""The stream that the browser gets: answer with its check, then the verdict."""
import json

import pytest

import app as web
from tests.test_orchestrator import CALL, GOOD, PLAN, VERDICT, WRONG, FakeClient

testclient = pytest.importorskip("fastapi.testclient", reason="needs httpx")


def ask(monkeypatch, *replies):
    monkeypatch.setattr(web, "make_client", lambda: FakeClient(*replies))
    with testclient.TestClient(web.app) as client:
        body = client.post("/api/chat", json={"question": "Runway?"}).text
        status = client.get("/api/status").json()
    return [json.loads(x[6:]) for x in body.split("\n\n") if x], status


def test_answer_check_and_verdict_reach_the_browser(monkeypatch):
    events, status = ask(monkeypatch, PLAN, CALL, GOOD, VERDICT)
    kinds = [e["type"] for e in events]
    assert kinds.count("answer") == 1 and kinds[-3:] == ["answer", "judge", "done"]
    answer = next(e for e in events if e["type"] == "answer")
    assert answer["check"]["ok"] and "6.48" in answer["text"]
    assert status["cash_direction"] == "losing cash" and status["runway_months"] == 6.48


def test_unverified_figure_reaches_the_browser(monkeypatch):
    events, _ = ask(monkeypatch, PLAN, CALL, WRONG, WRONG, VERDICT)
    answer = next(e for e in events if e["type"] == "answer")
    assert answer["check"]["unmatched"][0]["text"] == "9.99 months"


def test_clarifying_question_reaches_the_browser(monkeypatch):
    plan = json.dumps({"action": "clarify", "clarifying_questions": ["Which salary?"]})
    events, _ = ask(monkeypatch, plan, VERDICT)
    assert next(e for e in events if e["type"] == "clarify")["questions"] == ["Which salary?"]
