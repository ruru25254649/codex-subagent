"""Small notes that the host hooks and the MCP servers leave each other, per parent agent.

They live under a kind's state root (`<state>/listeners/<parent>.<what>.json`). A writer uses one
root, the first it is given; a reader looks in all of them, so the hooks and servers of both kinds
understand each other whichever one wrote. Each note is advisory: one that cannot be written or
read only makes a held status or a doorbell less exact.

- `prompt`: when the user last spoke to the parent. A status asked again with nothing new is held
  until something changes, but never past something the user said.
- `invocation`, when the parent's latest model call started, and `stopped`, when its turn last
  ended (agy): whether it is working now, for its doorbells.
"""
from __future__ import annotations

import time
from pathlib import Path

from .store import StoreError, _private_dir, _read_json, _write_json, parent_key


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


# -- whether the parent is working (agy) ------------------------------------------------------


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
