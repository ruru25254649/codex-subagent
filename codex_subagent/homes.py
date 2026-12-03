"""Selecting which Codex home (account, config, sessions) a subagent runs in.

A home is named the way its directory is: `ABC` and `codex-ABC` both mean
`~/.codex-ABC`; `default` means `$CODEX_HOME` or `~/.codex`. A path is taken
as given. The home is never copied or modified: Codex runs with `CODEX_HOME`
pointing at it, so its own login, config and thread history apply.
"""
from __future__ import annotations

import os
from pathlib import Path


class HomeError(Exception):
    pass


def default_home() -> Path:
    configured = os.environ.get("CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


def label_of(path: Path) -> str:
    resolved = path.resolve()
    if resolved == (Path.home() / ".codex").resolve():
        return "default"
    name = resolved.name
    if resolved.parent == Path.home().resolve() and name.startswith(".codex-"):
        return name[1:]
    return str(resolved)


def available() -> list[dict[str, object]]:
    """Homes that exist on this machine: `~/.codex` and every `~/.codex-*` directory."""
    candidates = [Path.home() / ".codex"]
    candidates += sorted(path for path in Path.home().glob(".codex-*") if path.is_dir())
    configured = default_home()
    if configured.resolve() not in {path.resolve() for path in candidates}:
        candidates.insert(0, configured)
    found = []
    for path in candidates:
        if not path.is_dir():
            continue
        found.append({
            "name": label_of(path),
            "path": str(path.resolve()),
            "logged_in": (path / "auth.json").is_file(),
            "has_config": (path / "config.toml").is_file(),
            "is_default": path.resolve() == configured.resolve(),
        })
    return found


def resolve(name: str | None) -> Path:
    """Map a home name or path to an existing directory."""
    if name is None or not name.strip() or name.strip() == "default":
        path = default_home()
    else:
        text = name.strip()
        if "/" in text or text.startswith("~"):
            path = Path(text).expanduser()
        else:
            suffix = text[1:] if text.startswith(".") else text
            if suffix == "codex":
                path = Path.home() / ".codex"
            else:
                if suffix.startswith("codex-"):
                    suffix = suffix[len("codex-"):]
                path = Path.home() / f".codex-{suffix}"
    if not path.is_dir():
        names = ", ".join(str(item["name"]) for item in available()) or "none found"
        raise HomeError(f"Codex home {name!r} does not exist ({path}). Available: {names}")
    return path.resolve()
