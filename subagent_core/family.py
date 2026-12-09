"""All the subagents of one parent, of every kind: what the parent is to be told, and when.

Every channel that wakes a parent (a host's Stop hook or listener, an explicit wait) goes
through here, so that whatever wakes it brings everything there is:

- the updates of all its subagents, Codex and agy alike, in one message, so a report of one kind
  is never held up behind a subagent of the other kind that is still working;
- not the first update alone: while a subagent is still working, an update waits until no new
  one has come for a few seconds (`<PREFIX>_SETTLE`, default 5; at most 30 seconds after the
  first), so updates that come close together wake the parent once. A question or an approval
  request, which blocks its subagent, goes at once;
- the latest progress of the subagents still working, when it is new since the parent last saw
  it: progress never wakes the parent, but it comes along when something else does.

Only one channel delivers a parent's batch: it takes every pending update of the family under
one lock, and other channels find nothing left.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import importlib
import json
import os
import time
from pathlib import Path
from typing import Callable, Iterator

from .store import ACTIVE_STATUSES, Job, StoreError, _locked, _private_dir, _read_json, _write_json, parent_key, urgent

KIND_APIS = ("codex_subagent.api", "agy_subagent.api")   # in lock order
SETTLE_LONGEST = 30.0
STOPPED = 0.3   # how long nothing must have been working before that alone lets updates go
STOP_MARK_TTL = 10.0   # the host runs the next hook of the same Stop as soon as one returns


def apis(own) -> list:
    """The `Api` of every kind in use here, `own` first. A kind whose state directory does not
    exist has no subagents and is left out."""
    found = [own]
    for name in KIND_APIS:
        try:
            other = getattr(importlib.import_module(name), "API", None)
        except ImportError:
            continue
        if other is not None and other.Job is not own.Job and other.Job.state_root().is_dir():
            found.append(other)
    return found


def settle_seconds(prefix: str) -> float:
    try:
        return max(0.0, float(os.environ.get(f"{prefix}_SETTLE", "5")))
    except ValueError:
        return 5.0


def stop_event(payload: dict) -> str:
    """One Stop of the host, the same for every hook it runs for that Stop."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:24]


class Settle:
    """When updates that have come in are ready to be handed over."""

    def __init__(self, quiet: float, longest: float = SETTLE_LONGEST):
        self.quiet, self.longest = quiet, max(quiet, longest)
        self.seen: object = None
        self.changed = self.first = 0.0
        self.stopped: float | None = None

    def ready(self, signature: object, *, urgent_now: bool, working: bool) -> bool:
        now = time.monotonic()
        if signature != self.seen:
            self.seen, self.changed = signature, now
            self.first = self.first or now
        # A subagent that stops working may not have written its report yet: allow it a moment.
        self.stopped = None if working else (self.stopped or now)
        return (urgent_now or (self.stopped is not None and now - self.stopped >= STOPPED)
                or now - self.changed >= self.quiet or now - self.first >= self.longest)


class Family:
    """The subagents of `parents` (every kind), plus `pinned` jobs that no index lists under a
    parent yet (a job whose parent is still a placeholder)."""

    def __init__(self, parents: set[str], kinds: list, pinned: list[tuple[object, Job]] = ()):
        self.parents = {p for p in parents if p}
        self.kinds = kinds
        self.pinned = list(pinned)

    # -- who is in it ------------------------------------------------------------------------

    def members(self) -> list[tuple[object, Job]]:
        found: dict[str, tuple[object, Job]] = {}
        for api, job in self.pinned:
            found[job.id] = (api, job)
        for api in self.kinds:
            for parent in self.parents:
                for job in api.Job.jobs_of(parent):
                    found.setdefault(job.id, (api, job))
        return list(found.values())

    @staticmethod
    def _status(job: Job) -> str:
        try:
            return job.effective_status()
        except StoreError:
            return "gone"

    def working(self, members=None) -> list[str]:
        return [job.id for _, job in (members or self.members()) if self._status(job) in ACTIVE_STATUSES[:2]]

    def signature(self, members=None) -> tuple:
        return tuple(sorted((job.id, job.last_pushed()) for _, job in (members or self.members())))

    def cursor(self, members=None) -> int:
        return sum(job.delivered() for _, job in (members or self.members()))

    def pending(self, members=None) -> list[dict]:
        events = []
        for _, job in members or self.members():
            if job.has_news():
                events.extend(job.pending_pushes())
        return events

    # -- handing over --------------------------------------------------------------------------

    def _roots(self) -> list[Path]:
        return [api.Job.state_root() for api in self.kinds if api.Job.state_root().is_dir()]

    def _key(self) -> str:
        parents = sorted(self.parents) or sorted(job.id for _, job in self.pinned)
        return parent_key(parents[0]) if parents else "_"

    @contextlib.contextmanager
    def delivering(self) -> Iterator[None]:
        """Held while one channel takes the family's updates (all kinds, in a fixed order)."""
        with contextlib.ExitStack() as stack:
            for root in self._roots():
                stack.enter_context(_locked(_private_dir(root / "listeners") / f"{self._key()}.deliver.lock"))
            yield

    def claim(self) -> list[tuple[object, list[dict]]]:
        """Take every pending update of the family exactly once: (kind, pushes) per kind."""
        batches: dict[int, tuple[object, list[dict]]] = {}
        with self.delivering():
            for api, job in self.members():
                if not job.has_news():
                    continue
                events = job.claim_pushes()
                if not events:
                    continue
                try:
                    name = job.read().get("name")
                except StoreError:
                    name = None
                batch = batches.setdefault(id(api), (api, []))
                batch[1].extend({"job": job.id, "name": name, "event": event} for event in events)
        for _, pushes in batches.values():
            pushes.sort(key=lambda push: str(push["event"].get("at")))
        return list(batches.values())

    # -- one Stop of the host -----------------------------------------------------------------

    @contextlib.contextmanager
    def stop_lock(self) -> Iterator[bool]:
        """Held by the one hook that answers a Stop for this parent; False when another holds it."""
        with contextlib.ExitStack() as stack:
            for root in self._roots():
                if not stack.enter_context(api_lock(root, self._key())):
                    yield False
                    return
            yield True

    def stop_answered(self, event: str) -> bool:
        """Another hook already answered this very Stop (hosts that run Stop hooks one after another)."""
        for root in self._roots():
            value = _read_json(root / "listeners" / f"{self._key()}.stop.json")
            if isinstance(value, dict) and value.get("event") == event and time.time() - float(value.get("at") or 0) < STOP_MARK_TTL:
                return True
        return False

    def mark_stop(self, event: str) -> None:
        for root in self._roots():
            try:
                _write_json(_private_dir(root / "listeners") / f"{self._key()}.stop.json", {"event": event, "at": time.time()})
            except OSError:
                pass

    # -- staying until there is something --------------------------------------------------------

    def listen(self, seconds: float, *, quiet: float, present: Callable[[], bool] = lambda: True,
               stay: Callable[[list, list[str]], bool] = lambda members, working: bool(working),
               yield_to_others: bool = False, poll: float = 0.1) -> list[tuple[object, list[dict]]]:
        """Stay until the family has updates that have settled (or time is up), then take them all.

        Returns [] when `stay` (given the members and the IDs of those working) says there is no
        reason to stay with nothing pending, when time is up, when `present` says the host is gone,
        or (`yield_to_others`) when another channel has delivered meanwhile.
        """
        deadline = time.monotonic() + seconds
        settle = Settle(quiet)
        seen = self.cursor()
        while True:
            if not present():
                return []
            members = self.members()
            pending = self.pending(members)
            working = self.working(members)
            if pending and (settle.ready(self.signature(members), urgent_now=any(urgent(e) for e in pending),
                                         working=bool(working)) or time.monotonic() >= deadline):
                taken = self.claim()
                if taken:
                    return taken
                # Another channel took them.
                if yield_to_others:
                    return []
                seen, settle = self.cursor(), Settle(quiet)
                continue
            elif not pending:
                if not stay(members, working) or time.monotonic() >= deadline:
                    return []
                if yield_to_others and self.cursor(members) != seen:
                    return []
            time.sleep(poll)


@contextlib.contextmanager
def api_lock(root: Path, key: str) -> Iterator[bool]:
    directory = _private_dir(root / "listeners")
    with open(directory / f"{key}.lock", "a+", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def still_working(family: Family) -> str:
    """The subagents still working, each with its latest progress if the parent has not seen it yet.

    Marks the progress shown as seen, so the next message carries only what is new.
    """
    lines = []
    for _, job in family.members():
        if Family._status(job) not in ACTIVE_STATUSES[:2]:
            continue
        try:
            record = job.read()
        except StoreError:
            continue
        live = record.get("live") if isinstance(record.get("live"), dict) else {}
        name = f" \"{record['name']}\"" if record.get("name") else ""
        line = f"- {job.id}{name}"
        at = live.get("last_progress_at")
        if live.get("last_progress") and at and at != _read_json_quiet(job.dir / "progress_seen.json"):
            line += f" (progress {at}): {live['last_progress']}"
            try:
                _write_json(job.dir / "progress_seen.json", at)
            except OSError:
                pass
        lines.append(line)
    return "Still working:\n" + "\n".join(lines) if lines else ""


def _read_json_quiet(path: Path) -> object:
    try:
        return _read_json(path)
    except (StoreError, OSError, ValueError):
        return None


def render(batches: list[tuple[object, list[dict]]], *, headers: bool = True) -> str:
    """Updates of one or more kinds as one message for the parent."""
    parts = []
    for api, pushes in batches:
        text = api.render_pushes(pushes)
        if text:
            parts.append((api.header() if headers else "") + text)
    return "\n\n".join(parts)
