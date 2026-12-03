"""Give a Codex subagent a memory-framework task view.

memory-framework's own `memory-codex` launcher injects the selected task's
rendered Memory as Codex developer instructions and exports a few environment
variables for the loader. This module asks the same framework code for the same
two things, so a subagent started here behaves like a `memory-codex --task`
session. It runs the framework in a child Python process: the framework is a
separate checkout with its own module names, and annotation preflight may run
a Codex classifier for minutes.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


class MemorySetupError(Exception):
    """Memory could not be prepared; the subagent must not start without it."""


_BRIDGE = r'''
import json, os, sys
from pathlib import Path

framework = Path(sys.argv[1]).resolve()
action, task, mode, codex_home, codex_bin = sys.argv[2:7]
sys.path[:0] = [str(framework / "clients"), str(framework / "lib")]
os.umask(0o077)
try:
    from base import prepare_session_workspace
    from codex.adapter import CodexAdapter
    from memory_framework.errors import MemoryFrameworkError
    from memory_framework.modes import active_session_mode, parse_session_mode
    from memory_framework.rendering import render_task_view
except Exception as exc:
    print(json.dumps({"error": f"{framework} is not a usable memory-framework checkout: {exc}"}))
    raise SystemExit(2)

try:
    session_mode = parse_session_mode(mode, explicit=True) if mode else active_session_mode()
    workspace, resolved, meta, main_root = prepare_session_workspace(
        session_mode, framework_root=framework, list_tasks=(action == "list"),
    )
    cwd = Path.cwd().resolve()
    adapter = CodexAdapter(
        workspace, codex_home=Path(codex_home), executable=codex_bin, launch_cwd=cwd,
        effective_cwd=cwd, session_mode=resolved, worktree_meta=meta, main_workspace_root=main_root,
    )
    tasks = adapter.available_tasks()
    listing = [{"id": key, "title": getattr(value, "title", key)} for key, value in tasks.items()]
    if action == "list":
        print(json.dumps({"workspace": str(workspace.root), "mode": resolved.env_value(), "tasks": listing}))
        raise SystemExit(0)
    if task not in tasks:
        names = ", ".join(item["id"] for item in listing)
        raise MemoryFrameworkError(f"unknown memory task {task!r}. Available: {names}")
    adapter.ensure_task_annotations(task)
    rendered = render_task_view(
        workspace, task, write_manifest=False, session_mode=resolved.env_value(),
        worktree_meta=meta, persist_output=False,
    )
    environment = {
        "MEMORY_CLIENT": "codex",
        "MEMORY_WORKSPACE": str(workspace.root),
        "MEMORY_FRAMEWORK_ROOT": str(framework),
        "MEMORY_MODE": resolved.env_value(),
        "MEMORY_TASK": task,
    }
    if resolved.is_worktree and main_root is not None:
        environment["MEMORY_MAIN_WORKSPACE"] = str(main_root)
    print(json.dumps({
        "instructions": str(rendered["content"]),
        "environment": environment,
        "workspace": str(workspace.root),
        "mode": resolved.env_value(),
        "loaded": len(rendered["loaded"]),
        "lazy": len(rendered["lazy"]),
    }))
except MemoryFrameworkError as exc:
    print(json.dumps({"error": str(exc)}))
    raise SystemExit(2)
'''


def framework_root(explicit: str | None = None) -> Path:
    candidates = [explicit, os.environ.get("CODEX_SUBAGENT_MEMORY_FRAMEWORK"), os.environ.get("MEMORY_FRAMEWORK_ROOT")]
    launcher = shutil.which("memory-codex")
    if launcher:
        candidates.append(str(Path(launcher).resolve().parent.parent))
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if (path / "lib" / "memory_framework").is_dir() and (path / "clients" / "codex").is_dir():
            return path.resolve()
        if candidate is explicit:
            raise MemorySetupError(f"{path} is not a memory-framework checkout")
    raise MemorySetupError(
        "cannot find memory-framework. Pass memory_framework, set MEMORY_FRAMEWORK_ROOT, "
        "or put memory-codex on PATH."
    )


def _run(
    action: str, *, task: str, framework: str | None, workspace: str | None, mode: str | None,
    codex_home: Path, codex_bin: str, cwd: str, timeout: float,
) -> dict[str, object]:
    root = framework_root(framework)
    environment = os.environ.copy()
    if workspace:
        environment["MEMORY_WORKSPACE"] = str(Path(workspace).expanduser().resolve())
    # The bridge decides the mode from its argument; a stale parent value must not leak in.
    if mode:
        environment.pop("MEMORY_MODE", None)
    environment["CODEX_HOME"] = str(codex_home)
    try:
        completed = subprocess.run(
            [sys.executable, "-c", _BRIDGE, str(root), action, task, mode or "", str(codex_home), codex_bin],
            cwd=cwd, env=environment, text=True, capture_output=True, timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise MemorySetupError(f"memory-framework did not finish preparing {task!r} in {timeout:.0f}s") from None
    except OSError as exc:
        raise MemorySetupError(f"cannot run memory-framework: {exc}") from exc
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    try:
        value = json.loads(lines[-1]) if lines else None
    except ValueError:
        value = None
    if not isinstance(value, dict):
        detail = (completed.stderr or completed.stdout).strip().splitlines()[-3:]
        raise MemorySetupError("memory-framework failed: " + " | ".join(detail))
    if "error" in value:
        raise MemorySetupError(str(value["error"]))
    return value


def prepare(
    task: str, *, framework: str | None, workspace: str | None, mode: str | None,
    codex_home: Path, codex_bin: str, cwd: str, timeout: float = 1200,
) -> dict[str, object]:
    """Preflight and render one task. Returns `instructions` and the session `environment`."""
    return _run("render", task=task, framework=framework, workspace=workspace, mode=mode,
                codex_home=codex_home, codex_bin=codex_bin, cwd=cwd, timeout=timeout)


def tasks(
    *, framework: str | None, workspace: str | None, mode: str | None,
    codex_home: Path, codex_bin: str, cwd: str,
) -> dict[str, object]:
    return _run("list", task="", framework=framework, workspace=workspace, mode=mode,
                codex_home=codex_home, codex_bin=codex_bin, cwd=cwd, timeout=60)
