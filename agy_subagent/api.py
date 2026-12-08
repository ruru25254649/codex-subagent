"""The common interface: every operation a host can ask for.

The CLI (Claude Code) and the MCP server (Codex) are thin bindings of these functions. Each takes
plain values and returns a JSON-serialisable dict; failures raise `ApiError` with a message meant
for the calling agent.
"""
from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import memory
from .acp import AcpError, agy_executable
from .store import ACTIVE_STATUSES, JOB_PREFIX, Job, StoreError, all_jobs, jobs_of, prune, state_root
from .worker import DEFAULT_MODE, EFFORTS, LEVEL_ORDER, split_model

MODES = ("default", "accept-edits", "auto", "plan")
PACKAGE_ROOT = Path(__file__).resolve().parent.parent


class ApiError(Exception):
    pass


# -- who is asking -------------------------------------------------------------


def detect_parent() -> tuple[str | None, str | None]:
    """The calling agent's identity, from what its host exports to commands it runs."""
    for name, host in (
        ("AGY_SUBAGENT_PARENT", os.environ.get("AGY_SUBAGENT_HOST")),
        ("CLAUDE_CODE_SESSION_ID", "claude"),
        ("CODEX_THREAD_ID", "codex"),
    ):
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip(), host
    return None, None


_JOB_ID = re.compile(JOB_PREFIX + r"[0-9a-f]{8}")


def resolve(reference: object, among: list[str] | None = None) -> str:
    """A job ID from a job ID or a job name.

    A name is looked up among the caller's own jobs (`among`, else the jobs of the detected
    parent, else every job); when several share it the newest wins.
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
    if not matches and among is None:
        # Not among the caller's jobs: a name that only one job anywhere has is still clear.
        for job in all_jobs():
            try:
                record = job.read()
            except StoreError:
                continue
            if record.get("name") == text:
                matches.append((str(record.get("created") or ""), job.id))
        if len(matches) > 1:
            raise ApiError(f"several jobs are named {text}: " + ", ".join(job for _, job in sorted(matches))
                           + ". Use a job ID.")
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


# -- views -----------------------------------------------------------------------


def _view(job: Job, record: dict | None = None) -> dict[str, object]:
    record = record or job.read()
    spec = record.get("spec") or {}
    view: dict[str, object] = {
        "job": job.id,
        "name": record.get("name"),
        "status": job.effective_status(record),
        "parent": record.get("parent"),
        "cwd": spec.get("cwd"),
        "session": record.get("session"),
        "turns": record.get("turns") or 0,
        "memory": (record.get("memory_view") or {}).get("profile") or spec.get("memory_choice"),
        "created": record.get("created"),
        "updated": record.get("updated"),
    }
    for key in ("title", "effective", "usage", "last", "error"):
        if record.get(key):
            view[key] = record[key]
    view["undelivered_pushes"] = len(job.pending_pushes())
    return view


def describe_event(event: dict) -> str:
    """One event as the parent agent reads it."""
    kind = event.get("type")
    if kind == "notify":
        label = {"question": "asks", "finding": "reports a finding", "progress": "reports progress"}.get(
            str(event.get("kind")), "says")
        return f"{label}: {event.get('message')}"
    if kind == "turn_completed":
        usage = event.get("usage") or {}
        size = ""
        if usage.get("context_tokens") and usage.get("context_window"):
            size = f", context {usage['context_tokens']}/{usage['context_window']} tokens"
        head = f"finished turn {event.get('turn')} ({event.get('status')}{size})"
        if event.get("error"):
            head += f" with error: {event['error']}"
        text = str(event.get("final") or "").strip() or "(no final message)"
        if event.get("truncated"):
            text += f"\n[truncated; full text in {event.get('final_path')}]"
        return f"{head}. Final answer:\n{text}"
    if kind == "approval_request":
        return (
            f"needs a decision (request {event.get('request')}): {event.get('summary')}. "
            "Answer with the `answer` operation: accept, acceptForSession or decline."
        )
    if kind == "failed":
        return f"failed: {event.get('error')}"
    if kind == "rejected":
        return f"did not take your message ({event.get('error')}); it is still available for another one"
    if kind == "memory_missing":
        return f"warning: {event.get('message')}"
    if kind == "message":
        return f"says: {event.get('text')}"
    if kind == "tool":
        return f"runs {event.get('kind') or 'tool'}: {event.get('title')}"
    return f"{kind}: " + ", ".join(f"{k}={v}" for k, v in event.items() if k not in ("seq", "at", "type", "push"))


def render_pushes(pushes: list[dict]) -> str:
    """Pushed events of one or more jobs as one message for the parent."""
    lines = []
    for push in pushes:
        name = f" \"{push['name']}\"" if push.get("name") else ""
        lines.append(f"- agy subagent {push['job']}{name} {describe_event(push['event'])}")
    return "\n".join(lines)


# -- starting and talking --------------------------------------------------------


def _spawn(job: Job) -> None:
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(PACKAGE_ROOT) + os.pathsep + environment.get("PYTHONPATH", "")
    job.update(status="starting", spawned=time.time(), error=None)
    log = open(job.dir / "worker.log", "ab", opener=lambda p, f: os.open(p, f, 0o600))
    try:
        subprocess.Popen(
            [sys.executable, "-m", "agy_subagent.worker", job.id],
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
    prompt: str, *, memory_choice: str | None, cwd: str | None = None, model: str | None = None,
    effort: str | None = None, mode: str | None = None, memory_workspace: str | None = None,
    memory_mode: str | None = None, approvals: str = "decline", instructions: str | None = None,
    name: str | None = None, parent: str | None = None, host: str | None = None, linger: float = 300,
    turn_timeout: float = 0, push_commentary: bool = False, ready_timeout: float = 60,
) -> dict[str, object]:
    """Start an agy subagent on a task. Returns at once; the work continues in the background."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ApiError("prompt is empty")
    directory = Path(cwd or os.getcwd()).expanduser()
    if not directory.is_dir():
        raise ApiError(f"cwd is not a directory: {directory}")
    try:
        agy_bin = agy_executable()
    except AcpError as exc:
        raise ApiError(str(exc)) from exc
    if effort and effort not in EFFORTS:
        raise ApiError(f"effort must be one of {', '.join(EFFORTS)}")
    mode = mode or DEFAULT_MODE
    if mode not in MODES:
        raise ApiError(f"mode must be one of {', '.join(MODES)}")
    if approvals not in ("decline", "ask"):
        raise ApiError("approvals must be `decline` or `ask`")
    if memory_mode and memory_mode not in ("mainline", "readonly"):
        raise ApiError("memory_mode must be `mainline` or `readonly`")
    try:
        selection = memory.resolve(memory_choice, workspace=memory_workspace, mode=memory_mode,
                                   cwd=str(directory.resolve()))
    except memory.MemorySetupError as exc:
        raise ApiError(str(exc)) from exc
    if parent is None:
        parent, detected = detect_parent()
        host = host or detected
    spec = {
        "cwd": str(directory.resolve()), "agy_bin": agy_bin, "model": model, "effort": effort, "mode": mode,
        "memory_choice": str(memory_choice).strip(), "memory": selection, "approvals": approvals,
        "instructions": instructions, "linger": float(linger), "turn_timeout": float(turn_timeout),
        "push_commentary": bool(push_commentary),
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
        view["note"] = "still starting (memory preparation or agy startup); its updates will follow"
    return view


def send(job_id: str, prompt: str, *, queue: bool = False, model: str | None = None,
         effort: str | None = None, ready_timeout: float = 60) -> dict[str, object]:
    """Send the subagent another message: it joins a running turn, or starts the next one."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ApiError("prompt is empty")
    if effort and effort not in EFFORTS:
        raise ApiError(f"effort must be one of {', '.join(EFFORTS)}")
    job = _job(job_id)
    record = job.read()
    status = job.effective_status(record)
    if status not in ACTIVE_STATUSES and not record.get("session"):
        raise ApiError(f"job {job.id} has no agy session to continue ({status}: {record.get('error')})")
    _check_settings(record, model, effort)
    job.enqueue("turn", prompt=prompt, queue=bool(queue), model=model, effort=effort)
    if status == "running":
        delivery = "queued after the running turn" if queue else "added to the running turn"
    else:
        delivery = "started a new turn"
    # A worker may be leaving (idle too long) just as the message arrives: make sure one takes it.
    deadline = time.monotonic() + 25  # A leaving worker holds its lock until agy has shut down.
    while job.has_commands() and time.monotonic() < deadline:
        if not job.worker_alive():
            job.append_event("respawned", previous=status)
            _spawn(job)
            record = _await_ready(job, ready_timeout)
            if job.effective_status(record) == "failed":
                raise ApiError(f"job {job.id} could not resume: {record.get('error')}")
            delivery = "resumed the agy session; the message starts a new turn"
            break
        time.sleep(0.1)
    view = _view(job)
    view["delivery"] = delivery
    return view


def _check_settings(record: dict, model: str | None, effort: str | None) -> None:
    """Refuse a model or thinking level the job's agy session does not offer, before it is queued."""
    offered = record.get("offered") if isinstance(record.get("offered"), dict) else {}
    models = offered.get("model") or []
    if model:
        base, implied = split_model(model, models)
        if models and base not in models:
            raise ApiError(f"model {model!r} is not offered by agy. Available: {', '.join(models)}")
        effort = effort or implied
        if base != (record.get("effective") or {}).get("model"):
            return  # Another model's levels are checked when the worker switches to it.
    levels = offered.get("effort") or []
    if effort and levels and effort not in levels:
        current = (record.get("effective") or {}).get("model")
        raise ApiError(f"thinking level {effort!r} is not offered for model {current}. Available: {', '.join(levels)}")
    if effort and not levels and offered:
        raise ApiError(f"model {(record.get('effective') or {}).get('model')} takes no thinking level")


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
    """End the job's worker now. The agy conversation remains and `send` can resume it."""
    return _control(job_id, "stop")


def compact(job_id: str) -> dict[str, object]:
    """Ask agy to compact the idle job's context now (`/compact`)."""
    return _control(job_id, "compact")


def answer(job_id: str, request: str, decision: str = "decline") -> dict[str, object]:
    """Answer a permission request the subagent pushed (jobs started with approvals=ask)."""
    if decision not in ("accept", "acceptForSession", "decline", "cancel"):
        raise ApiError("decision must be accept, acceptForSession, decline or cancel")
    return _control(job_id, "answer", request=request, decision=decision)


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

    Each pushed event is returned once, here or through a host hook, whichever asks first.
    `timeout` 0 waits without limit.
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
    """The job's journal after event number `after`: messages, tool calls, status changes."""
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


def models() -> dict[str, object]:
    """Models agy offers, grouped with the thinking levels each one takes (`agy models`)."""
    try:
        agy_bin = agy_executable()
        done = subprocess.run([agy_bin, "models"], capture_output=True, text=True, timeout=120)
    except (AcpError, OSError, subprocess.TimeoutExpired) as exc:
        raise ApiError(f"cannot list agy models: {exc}") from exc
    grouped: dict[str, dict] = {}
    for line in done.stdout.splitlines():
        model_id, _, display = line.partition("\t")
        model_id = model_id.strip()
        if not model_id or " " in model_id:
            continue
        base, effort = model_id, None
        for level in LEVEL_ORDER:
            if model_id.endswith("-" + level):
                base, effort = model_id[: -len(level) - 1], level
                break
        entry = grouped.setdefault(base, {"model": base, "name": display.split(" (")[0].strip(), "efforts": []})
        if effort:
            entry["efforts"].append(effort)
        else:
            entry["name"] = display.strip() or base  # `Orchestrator (Neon)`: no level, the whole name.
    if not grouped:
        raise ApiError(f"`agy models` listed nothing: {(done.stderr or done.stdout).strip()[-400:]}")
    rank = {level: index for index, level in enumerate(LEVEL_ORDER)}
    for entry in grouped.values():
        entry["efforts"].sort(key=lambda level: rank.get(level, len(rank)))
    return {"models": list(grouped.values())}


def memory_profiles(*, cwd: str | None = None, memory_workspace: str | None = None) -> dict[str, object]:
    """The memory a subagent can be given here: `inherit` (yours), `none`, or a profile of the store."""
    try:
        listing = memory.profiles(workspace=memory_workspace, cwd=str(Path(cwd or os.getcwd())))
    except memory.MemorySetupError as exc:
        raise ApiError(str(exc)) from exc
    own = (os.environ.get("MEM_PROFILE") or "").strip()
    listing["inherit"] = own or None
    return listing
