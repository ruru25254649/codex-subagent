"""Workspace memory for a subagent, through memory-framework v4's `mem` CLI (`--json`, API v4).

The parent chooses each subagent's memory; nothing is inherited by default:

- `none`: no workspace memory;
- `inherit`: the memory profile, workspace and mode of the calling agent, when it was started
  by `mclaude`, `mcodex` or `magy` (read from the `MEM_*` variables those launchers export);
- a profile of the workspace's store (`memory-profiles` lists them).

`mem prepare --client <kind>` gives the subagent's session environment; memory-framework's own
hooks for that client deliver the memory. Each kind subclasses `Memory` with its `mem` client
name, and checks that its client's hooks are in place.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

RESERVED = ("inherit", "none")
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


def transcript_has_profile(path: str | None, profile: str) -> bool | None:
    """Whether a transcript shows the injected profile; None when there is nothing to read."""
    if not path:
        return None
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return f"# Workspace memory - profile `{profile}`" in text


class Memory:
    CLIENT = ""              # `mem prepare --client`, e.g. codex
    MEM_ENV = ""             # environment variable naming the `mem` executable
    LIST_ON_INHERIT = False  # whether `inherit` also lists the store's profiles

    def mem_executable(self) -> str:
        explicit = os.environ.get(self.MEM_ENV)
        if explicit:
            return explicit
        found = shutil.which("mem")
        if found:
            return found
        raise MemorySetupError(
            f"memory-framework's `mem` is not on PATH (install memory-framework v4, or set {self.MEM_ENV})"
        )


    def _run(self, arguments: list[str], *, cwd: str | None, timeout: float = 120) -> dict:
        command = [self.mem_executable(), *arguments, "--json"]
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


    def profiles(self, *, workspace: str | None = None, cwd: str | None = None) -> dict:
        """The memory profiles a subagent can be given: `{workspace, store, profiles: [{id, title}]}`."""
        arguments = ["profiles"]
        workspace = workspace or os.environ.get("MEM_WORKSPACE") or None
        if workspace:
            arguments += ["--workspace", workspace]
        value = self._run(arguments, cwd=cwd)
        found = [p for p in value.get("profiles") or [] if isinstance(p, dict) and p.get("id")]
        return {
            "workspace": value.get("workspace"),
            "store": value.get("store"),
            "profiles": [{"id": str(p["id"]), "title": str(p.get("title") or "")} for p in found],
        }


    @staticmethod
    def choices_text(listing: dict) -> str:
        ids = [p["id"] for p in listing.get("profiles") or [] if p["id"] not in RESERVED]
        return ", ".join(["inherit", "none", *ids])


    def resolve(self, choice: str | None, *, workspace: str | None = None, mode: str | None = None,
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
            listing = self.profiles(workspace=workspace, cwd=cwd) if self.LIST_ON_INHERIT else {}
            return {
                "profile": profile, "workspace": workspace or listing.get("workspace"),
                "mode": mode or os.environ.get("MEM_MODE") or None, "inherited": True,
                "profiles": listing.get("profiles") or [],
            }
        listing = self.profiles(workspace=workspace, cwd=cwd)
        if choice not in [p["id"] for p in listing["profiles"]]:
            raise MemorySetupError(
                f"unknown memory profile {choice!r} in {listing.get('workspace')}. Choose one of: {self.choices_text(listing)}"
            )
        return {
            "profile": choice, "workspace": listing.get("workspace"),
            "mode": mode or os.environ.get("MEM_MODE") or None, "inherited": False, "profiles": listing["profiles"],
        }


    @staticmethod
    def child_environment(base: dict[str, str]) -> dict[str, str]:
        """The calling agent's environment without its own memory session."""
        return {
            key: value for key, value in base.items()
            if key not in _SESSION_VARIABLES and not key.startswith(_LEGACY_PREFIX)
        }


    def prepare(self, selection: dict, *, cwd: str, owner_pid: int) -> dict:
        """`mem prepare --client <client>` for the selection: `{env, path_dir, store, profile, workspace, mode, counts}`."""
        arguments = ["prepare", "--client", self.CLIENT, "--profile", str(selection["profile"]), "--owner-pid", str(owner_pid)]
        if selection.get("workspace"):
            arguments += ["--workspace", str(selection["workspace"])]
        if selection.get("mode"):
            arguments += ["--mode", str(selection["mode"])]
        value = self._run(arguments, cwd=cwd)
        env = value.get("env") if isinstance(value.get("env"), dict) else {}
        # Like mcodex and magy: the directory `mem` was found in, symlinks not followed (a venv's bin/
        # would bring its python).
        mem_dir = str(Path(os.path.abspath(self.mem_executable())).parent)
        return {
            "env": {str(k): str(v) for k, v in env.items()},
            "path_dir": mem_dir,
            "store": value.get("store"),
            "profile": env.get("MEM_PROFILE") or selection["profile"],
            "workspace": env.get("MEM_WORKSPACE") or selection.get("workspace"),
            "mode": env.get("MEM_MODE") or selection.get("mode"),
            "counts": value.get("counts") or {},
        }
