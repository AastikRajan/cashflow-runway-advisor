"""Run the agents through the Claude Code CLI (`claude -p`) instead of an API key.

`ClaudeCLIClient().messages.create(...)` takes the same arguments as the
Anthropic client and returns an object of the same shape, so the orchestrator
does not know which one it is talking to. Set CASHFLOW_BACKEND=cli to use it.

The CLI's own tools, settings, plugins and project files are switched off, and
it runs in an empty temporary folder. The app's tools are described in the
system prompt; the model asks for one with a <tool_call> block, which is parsed
here into a normal tool_use block. Each call is one stateless CLI run.

Differences from the API: max_tokens is not enforced, and the CLI adds a few
hundred tokens of its own to every call, among them the date and the user's
mail address. The model is told to ignore them (NO_HOST).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from anthropic.types import TextBlock, ToolUseBlock

TOOL_PROTOCOL = """

TOOL CALLS
You have only the tools below. To call one, write exactly
<tool_call>{"name": "<tool>", "input": {...}}</tool_call>
You may write several <tool_call> blocks in one turn. After the last one, stop:
the results come in the next message. Never write a tool result yourself. When
you need no more tools, write your final answer without any <tool_call>.

TOOLS (JSON schemas):
"""

_CALL = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S)


# The CLI tells the model today's date and facts about the machine and its user.
# The API does not, so they must not play a part in an answer.
NO_HOST = ("\n\nIgnore everything the host program says about today's date, the user, the "
           "computer or the folder. It has nothing to do with this task; never use or repeat it.")


class CLIError(RuntimeError):
    """The CLI did not return an answer (usage limit, login, timeout ...)."""


class _Usage:
    def __init__(self, usage: dict):
        self.input_tokens = (usage.get("input_tokens", 0)
                             + usage.get("cache_creation_input_tokens", 0)
                             + usage.get("cache_read_input_tokens", 0))
        self.output_tokens = usage.get("output_tokens", 0)


class _Message:
    def __init__(self, content: list, stop_reason: str, usage: dict):
        self.content, self.stop_reason, self.usage = content, stop_reason, _Usage(usage)


def render_messages(messages: list[dict]) -> str:
    """Flatten an API message list into one text prompt."""
    if len(messages) == 1 and isinstance(messages[0]["content"], str):
        return messages[0]["content"]
    out = []
    for m in messages:
        content = m["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        for b in content:
            if b["type"] == "text":
                out.append(f"[{m['role'].upper()}]\n{b['text']}")
            elif b["type"] == "tool_use":
                call = json.dumps({"name": b["name"], "input": b["input"]})
                out.append(f"[{m['role'].upper()}]\n<tool_call>{call}</tool_call>")
            elif b["type"] == "tool_result":
                out.append(f"[TOOL RESULT]\n{b['content']}")
    out.append("[Write the next ASSISTANT turn, without this label.]")
    return "\n\n".join(out)


def parse_reply(text: str, tools_allowed: bool) -> tuple[list, str]:
    """Split a reply into text and tool_use blocks. Anything the model wrote
    after its first run of tool calls (an invented result, say) is dropped."""
    first = _CALL.search(text) if tools_allowed else None
    if not first:
        return [TextBlock(type="text", text=text)], "end_turn"
    blocks: list = []
    if text[:first.start()].strip():
        blocks.append(TextBlock(type="text", text=text[:first.start()].strip()))
    pos = first.start()
    while (m := _CALL.search(text, pos)) and not text[pos:m.start()].strip():
        name, args = _parse_call(m.group(1))
        blocks.append(ToolUseBlock(type="tool_use", id="toolu_" + uuid.uuid4().hex[:16],
                                   name=name, input=args))
        pos = m.end()
    return blocks, "tool_use"


def _parse_call(body: str) -> tuple[str, dict]:
    """Read one call; a nested call often lacks its last closing brace."""
    for tail in ("", "}", "}}"):
        try:
            call = json.loads(body + tail)
            return str(call["name"]), call.get("input") or {}
        except (ValueError, KeyError, TypeError):
            continue
    return "malformed_tool_call", {"received": body[:500]}


class ClaudeCLIClient:
    def __init__(self, timeout_s: float = 150.0):
        self.exe = shutil.which("claude")
        if not self.exe:
            raise CLIError("the `claude` command was not found")
        self.timeout_s = timeout_s
        self.messages = self        # so that client.messages.create(...) works

    def create(self, *, model: str, messages: list[dict], system="", tools=None,
               max_tokens: int | None = None, **_) -> _Message:
        if not isinstance(system, str):
            system = "\n".join(b["text"] for b in system)
        if tools:
            system += TOOL_PROTOCOL + json.dumps(tools, indent=1)
        system += NO_HOST
        # The model answers without extended thinking, as in the API calls.
        env = {**os.environ, "MAX_THINKING_TOKENS": "0"}
        env.pop("ANTHROPIC_API_KEY", None)
        with tempfile.TemporaryDirectory(prefix="cashflow_cli_", ignore_cleanup_errors=True) as tmp:
            empty = Path(tmp, "empty")
            empty.mkdir()
            sysfile = Path(tmp, "system.txt")
            sysfile.write_text(system, encoding="utf-8")
            try:
                p = subprocess.run(
                    [self.exe, "-p", "--model", model, "--output-format", "json",
                     "--system-prompt-file", str(sysfile), "--tools", "", "--safe-mode",
                     "--setting-sources", "", "--strict-mcp-config",
                     "--disable-slash-commands", "--no-session-persistence"],
                    input=render_messages(messages), capture_output=True, text=True,
                    encoding="utf-8", cwd=empty, env=env, timeout=self.timeout_s,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except subprocess.TimeoutExpired as e:
                raise CLIError(f"claude -p gave no answer in {self.timeout_s:.0f}s") from e
        try:
            data = json.loads(p.stdout)
        except ValueError:
            raise CLIError(f"claude -p failed: {(p.stdout or p.stderr)[:300]}") from None
        if data.get("is_error") or not data.get("result"):
            raise CLIError(f"claude -p failed: {str(data.get('result'))[:300]}")
        blocks, stop = parse_reply(data["result"], bool(tools))
        return _Message(blocks, stop, data.get("usage", {}))
