"""Small notes that the host hooks and the MCP servers leave each other, per parent agent.

They live under a kind's state root (`<state>/listeners/<parent>.<what>.json`, `<state>/calls/`).
A writer uses one root, the first it is given; a reader looks in all of them, so the hooks and
servers of both kinds understand each other whichever one wrote. Each note is advisory: a note
that cannot be written or read only costs the parent the model call it was meant to save.

- `prompt`: when the user last spoke to the parent. A status asked again with nothing new is held
  until something changes, but never past something the user said.
- `calls/<id>`: how a start, send or answer call ended, by the host's ID for the call (Claude
  Code's `claudecode/toolUseId`). The hook that ends a reply made only of such calls does so
  only once all of them have succeeded.
- `rest`: the reply whose calls ended the parent's turn (Claude Code), for the listener that then
  takes over.
- `steps`: the tool calls of the parent's recent steps (agy), by step index: which of them were
  such calls, and whether they succeeded; `invocation`, when its latest model call started,
  `stopped`, when its turn last ended (so whether it is working now), and `failed`, when the
  server last answered such a call with an error.
"""
from __future__ import annotations

import os
import random
import re
import time
from pathlib import Path

from .store import StoreError, _locked, _private_dir, _read_json, _write_json, parent_key

CALL_TTL = 86400.0
STEPS_KEPT = 64


def _path(root: Path, parent: str, what: str) -> Path:
    return root / "listeners" / f"{parent_key(parent)}.{what}.json"


def _read(path: Path) -> object:
    try:
        return _read_json(path)
    except (StoreError, OSError, ValueError):
        return None


def _write(path: Path, value: object) -> None:
    try:
        _private_dir(path.parent)
        _write_json(path, value)
    except (StoreError, OSError):
        pass


# -- the user spoke ------------------------------------------------------------------------------


def note_prompt(roots: list[Path], parent: str) -> None:
    if roots:
        _write(_path(roots[0], parent, "prompt"), {"at": time.time()})


def prompted_at(roots: list[Path], parent: str) -> float:
    return _latest(roots, parent, "prompt")


# -- calls that leave the parent nothing to do ----------------------------------------------------


def _call_path(root: Path, call_id: str) -> Path:
    return root / "calls" / (re.sub(r"[^A-Za-z0-9_.-]", "_", call_id)[:120] + ".json")


def note_call(roots: list[Path], call_id: object, ok: bool) -> None:
    if not roots or not isinstance(call_id, str) or not call_id:
        return
    _write(_call_path(roots[0], call_id), {"ok": ok, "at": time.time()})
    if random.random() < 0.05:
        _prune(roots[0] / "calls")


def call_ok(roots: list[Path], call_id: str) -> bool | None:
    """True or False once the call has been answered, None while it has not (or is not ours)."""
    for root in roots:
        value = _read(_call_path(root, call_id))
        if isinstance(value, dict):
            return bool(value.get("ok"))
    return None


def _prune(directory: Path) -> None:
    cutoff = time.time() - CALL_TTL
    try:
        for entry in os.scandir(directory):
            if entry.stat().st_mtime < cutoff:
                os.unlink(entry.path)
    except OSError:
        pass


def note_failed(roots: list[Path], parent: str) -> None:
    """The server answered a start, send or answer call of `parent` with an error (agy: its hook
    does not see the result)."""
    if roots:
        _write(_path(roots[0], parent, "failed"), {"at": time.time()})


def failed_at(roots: list[Path], parent: str) -> float:
    return _latest(roots, parent, "failed")


def note_invocation(roots: list[Path], parent: str) -> None:
    """A model call of `parent` is about to start (agy)."""
    if roots:
        _write(_path(roots[0], parent, "invocation"), {"at": time.time()})


def invocation_at(roots: list[Path], parent: str) -> float:
    return _latest(roots, parent, "invocation")


def note_stopped(roots: list[Path], parent: str) -> None:
    """The turn of `parent` is ending (agy's `Stop`)."""
    if roots:
        _write(_path(roots[0], parent, "stopped"), {"at": time.time()})


def working_since(roots: list[Path], parent: str, stale: float = 600.0) -> float | None:
    """When the turn `parent` is in began to make its latest model call, or None when it is idle:
    no model call since its turn last ended. A model call older than `stale` seconds with no end
    noted counts as idle too (its `Stop` may never have been seen)."""
    started = invocation_at(roots, parent)
    if not started or started <= _latest(roots, parent, "stopped") or time.time() - started > stale:
        return None
    return started


def _latest(roots: list[Path], parent: str, what: str) -> float:
    times = [value.get("at") for value in (_read(_path(root, parent, what)) for root in roots) if isinstance(value, dict)]
    return max([float(t) for t in times if isinstance(t, (int, float))] or [0.0])


# -- a turn ended by such calls ---------------------------------------------------------------


def note_rest(roots: list[Path], parent: str, call_id: str) -> None:
    if roots:
        _write(_path(roots[0], parent, "rest"), {"call": call_id, "at": time.time()})


def rested(roots: list[Path], parent: str, call_id: str, within: float = 600.0) -> bool:
    for root in roots:
        value = _read(_path(root, parent, "rest"))
        if isinstance(value, dict) and value.get("call") == call_id and time.time() - float(value.get("at") or 0) < within:
            return True
    return False


# -- the tool calls of recent steps (agy) ---------------------------------------------------------


def note_step(roots: list[Path], parent: str, step: object, neutral: bool, ok: bool) -> None:
    if not roots or not isinstance(step, int):
        return
    path = _path(roots[0], parent, "steps")
    try:
        _private_dir(path.parent)
        with _locked(path.with_suffix(".lock")):
            value = _read(path)
            steps = [s for s in value if isinstance(s, dict)] if isinstance(value, list) else []
            steps.append({"step": step, "neutral": neutral, "ok": ok, "at": time.time()})
            _write_json(path, steps[-STEPS_KEPT:])
    except (StoreError, OSError):
        pass


def steps_from(roots: list[Path], parent: str, first: int, within: float = 3600.0) -> list[dict]:
    """Calls recorded for steps at or after `first`, recently."""
    found = []
    for root in roots:
        value = _read(_path(root, parent, "steps"))
        if isinstance(value, list):
            found += [s for s in value if isinstance(s, dict) and isinstance(s.get("step"), int)
                      and s["step"] >= first and time.time() - float(s.get("at") or 0) < within]
    return found
