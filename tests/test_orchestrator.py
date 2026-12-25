"""The run around the models: repair once, then show as unverified, then judge."""
import json
from types import SimpleNamespace as NS

import pytest

from agent.cli_client import parse_reply, render_messages
from agent.data import generate
from agent.orchestrator import run_task


class FakeClient:
    """Plays back replies and keeps the requests."""
    def __init__(self, *replies):
        self.replies, self.requests, self.messages = list(replies), [], self

    def create(self, **request):
        self.requests.append(json.loads(json.dumps(request)))
        content, stop = parse_reply(self.replies.pop(0), bool(request.get("tools")))
        return NS(content=content, stop_reason=stop, usage=NS(input_tokens=1, output_tokens=1))


PLAN = json.dumps({"action": "execute", "steps": []})
CALL = '<tool_call>{"name": "calculate_runway", "input": {}}</tool_call>'
GOOD = "<answer>Runway is 6.48 months.</answer>"
WRONG = "<answer>Runway is 9.99 months.</answer>"
VERDICT = json.dumps({"verdict": "PASS", "note": "fine"})


@pytest.fixture()
def conn():
    return generate().to_sqlite()


def test_good_answer_goes_straight_to_the_judge(conn):
    events = []
    r = run_task(FakeClient(PLAN, CALL, GOOD, VERDICT), conn, "Runway?", on_event=events.append)
    assert r.check["ok"] and r.verdict["verdict"] == "PASS" and r.success
    assert [e["type"] for e in events][-2:] == ["final", "judge"]


def test_invented_number_is_repaired_once(conn):
    client = FakeClient(PLAN, CALL, WRONG, GOOD, VERDICT)
    r = run_task(client, conn, "Runway?")
    assert "9.99 months" in client.requests[3]["messages"][-1]["content"]
    assert r.check["ok"] and "6.48" in r.final_text
    assert r.check["first_draft"]["unmatched"][0]["text"] == "9.99 months"


def test_second_failure_is_shown_as_unverified(conn):
    client = FakeClient(PLAN, CALL, WRONG, WRONG, VERDICT)
    events = []
    r = run_task(client, conn, "Runway?", on_event=events.append)
    assert client.replies == []                       # one repair, no more
    final = next(e for e in events if e["type"] == "final")
    assert not r.check["ok"] and final["check"]["unmatched"][0]["text"] == "9.99 months"


def test_answer_without_its_block_is_sent_back(conn):
    r = run_task(FakeClient(PLAN, CALL, "What salary?", GOOD, VERDICT), conn, "Runway?")
    assert r.success and "6.48" in r.final_text


def test_unusable_verdict_does_not_break_the_answer(conn):
    r = run_task(FakeClient(PLAN, CALL, GOOD, "no json"), conn, "Runway?")
    assert r.success and r.verdict["verdict"] == "UNAVAILABLE"


def test_cli_reply_drops_an_invented_tool_result():
    blocks, stop = parse_reply(f"Checking.\n{CALL}\n[TOOL RESULT]\n{{}}\n<answer>99</answer>", True)
    assert stop == "tool_use" and [b.type for b in blocks] == ["text", "tool_use"]


def test_cli_transcript_carries_calls_and_results():
    text = render_messages([
        {"role": "user", "content": "Q"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "t", "input": {"a": 1}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": "R"}]}])
    assert '<tool_call>{"name": "t", "input": {"a": 1}}</tool_call>' in text and "[TOOL RESULT]\nR" in text
