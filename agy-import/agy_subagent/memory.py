"""Workspace memory for a subagent, through memory-framework v4's `mem` CLI (`--json`, API v4).

The parent chooses each subagent's memory; nothing is inherited by default:

- `none`: no workspace memory;
- `inherit`: the memory profile, workspace and mode of the calling agent, when it was started
  by `mclaude`, `mcodex` or `magy` (read from the `MEM_*` variables those launchers export);
- a profile of the workspace's store (`memory-profiles` lists them).

The memory itself is delivered the way `magy` delivers it: `mem prepare --client agy` gives the
session environment, and agy's `PreInvocation` hook from memory-framework's `mem-v4` plugin
injects the profile in full on the first model call, a compact delta after an external
`mem publish`, and again after a compaction. Nothing is written into a system prompt.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

RESERVED = ("inherit", "none")
PLUGIN_NAME = "mem-v4"
# The calling agent's own memory session (memory-framework's launchers export these); a subagent
# never inherits them as they are. Configuration such as MEM_STATE_DIR and a frozen policy
# (MEM_FROZEN_MANIFEST, MEM_FROZEN_SHA256) is kept, so `mem prepare` applies it to the subagent too.
_SESSION_VARIABLES = (
    "MEM_API_VERSION", "MEM_CLIENT", "MEM_PROFILE", "MEM_MODE", "MEM_SNAPSHOT", "MEM_SESSION_ID",
    "MEM_GENERATION_ID", "MEM_WORKSPACE", "MEM_AGY_HOOKS", "MEM_CODEX_HOOKS", "MEM_CLAUDE_HOOKS",
    "MEM_CONVERSATION_ID", "MEM_LAUNCH_NONCE", "MEM_EXPLICIT_PROFILE", "MEM_OWNER_PID",
)
_LEGACY_PREFIX = "MEMORY_"  # memory-framework v3


class MemorySetupError(Exception):
    """The requested memory cannot be prepared."""


def mem_executable() -> str:
    explicit = os.environ.get("AGY_SUBAGENT_MEM_BIN")
    if explicit:
        return explicit
    found = shutil.which("mem")
    if found:
        return found
    raise MemorySetupError(
        "memory-framework's `mem` is not on PATH (install memory-framework v4, or set AGY_SUBAGENT_MEM_BIN)"
    )


def _run(arguments: list[str], *, cwd: str | None, timeout: float = 120) -> dict:
    command = [mem_executable(), *arguments, "--json"]
    try:
        done = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MemorySetupError(f"`mem {arguments[0]}` failed: {exc}") from exc
    if done.returncode != 0:
        message = (done.stderr.strip() or done.stdout.strip() or f"exit status {done.returncode}").splitlines()[-1]
        raise MemorySetupError(f"`mem {arguments[0]}`: {message}")
    try:
        value = json.loads(done.stdout)
    except ValueError as exc:
        raise MemorySetupError(f"`mem {arguments[0]}` did not print JSON") from exc
    if not isinstance(value, dict):
        raise MemorySetupError(f"`mem {arguments[0]}` printed an unexpected result")
    return value


def profiles(*, workspace: str | None = None, cwd: str | None = None) -> dict:
    """The memory profiles a subagent can be given: `{workspace, store, profiles: [{id, title}]}`."""
    arguments = ["profiles"]
    workspace = workspace or os.environ.get("MEM_WORKSPACE") or None
    if workspace:
        arguments += ["--workspace", workspace]
    value = _run(arguments, cwd=cwd)
    found = [p for p in value.get("profiles") or [] if isinstance(p, dict) and p.get("id")]
    return {
        "workspace": value.get("workspace"),
        "store": value.get("store"),
        "profiles": [{"id": str(p["id"]), "title": str(p.get("title") or "")} for p in found],
    }


def choices_text(listing: dict) -> str:
    ids = [p["id"] for p in listing.get("profiles") or [] if p["id"] not in RESERVED]
    return ", ".join(["inherit", "none", *ids])


def resolve(choice: str | None, *, workspace: str | None = None, mode: str | None = None,
            cwd: str | None = None) -> dict | None:
    """The memory a new subagent gets, as `{profile, workspace, mode, inherited}`, or None for none."""
    choice = (choice or "").strip()
    if not choice:
        raise MemorySetupError(
            "choose the subagent's memory: `inherit` (yours), `none`, or a profile (see memory-profiles)"
        )
    if choice == "none":
        return None
    if choice == "inherit":
        profile = (os.environ.get("MEM_PROFILE") or "").strip()
        if profile == "none":
            return None
        if not profile:
            raise MemorySetupError(
                "`inherit`: you have no memory profile to pass on (you were not started by mclaude, mcodex "
                "or magy). Choose a profile or `none`."
            )
        return {
            "profile": profile,
            "workspace": workspace or os.environ.get("MEM_WORKSPACE") or None,
            "mode": mode or os.environ.get("MEM_MODE") or None,
            "inherited": True,
        }
    listing = profiles(workspace=workspace, cwd=cwd)
    if choice not in [p["id"] for p in listing["profiles"]]:
        raise MemorySetupError(
            f"unknown memory profile {choice!r} in {listing.get('workspace')}. Choose one of: {choices_text(listing)}"
        )
    return {
        "profile": choice,
        "workspace": listing.get("workspace"),
        "mode": mode or os.environ.get("MEM_MODE") or None,
        "inherited": False,
    }


def plugin_problem(agy_bin: str) -> str | None:
    """Why agy would not inject memory, or None: the `mem-v4` plugin must be installed and enabled."""
    if os.environ.get("AGY_SUBAGENT_MEM_PLUGIN_CHECK") == "0":
        return None
    try:
        done = subprocess.run([agy_bin, "plugin", "list"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"cannot list agy plugins: {exc}"
    # Lines look like `- mem-v4 (enabled, 4.0.0)`.
    for line in done.stdout.splitlines():
        text = line.strip()
        if text.startswith(f"- {PLUGIN_NAME} ("):
            flags = [word.strip() for word in text.split("(", 1)[1].rstrip(")").split(",")]
            if "enabled" in flags:
                return None
            return f"agy's `{PLUGIN_NAME}` plugin is disabled (`agy plugin enable {PLUGIN_NAME}`)"
    return (
        f"agy has no `{PLUGIN_NAME}` plugin, so it would not inject memory. Install it once with "
        f"`agy plugin install <memory-framework>/plugins/agy-mem`"
    )


def child_environment(base: dict[str, str]) -> dict[str, str]:
    """The calling agent's environment without its own memory session."""
    return {
        key: value for key, value in base.items()
        if key not in _SESSION_VARIABLES and not key.startswith(_LEGACY_PREFIX)
    }


def prepare(selection: dict, *, cwd: str, owner_pid: int) -> dict:
    """`mem prepare --client agy` for the selection: `{env, store, profile, workspace, mode, counts}`."""
    arguments = ["prepare", "--client", "agy", "--profile", str(selection["profile"]), "--owner-pid", str(owner_pid)]
    if selection.get("workspace"):
        arguments += ["--workspace", str(selection["workspace"])]
    if selection.get("mode"):
        arguments += ["--mode", str(selection["mode"])]
    value = _run(arguments, cwd=cwd)
    env = value.get("env") if isinstance(value.get("env"), dict) else {}
    # Like magy: the directory `mem` was found in, symlinks not followed (a venv's bin/ would bring its python).
    mem_dir = str(Path(os.path.abspath(mem_executable())).parent)
    return {
        "env": {str(k): str(v) for k, v in env.items()},
        "path_dir": mem_dir,
        "store": value.get("store"),
        "profile": env.get("MEM_PROFILE") or selection["profile"],
        "workspace": env.get("MEM_WORKSPACE") or selection.get("workspace"),
        "mode": env.get("MEM_MODE") or selection.get("mode"),
        "counts": value.get("counts") or {},
    }
