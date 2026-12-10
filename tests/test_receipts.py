"""Receipts go back to the model, as for the hosts' own subagents (0.9): no hook ends a turn for
them. Claude Code loads the start, send and answer tools up front, so that the model can make them
in the same reply as its own work (see docs/codex-subagent-design.md, "Receipts")."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agy_subagent.mcp import AgyMcp
from codex_subagent import api, hostpush
from codex_subagent.mcp import CodexMcp

REPOSITORY = Path(__file__).resolve().parents[1]
CLI = REPOSITORY / "bin" / "codex-subagent"
START = "mcp__plugin_subagents_codex-subagent__codex_start"


def post_tool_use(monkeypatch, capsys, session: str) -> dict | None:
    payload = {"session_id": session, "tool_use_id": "t1", "tool_name": START,
               "tool_response": [{"type": "text", "text": "started"}]}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert hostpush.main("claude", "PostToolUse") == 0
    text = capsys.readouterr().out
    return json.loads(text) if text.strip() else None


def test_a_reply_that_only_started_a_subagent_goes_back_to_the_model(codex, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")  # An interactive session, where 0.8 ended the turn.
    view = api.start("SLOW", memory_choice="none", parent="claude-1")
    codex.settle(view["job"], "running")
    assert post_tool_use(monkeypatch, capsys, "claude-1") is None


def test_the_listener_hook_of_an_older_plugin_returns_at_once(codex):
    view = api.start("SLOW", memory_choice="none", parent="claude-1")
    codex.settle(view["job"], "running")
    began = time.monotonic()
    done = subprocess.run([str(CLI), "hook", "claude", "PostToolUseListener"], capture_output=True, text=True,
                          input=json.dumps({"session_id": "claude-1", "tool_use_id": "t1", "tool_name": START}),
                          timeout=30)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert time.monotonic() - began < 10  # It does not stay behind as a listener.


@pytest.mark.parametrize("server", [CodexMcp, AgyMcp])
@pytest.mark.parametrize("host", ["claude", "codex", "agy"])
def test_claude_code_loads_the_dispatch_tools_up_front(codex, agy, server, host):
    p = server.PREFIX
    tools = {tool["name"]: tool for tool in server(host=host, bells=host == "agy").listed_tools()}
    for name, tool in tools.items():
        up_front = host == "claude" and name in (f"{p}_start", f"{p}_send", f"{p}_answer")
        assert tool.get("_meta") == ({"anthropic/alwaysLoad": True} if up_front else None), (host, name)
        # Claude Code cuts the description of a tool it loads up front at 4096 characters.
        assert len(tool["description"]) < 4096


def test_the_guidance_asks_for_one_reply_and_no_polling():
    for server in (CodexMcp, AgyMcp):
        p = server.PREFIX
        text = server.instructions()
        assert f"do not call {p}_status or sleep" in text and "same reply as the start" in text
        start = next(tool for tool in server.tools() if tool["name"] == f"{p}_start")
        assert "in this same reply" in start["description"]
