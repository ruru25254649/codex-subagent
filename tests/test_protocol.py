"""Contract with the installed Codex: everything codex-subagent sends or expects must exist in
the protocol that `codex app-server` itself describes. Skipped where Codex is not installed."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

CLIENT_REQUESTS = {"initialize", "thread/start", "thread/resume", "thread/compact/start", "turn/start",
                   "turn/steer", "turn/interrupt", "model/list", "config/read"}
SERVER_REQUESTS = {"item/tool/call", "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                   "item/tool/requestUserInput", "item/permissions/requestApproval", "mcpServer/elicitation/request",
                   "currentTime/read"}
NOTIFICATIONS = {"turn/started", "turn/completed", "item/completed", "thread/tokenUsage/updated",
                 "thread/compacted", "error"}
FIELDS = {
    "ThreadStartParams": {"cwd", "developerInstructions", "model", "sandbox", "approvalPolicy", "config", "dynamicTools"},
    "ThreadResumeParams": {"threadId", "cwd", "developerInstructions", "model", "sandbox", "approvalPolicy", "config"},
    "TurnStartParams": {"threadId", "input", "model", "effort"},
    "TurnSteerParams": {"threadId", "expectedTurnId", "input"},
    "TurnInterruptParams": {"threadId", "turnId"},
    "DynamicToolCallParams": {"tool", "arguments", "callId"},
    "DynamicToolCallResponse": {"contentItems", "success"},
    "InitializeParams": {"clientInfo", "capabilities"},
    "InitializeResponse": {"codexHome"},
    "ModelListParams": {"includeHidden", "cursor"},
    "ConfigReadParams": {"cwd"},
    "ThreadTokenUsageUpdatedNotification": {"tokenUsage"},
    "TurnCompletedNotification": {"turn"},
    "ItemCompletedNotification": {"item"},
    "CommandExecutionRequestApprovalResponse": {"decision"},
    "ToolRequestUserInputResponse": {"answers"},
}


@pytest.fixture(scope="module")
def schema(tmp_path_factory) -> Path:
    codex = os.environ.get("CODEX_SUBAGENT_TEST_CODEX") or shutil.which("codex") or str(Path.home() / ".local/bin/codex")
    if not os.access(codex, os.X_OK):
        pytest.skip("Codex is not installed")
    out = tmp_path_factory.mktemp("codex-schema")
    done = subprocess.run([codex, "app-server", "generate-json-schema", "--experimental", "--out", str(out)],
                          capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    if done.returncode != 0:
        pytest.skip(f"this Codex cannot describe its protocol: {done.stderr.strip()[-200:]}")
    return out


def methods(schema: Path, name: str) -> set[str]:
    return set(re.findall(r'"enum":\s*\[\s*"([A-Za-z/]+)"\s*\]', (schema / f"{name}.json").read_text()))


def test_methods_used_exist(schema):
    assert not CLIENT_REQUESTS - methods(schema, "ClientRequest")
    assert not SERVER_REQUESTS - methods(schema, "ServerRequest")
    assert not NOTIFICATIONS - methods(schema, "ServerNotification")
    assert "initialized" in methods(schema, "ClientNotification")


@pytest.mark.parametrize("name", sorted(FIELDS))
def test_fields_used_exist(schema, name):
    (path,) = [p for p in (schema / f"{name}.json", schema / "v1" / f"{name}.json", schema / "v2" / f"{name}.json") if p.exists()][:1]
    assert not FIELDS[name] - set(json.loads(path.read_text()).get("properties", {}))


def test_capabilities_and_config_keys_used_exist(schema):
    text = (schema / "v1" / "InitializeParams.json").read_text()
    assert "experimentalApi" in text and "optOutNotificationMethods" in text
    everything = "".join(path.read_text() for path in schema.rglob("*.json"))
    for key in ("model_auto_compact_token_limit", "model_reasoning_effort", "developer_instructions"):
        assert key in everything, key
