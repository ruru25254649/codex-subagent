"""Doorbells: how an idle agy parent is woken when its subagents have news (`mcp --bells`).

No hook can wake an idle agy agent: agy runs its hooks synchronously, within the agent loop, and
nothing a hook can reach starts a model call. What does is an MCP tool call that agy runs in the
background (`"background": "always"` in the plugin's `mcp_config.json`): the model gets a
placeholder at once, the request stays open, and when the server finally answers it agy puts a
"task finished" message in the conversation. That starts a model call if the agent is idle, or
comes along with its next one if it is working. Answers that arrive close together are taken in
one model call (agy 1.5.27, two answers 150 ms apart).

So under `--bells` a start, send or answer call is a doorbell. The server does the work at once
but leaves the request open, and answers it only to wake the parent; the answer says next to
nothing. What there is to tell comes, as always, from agy's `PreInvocation` hook, which hands
over every update of the parent's subagents, of both kinds, before the model call the doorbell
caused (see `subagent_core.hostpush`). A `<prefix>_wait` call is a doorbell that does no work.

Every request must be answered sometime (else agy's own time limit ends it with an error, which
wakes the parent too), and each answer can wake it once. So they are answered sparingly:

- when updates of the parent's subagents have settled (see `subagent_core.family`) and have not
  been handed over yet, and the parent is idle: one doorbell while a subagent is still working,
  keeping the rest for its updates; all of them when none is, so their answers make one wake.
  While the parent works, its next step brings the updates anyway, and an answer that came in
  during its last step would wake it again for nothing (`marks.working_since`);
- not again before the updates it rang for have been handed over, or RING_AGAIN seconds have
  passed;
- all of them when no subagent is working and nothing is left to hand over (the updates went out
  with something the user said): none is kept open for nothing, and `agy -p` waits for every
  background call before it exits. This may cost the parent a model call with nothing new;
- one, saying so, before agy's time limit for the call (the server's `bell_max`).

The doorbells of a parent live in `<state>/listeners/<parent>.bells/` of the kind whose server
holds them: one file each, with the server's PID (a doorbell of a server that is gone is
dropped), and `<id>.rung` once answered. A doorbell is hung before the work starts, so that agy's
`Stop` hook, which runs as soon as the model call that made it ends, finds it; it is armed once
the work is done. Every server that holds a doorbell of a parent rings for all of them, one at a
time under a lock, so the doorbells of the Codex and agy servers ring together.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import secrets
import time
from pathlib import Path
from typing import Iterator

from . import family as families
from . import marks
from .store import StoreError, _private_dir, _read_json, _write_json, parent_key, urgent

RING_AGAIN = 300.0   # a wake that has not led to the updates being taken may have been lost
LEFT_OVER = 3.0      # nothing working and nothing to tell for this long: let the doorbells go
POLL = 0.05          # how often a waiting call looks whether it was rung
TICK = 0.1           # how often a server that holds doorbells decides

NEWS = "Your subagents have news; it is in front of you with this message."
DONE = "No subagent of yours is working any more, and there is nothing new to tell."


def _directory(root: Path, parent: str) -> Path | None:
    try:
        return root / "listeners" / f"{parent_key(parent)}.bells"
    except StoreError:
        return None


def _alive(pid: object) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (TypeError, ValueError, OSError):
        return False
    return True


class Bell:
    """One open request of the parent: hung, armed once its work is done, rung once."""

    def __init__(self, path: Path):
        self.path = path

    @classmethod
    def hang(cls, root: Path, parent: str) -> "Bell | None":
        directory = _directory(root, parent)
        if directory is None:
            return None
        try:
            _private_dir(directory)
            path = directory / f"{time.time():.6f}-{os.getpid()}-{secrets.token_hex(3)}.json"
            _write_json(path, {"pid": os.getpid(), "at": time.time(), "armed": False})
        except OSError:
            return None
        return cls(path)

    def _record(self) -> dict | None:
        value = _read_json(self.path)
        return value if isinstance(value, dict) else None

    def arm(self) -> None:
        record = self._record()
        if record is not None:
            try:
                _write_json(self.path, dict(record, armed=True))
            except OSError:
                pass

    def armed(self) -> bool:
        record = self._record()
        return bool(record and record.get("armed"))

    def ring(self, text: str) -> None:
        try:
            _write_json(self.path.with_suffix(".rung"), {"text": text, "at": time.time()})
        except OSError:
            pass

    def rung(self) -> str | None:
        """What it was rung with, or None while it was not."""
        value = _read_json(self.path.with_suffix(".rung"))
        return str(value.get("text") or "") if isinstance(value, dict) else None

    def take_down(self) -> None:
        for path in (self.path, self.path.with_suffix(".rung")):
            with contextlib.suppress(OSError):
                path.unlink()


def capable(roots: list[Path], parent: str) -> bool:
    """Whether doorbells have ever been hung for `parent`: its host runs the servers with `--bells`."""
    return any(directory is not None and directory.is_dir() for directory in (_directory(root, parent) for root in roots))


def hanging(roots: list[Path], parent: str, *, armed: bool = False) -> list[Bell]:
    """The doorbells of `parent` not rung yet (only armed ones if `armed`), oldest first. Those of
    a server that is gone are taken down."""
    found: list[tuple[float, Bell]] = []
    for root in roots:
        directory = _directory(root, parent)
        if directory is None:
            continue
        try:
            paths = list(directory.glob("*.json"))
        except OSError:
            continue
        for path in paths:
            bell = Bell(path)
            if path.name.startswith(".") or path.with_suffix(".rung").exists():  # .last.json
                continue
            record = bell._record()
            if record is None:
                continue
            if not _alive(record.get("pid")):
                bell.take_down()
                continue
            if armed and not record.get("armed"):
                continue
            found.append((float(record.get("at") or 0), bell))
    return [bell for _, bell in sorted(found, key=lambda pair: pair[0])]


@contextlib.contextmanager
def _ringing(roots: list[Path], parent: str) -> Iterator[bool]:
    """Held by the one server that decides for the parent's doorbells; False when another does."""
    with contextlib.ExitStack() as stack:
        for root in roots:
            directory = _directory(root, parent)
            if directory is None:
                yield False
                return
            try:
                handle = stack.enter_context(open(_private_dir(directory) / ".ring.lock", "a+",
                                                  opener=lambda p, f: os.open(p, f, 0o600)))
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                yield False
                return
            stack.callback(fcntl.flock, handle.fileno(), fcntl.LOCK_UN)
        yield True


def _last_ring(roots: list[Path], parent: str) -> dict | None:
    latest = None
    for root in roots:
        directory = _directory(root, parent)
        value = _read_json(directory / ".last.json") if directory is not None else None
        if isinstance(value, dict) and (latest is None or float(value.get("at") or 0) > float(latest.get("at") or 0)):
            latest = value
    return latest


def _note_ring(roots: list[Path], parent: str, cursor: int) -> None:
    directory = _directory(roots[0], parent) if roots else None
    if directory is not None:
        with contextlib.suppress(OSError):
            _write_json(_private_dir(directory) / ".last.json", {"cursor": cursor, "at": time.time()})


class Ringer:
    """Decides, for one parent, when its doorbells ring (see the module's rules)."""

    def __init__(self, parent: str, kinds: list, prefix: str):
        self.parent = parent
        self.family = families.Family({parent}, kinds)
        self.quiet = families.settle_seconds(prefix)
        self.settle = families.Settle(self.quiet)
        self.calm_since: float | None = None

    def roots(self) -> list[Path]:
        return [kind.Job.state_root() for kind in self.family.kinds if kind.Job.state_root().is_dir()]

    def tick(self) -> list[Bell]:
        """Ring what is due now; the doorbells rung."""
        roots = self.roots()
        with _ringing(roots, self.parent) as mine:
            if not mine:
                return []
            bells = hanging(roots, self.parent, armed=True)
            if not bells:
                return []
            members = self.family.members()
            pending = self.family.pending(members)
            working = self.family.working(members)
            if pending:
                self.calm_since = None
                if marks.working_since(roots, self.parent) is not None:
                    return []  # Its next step brings them.
                cursor = self.family.cursor(members)
                last = _last_ring(roots, self.parent)
                if last and last.get("cursor") == cursor and time.time() - float(last.get("at") or 0) < RING_AGAIN:
                    return []  # The parent has not taken what the last doorbell rang for yet.
                if not self.settle.ready(self.family.signature(members), urgent_now=any(urgent(e) for e in pending),
                                         working=bool(working)):
                    return []
                chosen = bells[:1] if working else bells
                for bell in chosen:
                    bell.ring(NEWS)
                _note_ring(roots, self.parent, cursor)
                self.settle = families.Settle(self.quiet)
                return chosen
            if working:
                self.calm_since = None
                return []
            self.calm_since = self.calm_since or time.monotonic()
            if time.monotonic() - self.calm_since < LEFT_OVER:
                return []
            for bell in bells:
                bell.ring(DONE)
            return bells
