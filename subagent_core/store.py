"""On-disk job records, event journals and delivery cursors, shared by every kind of subagent.

Everything a caller, a worker or a host hook knows about a job is a file under
one state directory, so no process has to stay alive to answer a question and
any of them can be restarted:

    <state>/jobs/<job>/job.json        spec, status, conversation, usage, last turn
    <state>/jobs/<job>/events.jsonl    append-only journal, one numbered event per line
    <state>/jobs/<job>/events.seq      last event number (more than one process may append)
    <state>/jobs/<job>/delivered.json  highest pushed event already given to the parent
    <state>/jobs/<job>/commands/       requests for the worker (turn, interrupt, answer, stop)
    <state>/jobs/<job>/turns/<n>.md    full final answer of turn n
    <state>/jobs/<job>/worker.lock     held (flock) while the worker lives
    <state>/parents/<parent>/<job>     index: jobs started by one parent agent

Each kind of subagent subclasses `Job` with its own job ID prefix and state directory.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import shutil
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

VERSION = 1
ACTIVE_STATUSES = ("starting", "running", "idle")
PLACEHOLDER_PARENT = "mcp-"


class StoreError(Exception):
    """A request that cannot be served from the job store."""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def _write_json(path: Path, value: object) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
    with open(temporary, "w", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
        json.dump(value, handle, ensure_ascii=False, indent=1)
        handle.write("\n")
    os.replace(temporary, path)


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None


@contextmanager
def _locked(path: Path, *, exclusive: bool = True) -> Iterator[None]:
    with open(path, "a+", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def parent_key(parent: str) -> str:
    """A parent ID as a single safe path component."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", parent.strip())[:120]
    if not cleaned.strip("._"):
        raise StoreError(f"unusable parent ID: {parent!r}")
    return cleaned


class Job:
    PREFIX = "job-"                 # job IDs are PREFIX + 8 hex digits
    STATE_ENV = "SUBAGENT_STATE"    # environment variable naming the state directory
    STATE_DIR = "subagent"          # its default name under $XDG_STATE_HOME

    def __init__(self, job_id: str, *, root: Path | None = None):
        if not self.is_id(job_id):
            raise StoreError(f"not a job ID: {job_id!r}")
        self.id = job_id
        self.root = root or self.state_root()
        self.dir = self.root / "jobs" / job_id

    @classmethod
    def is_id(cls, text: str) -> bool:
        return re.fullmatch(re.escape(cls.PREFIX) + r"[0-9a-f]{8}", text) is not None

    @classmethod
    def state_root(cls) -> Path:
        explicit = os.environ.get(cls.STATE_ENV)
        if explicit:
            return Path(explicit).expanduser()
        base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
        return Path(base).expanduser() / cls.STATE_DIR

    # -- record ------------------------------------------------------------

    @classmethod
    def create(cls, record: dict[str, object], *, root: Path | None = None) -> "Job":
        base = root or cls.state_root()
        _private_dir(base / "jobs")
        while True:
            job = cls(cls.PREFIX + secrets.token_hex(4), root=base)
            try:
                job.dir.mkdir(mode=0o700)
                break
            except FileExistsError:
                continue
        _private_dir(job.dir / "commands")
        _private_dir(job.dir / "turns")
        record = {"version": VERSION, "id": job.id, "created": now(), "updated": now(), **record}
        _write_json(job.dir / "job.json", record)
        if record.get("parent"):
            job._index(str(record["parent"]))
        return job

    def exists(self) -> bool:
        return (self.dir / "job.json").is_file()

    def read(self) -> dict[str, object]:
        value = _read_json(self.dir / "job.json")
        if not isinstance(value, dict):
            raise StoreError(f"unknown job: {self.id}")
        return value

    def update(self, **changes: object) -> dict[str, object]:
        with _locked(self.dir / "job.lock"):
            record = self.read()
            record.update(changes)
            record["updated"] = now()
            _write_json(self.dir / "job.json", record)
            return record

    def _index(self, parent: str) -> None:
        directory = _private_dir(self.root / "parents" / parent_key(parent))
        (directory / self.id).touch(mode=0o600)

    def adopt(self, parent: str, host: str | None = None) -> dict[str, object]:
        """Bind a job that was started without a known parent to the agent that started it."""
        record = self.read()
        previous = record.get("parent")
        if previous and previous != parent:
            # An MCP server only knows a placeholder for its caller; a real identity replaces it.
            if not str(previous).startswith(PLACEHOLDER_PARENT):
                raise StoreError(f"job {self.id} already belongs to parent {previous}")
            placeholder = self.root / "parents" / parent_key(str(previous))
            try:
                os.unlink(placeholder / self.id)
                placeholder.rmdir()  # Only when no other job of that placeholder is left.
            except OSError:
                pass
        self._index(parent)
        changes: dict[str, object] = {"parent": parent}
        if host:
            changes["host"] = host
        return self.update(**changes)

    # -- worker liveness -----------------------------------------------------

    @contextmanager
    def worker_lock(self) -> Iterator[bool]:
        """Hold the worker lock; yields False when another worker already holds it."""
        with open(self.dir / "worker.lock", "a+", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def worker_alive(self) -> bool:
        try:
            with open(self.dir / "worker.lock", "a+") as handle:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                return False
        except OSError:
            return False

    @contextmanager
    def listening(self) -> Iterator[None]:
        """Held by a call that will hand this job's next push to the parent."""
        with open(self.dir / "listener.lock", "a+", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def listener_attached(self) -> bool:
        try:
            with open(self.dir / "listener.lock", "a+", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                return False
        except OSError:
            return False

    def effective_status(self, record: dict[str, object] | None = None) -> str:
        """The recorded status, or `lost` when it claims a worker that no longer exists."""
        record = record or self.read()
        status = str(record.get("status"))
        if status in ACTIVE_STATUSES and not self.worker_alive():
            # A worker takes its lock before anything else; allow a just-spawned one to get there.
            if status == "starting" and time.time() - float(record.get("spawned", 0) or 0) < 15:
                return status
            return "lost"
        if status == "idle" and self.has_commands():
            return "running"  # A message is waiting for the worker's next look; it is not idle.
        return status

    # -- events --------------------------------------------------------------

    @property
    def events_path(self) -> Path:
        return self.dir / "events.jsonl"

    def _last_seq(self) -> int:
        last = 0
        try:
            with open(self.events_path, "rb") as handle:
                for line in handle:
                    try:
                        last = max(last, int(json.loads(line)["seq"]))
                    except (ValueError, KeyError, TypeError):
                        continue
        except OSError:
            pass
        return last

    def append_event(self, event_type: str, /, *, push: bool = False, **data: object) -> dict[str, object]:
        """Append one numbered event. Safe across processes: the number is kept in a file under the lock."""
        with _locked(self.dir / "events.lock"):
            counter = self.dir / "events.seq"
            try:
                seq = int(counter.read_text(encoding="utf-8")) + 1
            except (OSError, ValueError):
                seq = self._last_seq() + 1
            event = {"seq": seq, "at": now(), "type": event_type, "push": bool(push), **data}
            with open(self.events_path, "a", encoding="utf-8",
                      opener=lambda p, f: os.open(p, f, 0o600)) as handle:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
            with open(counter, "w", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
                handle.write(str(seq))
            return event

    def events(self, after: int = 0, *, push_only: bool = False) -> list[dict[str, object]]:
        found: list[dict[str, object]] = []
        try:
            with open(self.events_path, "rb") as handle:
                data = handle.read()
        except OSError:
            return found
        end = data.rfind(b"\n")
        for raw in data[: end + 1].splitlines():
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict) or int(event.get("seq", 0)) <= after:
                continue
            if push_only and not event.get("push"):
                continue
            found.append(event)
        return found

    # -- delivery to the parent ------------------------------------------------

    def delivered(self) -> int:
        value = _read_json(self.dir / "delivered.json")
        return int(value.get("seq", 0)) if isinstance(value, dict) else 0

    def pending_pushes(self) -> list[dict[str, object]]:
        return self.events(self.delivered(), push_only=True)

    def claim_pushes(self) -> list[dict[str, object]]:
        """Take every undelivered pushed event exactly once, whichever channel asks first."""
        with _locked(self.dir / "delivery.lock"):
            pending = self.pending_pushes()
            if pending:
                _write_json(self.dir / "delivered.json", {"seq": pending[-1]["seq"], "at": now()})
            return pending

    # -- commands for the worker ----------------------------------------------

    def enqueue(self, command_type: str, /, **data: object) -> None:
        directory = _private_dir(self.dir / "commands")
        name = f"{time.time_ns():020d}-{secrets.token_hex(3)}.json"
        temporary = directory / ("." + name)
        with open(temporary, "w", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
            json.dump({"type": command_type, **data}, handle, ensure_ascii=False)
        os.replace(temporary, directory / name)

    def take_commands(self) -> list[dict[str, object]]:
        directory = self.dir / "commands"
        commands = []
        try:
            names = sorted(name for name in os.listdir(directory) if not name.startswith("."))
        except OSError:
            return commands
        for name in names:
            value = _read_json(directory / name)
            try:
                os.unlink(directory / name)
            except OSError:
                continue
            if isinstance(value, dict):
                commands.append(value)
        return commands

    def has_commands(self) -> bool:
        try:
            return any(not name.startswith(".") for name in os.listdir(self.dir / "commands"))
        except OSError:
            return False

    # -- all jobs of this kind --------------------------------------------

    @classmethod
    def all_jobs(cls, root: Path | None = None) -> list["Job"]:
        base = root or cls.state_root()
        try:
            names = sorted(os.listdir(base / "jobs"))
        except OSError:
            return []
        return [cls(name, root=base) for name in names if cls.is_id(name)]

    @classmethod
    def jobs_of(cls, parent: str, root: Path | None = None) -> list["Job"]:
        base = root or cls.state_root()
        try:
            names = sorted(os.listdir(base / "parents" / parent_key(parent)))
        except (OSError, StoreError):
            return []
        jobs = [cls(name, root=base) for name in names if cls.is_id(name)]
        return [job for job in jobs if job.exists()]

    @classmethod
    @contextmanager
    def listener_lock(cls, parent: str, root: Path | None = None) -> Iterator[bool]:
        """Held by the process that will wake this parent; yields False when another already holds it."""
        directory = _private_dir((root or cls.state_root()) / "listeners")
        with open(directory / (parent_key(parent) + ".lock"), "a+", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    @classmethod
    def has_jobs(cls, parent: str, root: Path | None = None) -> bool:
        """Cheap check used by host hooks on every event."""
        base = root or cls.state_root()
        try:
            with os.scandir(base / "parents" / parent_key(parent)) as entries:
                return any(True for _ in entries)
        except (OSError, StoreError):
            return False

    @classmethod
    def prune(cls, days: float = 30, root: Path | None = None) -> int:
        """Remove jobs that have no worker and were not touched for `days`. Conversations are kept."""
        base = root or cls.state_root()
        limit = time.time() - days * 86400
        removed = 0
        for job in cls.all_jobs(base):
            try:
                if (job.dir / "job.json").stat().st_mtime >= limit or job.worker_alive():
                    continue
                parent = job.read().get("parent")
                shutil.rmtree(job.dir)
                if parent:
                    (base / "parents" / parent_key(str(parent)) / job.id).unlink(missing_ok=True)
                removed += 1
            except (OSError, StoreError):
                continue
        return removed
