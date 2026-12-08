"""Workspace memory for a Codex subagent, through memory-framework v4's `mem` CLI (`--json`, API v4).

The parent chooses each subagent's memory; nothing is inherited by default:

- `none`: no workspace memory;
- `inherit`: the memory profile, workspace and mode of the calling agent, when it was started
  by `mclaude`, `mcodex` or `magy` (read from the `MEM_*` variables those launchers export);
- a profile of the workspace's store (`memory-profiles` lists them).

The memory is delivered the way `mcodex` delivers it: `mem prepare --client codex` gives the
session environment, and memory-framework's Codex hooks (`mem install-hooks codex`, gated on
`MEM_CODEX_HOOKS=1`) inject the profile at the session's first prompt, a compact delta after an
external `mem publish`, and again after a compaction. Each memory choice is also registered as a
`spawn_agent` role (`mem-<profile>`, `mem-inherit`, `mem-none`) for this thread only, so the
subagent's own subagents get memory the same way. Nothing goes into developer instructions.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

RESERVED = ("inherit", "none")
ROLE_PREFIX = "mem-"
# The memory-framework hooks a Codex home needs for memory (`mem install-hooks codex`).
HOOK_EVENTS = ("sessionStart", "userPromptSubmit", "preToolUse", "subagentStart", "postCompact")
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
    """The requested memory cannot be prepared; the subagent must not start without it."""


def mem_executable() -> str:
    explicit = os.environ.get("CODEX_SUBAGENT_MEM_BIN")
    if explicit:
        return explicit
    found = shutil.which("mem")
    if found:
        return found
    raise MemorySetupError(
        "memory-framework's `mem` is not on PATH (install memory-framework v4, or set CODEX_SUBAGENT_MEM_BIN)"
    )


def _run(arguments: list[str], *, cwd: str | None, timeout: float = 120) -> dict:
    command = [mem_executable(), *arguments, "--json"]
    try:
        done = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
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
    """The memory a new subagent gets, as `{profile, workspace, mode, inherited, profiles}`, or None."""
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
        workspace = workspace or os.environ.get("MEM_WORKSPACE") or None
        listing = profiles(workspace=workspace, cwd=cwd)
        return {
            "profile": profile, "workspace": workspace or listing.get("workspace"),
            "mode": mode or os.environ.get("MEM_MODE") or None, "inherited": True, "profiles": listing["profiles"],
        }
    listing = profiles(workspace=workspace, cwd=cwd)
    if choice not in [p["id"] for p in listing["profiles"]]:
        raise MemorySetupError(
            f"unknown memory profile {choice!r} in {listing.get('workspace')}. Choose one of: {choices_text(listing)}"
        )
    return {
        "profile": choice, "workspace": listing.get("workspace"),
        "mode": mode or os.environ.get("MEM_MODE") or None, "inherited": False, "profiles": listing["profiles"],
    }


def child_environment(base: dict[str, str]) -> dict[str, str]:
    """The calling agent's environment without its own memory session."""
    return {
        key: value for key, value in base.items()
        if key not in _SESSION_VARIABLES and not key.startswith(_LEGACY_PREFIX)
    }


def prepare(selection: dict, *, cwd: str, owner_pid: int) -> dict:
    """`mem prepare --client codex` for the selection: `{env, path_dir, store, profile, workspace, mode, counts}`."""
    arguments = ["prepare", "--client", "codex", "--profile", str(selection["profile"]), "--owner-pid", str(owner_pid)]
    if selection.get("workspace"):
        arguments += ["--workspace", str(selection["workspace"])]
    if selection.get("mode"):
        arguments += ["--mode", str(selection["mode"])]
    value = _run(arguments, cwd=cwd)
    env = value.get("env") if isinstance(value.get("env"), dict) else {}
    # Like mcodex: the directory `mem` was found in, symlinks not followed.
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


def role_overrides(listing: list[dict]) -> dict[str, str]:
    """Thread config registering one `spawn_agent` role per memory choice, as mcodex does with `-c`."""
    choices = [("inherit", "the same memory profile as you"), ("none", "no workspace memory")]
    choices += [(p["id"], f"the `{p['id']}` memory profile ({p['title'] or p['id']})")
                for p in listing if p["id"] not in RESERVED]
    return {
        f"agents.{ROLE_PREFIX}{choice}.description": (
            f"General-purpose subagent (all your tools, your model) with {what}. For a general subagent pick the "
            "`mem-*` type whose memory fits the task; specialized types start without workspace memory. "
            'With fork_turns="all" it also sees your history and memory.'
        )
        for choice, what in choices
    }


def hooks_problem(hooks: list[dict], home: Path) -> str | None:
    """Why Codex would not inject memory in this home, or None: memory-framework's hooks must be trusted."""
    if hooks and not any("command" in hook for hook in hooks):
        return None  # This Codex does not show hook commands; the first turn's check still reports a miss.
    found: dict[str, dict] = {}
    for hook in hooks:
        command = str(hook.get("command") or "")
        if "MEM_CODEX_HOOKS" in command and "hook codex" in command:
            found.setdefault(str(hook.get("eventName")), hook)
    missing = [event for event in HOOK_EVENTS if event not in found]
    untrusted = [event for event, hook in found.items()
                 if hook.get("trustStatus") != "trusted" or hook.get("enabled") is False]
    if not missing and not untrusted:
        return None
    what = f"missing ({', '.join(missing)})" if missing else f"not trusted or disabled ({', '.join(untrusted)})"
    return (
        f"memory-framework's Codex hooks are {what} in {home}, so Codex would not inject memory. "
        f"Install and trust them once: `CODEX_HOME={home} mem install-hooks codex` (or start mcodex there once)."
    )


def transcript_has_profile(path: str | None, profile: str) -> bool | None:
    """Whether a Codex rollout shows the injected profile; None when there is nothing to read."""
    if not path:
        return None
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return f"# Workspace memory - profile `{profile}`" in text
