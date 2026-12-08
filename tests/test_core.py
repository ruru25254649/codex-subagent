from __future__ import annotations

from agy_subagent import cli as agy_cli
from codex_subagent import cli as codex_cli
from subagent_core.worker import child_environment


def test_child_environment_clears_both_kinds_of_parent():
    base = {
        "PATH": "/bin", "MEM_STATE_DIR": "/s", "MEM_PROFILE": "ops", "MEMORY_TASK": "x",
        "CODEX_SUBAGENT_PARENT": "p1", "AGY_SUBAGENT_PARENT": "p2", "AGY_SUBAGENT_HOST": "codex",
        "CODEX_THREAD_ID": "t", "CLAUDE_CODE_SESSION_ID": "c", "ANTIGRAVITY_CSRF_TOKEN": "secret",
    }
    assert child_environment(base) == {"PATH": "/bin", "MEM_STATE_DIR": "/s"}


def test_prompt_after_options_on_both_clis():
    for cli in (codex_cli.CLI, agy_cli.CLI):
        arguments = cli.parse(["send", "job", "--effort", "high", "go on"])
        assert (arguments.job, arguments.effort, arguments.prompt) == ("job", "high", "go on")
        assert cli.parse(["mcp", "--listen"]).listen is True
        assert cli.parse(["hook", "agy", "Stop"]).host == "agy"
