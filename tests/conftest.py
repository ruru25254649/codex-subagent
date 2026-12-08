from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY))

from codex_subagent import api, store  # noqa: E402


@pytest.fixture
def codex(tmp_path, monkeypatch):
    """An isolated machine: its own home with two Codex homes, a fake Codex, an empty job store."""
    home = tmp_path / "home"
    for name in (".codex", ".codex-ABC"):
        (home / name).mkdir(parents=True)
        (home / name / "auth.json").write_text("{}")
    workdir = tmp_path / "work"
    workdir.mkdir()
    log = tmp_path / "codex-requests.jsonl"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_SUBAGENT_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("CODEX_SUBAGENT_CODEX_BIN", str(REPOSITORY / "tests" / "fake_codex.py"))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_THREADS", str(tmp_path / "threads"))
    monkeypatch.setenv("CODEX_SUBAGENT_MEM_BIN", str(REPOSITORY / "tests" / "fake_mem.py"))
    monkeypatch.setenv("FAKE_MEM_PROFILES", "code-review,ops")
    monkeypatch.setenv("FAKE_MEM_LOG", str(tmp_path / "mem-calls.jsonl"))
    for name in ("CODEX_HOME", "CODEX_SUBAGENT_PARENT", "CODEX_SUBAGENT_HOST", "CLAUDE_CODE_SESSION_ID",
                 "ANTIGRAVITY_CONVERSATION_ID", "XDG_STATE_HOME", "FAKE_CODEX_REPORT_HOME",
                 "FAKE_CODEX_USER_INSTRUCTIONS", "FAKE_CODEX_MEM_HOOKS", "FAKE_CODEX_MEM_INJECT"):
        monkeypatch.delenv(name, raising=False)
    for name in list(os.environ):
        if name.startswith(("MEM_", "MEMORY_")):
            monkeypatch.delenv(name)
    monkeypatch.chdir(workdir)

    class Machine:
        home_dir = home
        cwd = workdir

        @staticmethod
        def requests(method: str | None = None) -> list[dict]:
            if not log.exists():
                return []
            entries = [json.loads(line) for line in log.read_text().splitlines()]
            return [entry for entry in entries if "method" in entry and (method is None or entry["method"] == method)]

        @staticmethod
        def settle(job_id: str, status: str = "idle", seconds: float = 15) -> dict:
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                view = api.status(job_id)
                if view["status"] == status:
                    return view
                time.sleep(0.05)
            raise AssertionError(f"{job_id} is {api.status(job_id)['status']}, expected {status}")

    yield Machine
    for job in store.all_jobs():
        if job.worker_alive():
            job.enqueue("stop")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and any(job.worker_alive() for job in store.all_jobs()):
        time.sleep(0.05)
