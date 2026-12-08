"""The common interface: every operation a host can ask for.

The CLI and the MCP server are thin bindings of these functions, and the host
plugins use only those two. Each function takes plain values and returns a
JSON-serialisable dict; failures raise `ApiError` with a message meant for the
calling agent.
"""
from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import homes, memory
from .appserver import AppServer, AppServerError, codex_executable
from .store import ACTIVE_STATUSES, Job, StoreError, all_jobs, jobs_of, prune, state_root

SANDBOXES = ("read-only", "workspace-write", "danger-full-access")
APPROVAL_POLICIES = ("untrusted", "on-request", "never")
PACKAGE_ROOT = Path(__file__).resolve().parent.parent


class ApiError(Exception):
    pass


# -- who is asking -------------------------------------------------------------


def detect_parent() -> tuple[str | None, str | None]:
    """The calling agent's identity, from what its host exports to commands it runs."""
    for name, host in (
        ("CODEX_SUBAGENT_PARENT", os.environ.get("CODEX_SUBAGENT_HOST")),
        ("ANTIGRAVITY_CONVERSATION_ID", "agy"),
        ("CLAUDE_CODE_SESSION_ID", "claude"),
    ):
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip(), host
    return None, None


_JOB_ID = re.compile(r"cx-[0-9a-f]{8}")


def resolve(reference: object, among: list[str] | None = None) -> str:
    """A job ID from a job ID or a job name.

    A name is looked up among the caller's own jobs (`among`, else the jobs of the
    detected parent, else every job); when several share it the newest wins.
    """
    text = str(reference or "").strip()
    if _JOB_ID.fullmatch(text):
        return text
    if not text or "/" in text or text.startswith("."):
        raise ApiError(f"unknown job: {text or '(empty)'}")
    if among is not None:
        candidates = [Job(job_id) for job_id in among]
    else:
        parent, _ = detect_parent()
        candidates = jobs_of(parent) if parent else all_jobs()
    matches = []
    for job in candidates:
        try:
            record = job.read()
        except StoreError:
            continue
        if record.get("name") == text:
            matches.append((str(record.get("created") or ""), job.id))
    if not matches:
        raise ApiError(f"unknown job: {text} (not a job ID, and none of your jobs has that name)")
    return max(matches)[1]


def _job(reference: object) -> Job:
    job_id = resolve(reference)
    try:
        job = Job(job_id)
    except StoreError as exc:
        raise ApiError(str(exc)) from exc
    if not job.exists():
        raise ApiError(f"unknown job: {job_id}")
    return job


def parse_tokens(value: object) -> int | None:
    """`400000`, `400k` or `1.2m` as a token count."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ApiError(f"not a token count: {value!r}")
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kKmM]?)\s*", str(value))
        if not match:
            raise ApiError(f"not a token count: {value!r} (use e.g. 400000 or 400k)")
        number = float(match.group(1)) * {"": 1, "k": 1e3, "m": 1e6}[match.group(2).lower()]
    if number < 1000:
        raise ApiError(f"auto-compact limit {value!r} is below 1000 tokens")
    return int(number)


# -- views -----------------------------------------------------------------------


def _view(job: Job, record: dict | None = None) -> dict[str, object]:
    record = record or job.read()
    spec = record.get("spec") or {}
    view: dict[str, object] = {
        "job": job.id,
        "name": record.get("name"),
        "status": job.effective_status(record),
        "parent": record.get("parent"),
        "home": spec.get("home_label"),
        "cwd": spec.get("cwd"),
        "thread": record.get("thread"),
        "turns": record.get("turns") or 0,
        "created": record.get("created"),
        "updated": record.get("updated"),
    }
    for key in ("effective", "usage", "last", "error"):
        if record.get(key):
            view[key] = record[key]
    if spec.get("memory_choice"):
        view["memory"] = (record.get("memory_view") or {}).get("profile") or spec["memory_choice"]
    view["undelivered_pushes"] = len(job.pending_pushes())
    return view


def describe_event(event: dict) -> str:
    """One pushed event as the parent agent reads it."""
    kind = event.get("type")
    if kind == "notify":
        label = {"question": "asks", "finding": "reports a finding", "progress": "reports progress"}.get(
            str(event.get("kind")), "says")
        return f"{label}: {event.get('message')}"
    if kind == "turn_completed":
        status = event.get("status")
        usage = event.get("usage") or {}
        size = ""
        if usage.get("context_tokens") and usage.get("context_window"):
            size = f", context {usage['context_tokens']}/{usage['context_window']} tokens"
        head = f"finished turn {event.get('turn')} ({status}{size})"
        if event.get("error"):
            head += f" with error: {event['error']}"
        text = str(event.get("final") or "").strip() or "(no final message)"
        if event.get("truncated"):
            text += f"\n[truncated; full text in {event.get('final_path')}]"
        return f"{head}. Final answer:\n{text}"
    if kind == "approval_request":
        return (
            f"needs a decision (request {event.get('request')}): {event.get('summary')}. "
            "Answer with the `answer` operation: accept or decline."
        )
    if kind == "failed":
        return f"failed: {event.get('error')}"
    if kind == "memory_missing":
        return f"ran without its workspace memory (profile {event.get('profile')}): {event.get('message')}"
    if kind == "message":
        return f"says ({event.get('phase') or 'commentary'}): {event.get('text')}"
    return f"{kind}: " + ", ".join(f"{k}={v}" for k, v in event.items() if k not in ("seq", "at", "type", "push"))


def render_pushes(pushes: list[dict]) -> str:
    """Pushed events of one or more jobs as one message for the parent."""
    lines = []
    for push in pushes:
        name = f" \"{push['name']}\"" if push.get("name") else ""
        lines.append(f"- Codex subagent {push['job']}{name} {describe_event(push['event'])}")
    return "\n".join(lines)


# -- starting and talking --------------------------------------------------------


def _spawn(job: Job) -> None:
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(PACKAGE_ROOT) + os.pathsep + environment.get("PYTHONPATH", "")
    job.update(status="starting", spawned=time.time(), error=None)
    log = open(job.dir / "worker.log", "ab", opener=lambda p, f: os.open(p, f, 0o600))
    try:
        subprocess.Popen(
            [sys.executable, "-m", "codex_subagent.worker", job.id],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=environment,
            cwd=str(job.read()["spec"]["cwd"]), start_new_session=True, close_fds=True,
        )
    finally:
        log.close()


def _await_ready(job: Job, seconds: float) -> dict:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        record = job.read()
        status = job.effective_status(record)
        if status != "starting" or time.monotonic() >= deadline:
            return record
        time.sleep(0.15)


def start(
    prompt: str, *, memory_choice: str | None, cwd: str | None = None, home: str | None = None, model: str | None = None,
    effort: str | None = None, memory_workspace: str | None = None, memory_mode: str | None = None,
    compact_limit: object = None,
    sandbox: str | None = None, approval_policy: str | None = None, approvals: str = "decline",
    developer_instructions: str | None = None, config: dict | None = None, name: str | None = None,
    parent: str | None = None, host: str | None = None, linger: float = 900, turn_timeout: float = 0,
    push_commentary: bool = False, validate_model: bool = True, ready_timeout: float = 45,
) -> dict[str, object]:
    """Start a Codex subagent on a task. Returns at once; the work continues in the background.

    `memory_choice` is the subagent's workspace memory, chosen by the caller: `inherit` (the caller's own
    memory-framework profile), `none`, or a profile of the workspace's store.
    """
    if not isinstance(prompt, str) or not prompt.strip():
        raise ApiError("prompt is empty")
    directory = Path(cwd or os.getcwd()).expanduser()
    if not directory.is_dir():
        raise ApiError(f"cwd is not a directory: {directory}")
    try:
        home_path = homes.resolve(home)
        codex_bin = codex_executable()
    except (homes.HomeError, AppServerError) as exc:
        raise ApiError(str(exc)) from exc
    if sandbox and sandbox not in SANDBOXES:
        raise ApiError(f"sandbox must be one of {', '.join(SANDBOXES)}")
    if approval_policy and approval_policy not in APPROVAL_POLICIES:
        raise ApiError(f"approval_policy must be one of {', '.join(APPROVAL_POLICIES)}")
    if approvals not in ("decline", "ask"):
        raise ApiError("approvals must be `decline` or `ask`")
    if memory_mode and memory_mode not in ("mainline", "readonly"):
        raise ApiError("memory_mode must be `mainline` or `readonly`")
    try:
        selection = memory.resolve(memory_choice, workspace=memory_workspace, mode=memory_mode, cwd=str(directory))
    except memory.MemorySetupError as exc:
        raise ApiError(str(exc)) from exc
    if config is not None and not isinstance(config, dict):
        raise ApiError("config must be an object of Codex config overrides")
    if parent is None:
        parent, detected = detect_parent()
        host = host or detected
    spec = {
        "cwd": str(directory.resolve()), "home": str(home_path), "home_label": homes.label_of(home_path),
        "codex_bin": codex_bin, "model": model, "effort": effort,
        "memory_choice": str(memory_choice).strip(), "memory": selection,
        "compact_limit": parse_tokens(compact_limit), "sandbox": sandbox, "approval_policy": approval_policy,
        "approvals": approvals, "developer_instructions": developer_instructions, "config": config or {},
        "linger": float(linger), "turn_timeout": float(turn_timeout), "push_commentary": bool(push_commentary),
        "validate_model": bool(validate_model),
    }
    prune()
    job = Job.create({"name": name, "parent": parent, "host": host, "status": "starting", "spec": spec, "turns": 0})
    job.append_event("created", prompt=prompt[:2000])
    job.enqueue("turn", prompt=prompt)
    _spawn(job)
    record = _await_ready(job, ready_timeout)
    view = _view(job, record)
    if view["status"] == "failed":
        raise ApiError(f"job {job.id} could not start: {record.get('error')}")
    if view["status"] == "starting":
        view["note"] = "still starting (memory preparation or Codex startup); wait reports the outcome"
    return view


def send(job_id: str, prompt: str, *, queue: bool = False, model: str | None = None,
         effort: str | None = None, ready_timeout: float = 45) -> dict[str, object]:
    """Send the subagent another message: it steers a running turn, or starts the next one."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ApiError("prompt is empty")
    job = _job(job_id)
    record = job.read()
    status = job.effective_status(record)
    if status not in ACTIVE_STATUSES and not record.get("thread"):
        raise ApiError(f"job {job.id} has no Codex thread to continue ({status}: {record.get('error')})")
    job.enqueue("turn", prompt=prompt, queue=bool(queue), model=model, effort=effort)
    if status == "running":
        delivery = "queued after the running turn" if queue else "steered the running turn"
    else:
        delivery = "started a new turn"
    # A worker may be leaving (idle too long) just as the message arrives: make sure one takes it.
    deadline = time.monotonic() + 25  # A leaving worker holds its lock until Codex has shut down.
    while job.has_commands() and time.monotonic() < deadline:
        if not job.worker_alive():
            job.append_event("respawned", previous=status)
            _spawn(job)
            record = _await_ready(job, ready_timeout)
            if job.effective_status(record) == "failed":
                raise ApiError(f"job {job.id} could not resume: {record.get('error')}")
            delivery = "resumed the Codex thread; the message starts a new turn"
            break
        time.sleep(0.1)
    view = _view(job)
    view["delivery"] = delivery
    return view


def _control(job_id: str, action: str, **data: object) -> dict[str, object]:
    job = _job(job_id)
    if job.effective_status() not in ACTIVE_STATUSES:
        raise ApiError(f"job {job.id} is {job.effective_status()}; nothing to {action}")
    job.enqueue(action, **data)
    # Report the state after the worker has acted, not the moment the request was queued.
    deadline = time.monotonic() + (12 if action == "stop" else 3)
    while time.monotonic() < deadline and job.worker_alive():
        if not job.has_commands() and action != "stop":
            break
        time.sleep(0.1)
    return _view(job)


def cancel(job_id: str) -> dict[str, object]:
    """Interrupt the running turn. The job stays usable for another message."""
    return _control(job_id, "interrupt")


def stop(job_id: str) -> dict[str, object]:
    """End the job's worker now. The Codex thread remains and `send` can resume it."""
    return _control(job_id, "stop")


def compact(job_id: str) -> dict[str, object]:
    """Ask Codex to compact the idle job's context now."""
    return _control(job_id, "compact")


def answer(job_id: str, request: str, decision: str = "decline", text: str | None = None) -> dict[str, object]:
    """Answer an approval request or a question the subagent pushed."""
    return _control(job_id, "answer", request=request, decision=decision, text=text)


def adopt(job_id: str, parent: str, host: str | None = None) -> dict[str, object]:
    job = _job(job_id)
    try:
        job.adopt(parent, host)
    except StoreError as exc:
        raise ApiError(str(exc)) from exc
    return _view(job)


# -- hearing back ------------------------------------------------------------------


def _selected(job_id: str | None, parent: str | None) -> list[Job]:
    if job_id:
        return [_job(job_id)]
    if parent is None:
        parent, _ = detect_parent()
    if not parent:
        raise ApiError("name a job, or a parent whose jobs to follow")
    return jobs_of(parent)


def _claim(jobs: list[Job], *, peek: bool) -> list[dict]:
    pushes = []
    for job in jobs:
        events = job.pending_pushes() if peek else job.claim_pushes()
        if not events:
            continue
        name = job.read().get("name")
        pushes.extend({"job": job.id, "name": name, "event": event} for event in events)
    pushes.sort(key=lambda push: str(push["event"].get("at")))
    return pushes


def inbox(parent: str | None = None, *, job_id: str | None = None, peek: bool = False) -> dict[str, object]:
    """Everything the subagents pushed that the parent has not been given yet."""
    jobs = _selected(job_id, parent)
    pushes = _claim(jobs, peek=peek)
    return {
        "pushes": pushes,
        "text": render_pushes(pushes),
        "active": [job.id for job in jobs if job.effective_status() in ACTIVE_STATUSES[:2]],
    }


def wait(job_id: str | None = None, *, parent: str | None = None, timeout: float = 0,
         poll: float = 0.25) -> dict[str, object]:
    """Block until a subagent pushes something, or until none of the jobs is working any more.

    Each pushed event is returned once, here or through a host hook, whichever
    asks first. `timeout` 0 waits without limit.
    """
    deadline = time.monotonic() + timeout if timeout and timeout > 0 else None
    with contextlib.ExitStack() as marks:
        marked: set[str] = set()
        while True:
            jobs = _selected(job_id, parent)
            for job in jobs:
                if job.id not in marked:
                    marks.enter_context(job.listening())
                    marked.add(job.id)
            pushes = _claim(jobs, peek=False)
            working = [job.id for job in jobs if job.effective_status() in ("starting", "running")]
            if pushes or not working or (deadline is not None and time.monotonic() >= deadline):
                reason = "push" if pushes else ("timeout" if working else "no job is working")
                return {
                    "reason": reason, "pushes": pushes, "text": render_pushes(pushes),
                    "working": working, "jobs": [_view(job) for job in jobs],
                }
            time.sleep(poll)


def status(job_id: str) -> dict[str, object]:
    return _view(_job(job_id))


def list_jobs(parent: str | None = None, *, everything: bool = False) -> dict[str, object]:
    if everything:
        jobs = all_jobs()
    else:
        if parent is None:
            parent, _ = detect_parent()
        jobs = jobs_of(parent) if parent else all_jobs()
    return {"jobs": [_view(job) for job in jobs], "state": str(state_root())}


def events(job_id: str, after: int = 0, limit: int = 200) -> dict[str, object]:
    """The job's journal after event number `after`: every message, command and status change."""
    job = _job(job_id)
    found = job.events(int(after))
    more = len(found) > limit
    return {"job": job.id, "events": found[:limit], "more": more, "status": job.effective_status()}


def result(job_id: str, turn: int | None = None) -> dict[str, object]:
    """The full final answer of a finished turn (the latest by default)."""
    job = _job(job_id)
    record = job.read()
    number = int(turn or record.get("turns") or 0)
    path = job.dir / "turns" / f"{number}.md"
    view = _view(job, record)
    if not path.is_file():
        view["final"] = None
        view["note"] = "no finished turn yet" if number <= 1 else f"turn {number} has not finished"
        return view
    view.update(turn=number, final=path.read_text(encoding="utf-8"), final_path=str(path))
    return view


# -- discovery ----------------------------------------------------------------------


def list_homes() -> dict[str, object]:
    return {"homes": homes.available()}


def models(home: str | None = None) -> dict[str, object]:
    """Models the selected Codex home offers, asked from Codex itself."""
    try:
        home_path = homes.resolve(home)
        environment = os.environ.copy()
        environment["CODEX_HOME"] = str(home_path)
        server = AppServer(env=environment, cwd=str(Path.home()))
    except (homes.HomeError, AppServerError) as exc:
        raise ApiError(str(exc)) from exc
    try:
        server.initialize()
        found = server.models()
    except AppServerError as exc:
        raise ApiError(f"{exc}\n{server.stderr_text()[-800:]}".strip()) from exc
    finally:
        server.close()
    return {
        "home": homes.label_of(home_path),
        "models": [
            {
                "model": item.get("model") or item.get("id"),
                "name": item.get("displayName"),
                "default": bool(item.get("isDefault")),
                "hidden": bool(item.get("hidden")),
                "default_effort": item.get("defaultReasoningEffort"),
                "efforts": [
                    option.get("reasoningEffort") for option in item.get("supportedReasoningEfforts") or []
                    if isinstance(option, dict)
                ],
            }
            for item in found
        ],
    }


def memory_profiles(*, cwd: str | None = None, memory_workspace: str | None = None) -> dict[str, object]:
    """The memory a subagent can be given here: `inherit` (yours), `none`, or a profile of the store."""
    try:
        listing = memory.profiles(workspace=memory_workspace, cwd=str(Path(cwd or os.getcwd())))
    except memory.MemorySetupError as exc:
        raise ApiError(str(exc)) from exc
    own = (os.environ.get("MEM_PROFILE") or "").strip()
    listing["inherit"] = own or None
    return listing
