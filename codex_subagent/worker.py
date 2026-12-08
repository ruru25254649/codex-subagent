"""The process behind one job: it owns one `codex app-server` and one thread.

A worker is started detached by `api.start` (or by `api.send` for a job whose
worker already left). It takes requests from the job's command directory,
drives turns, answers the server's own requests, and writes everything that
happens to the job's journal. Events marked `push` are the ones the parent
agent is told about without asking.

There is deliberately no shared broker: a worker serves exactly one job, exits
after the job has been idle for its linger time, and leaves a resumable Codex
thread behind. Nothing has to be cleaned up when a host session ends.
"""
from __future__ import annotations

import os
import queue
import secrets
import signal
import sys
import time
import traceback
from pathlib import Path

from . import __version__, memory
from .appserver import AppServer, AppServerError
from .store import Job, StoreError

FINAL_PUSH_LIMIT = 12000
NOTIFY_LIMIT = 4000
# The parent's own session, sandbox and messaging variables; a subagent (or a subagent of its own,
# started from its shell) must not take them for its own.
PARENT_PREFIXES = ("CLAUDE_CODE_", "CLAUDECODE", "CODEX_THREAD", "CODEX_SESSION", "CODEX_SANDBOX", "ANTIGRAVITY_")
PARENT_VARIABLES = ("CODEX_SUBAGENT_PARENT", "CODEX_SUBAGENT_HOST", "AGY_SUBAGENT_PARENT", "AGY_SUBAGENT_HOST")

NOTIFY_TOOL = {
    "type": "function",
    "name": "notify_parent",
    "description": (
        "Send a message to the parent agent that delegated this task, without ending your turn. "
        "Use it for a milestone the parent is waiting on, a finding it should act on now, or a "
        "question that blocks you. Do not use it for the final answer: that is delivered "
        "automatically when your turn ends."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "message": {"type": "string", "description": "What the parent needs to know, self-contained."},
            "kind": {
                "type": "string",
                "enum": ["progress", "finding", "question"],
                "description": "`question` when you need an answer to continue.",
            },
        },
        "required": ["message"],
        "additionalProperties": False,
    },
}

SUBAGENT_NOTE = """# You are a subagent

Another AI agent (the parent) delegated this task to you and reads what you report. No human is
watching this thread; every user message comes from the parent.

- The final answer of each turn is delivered to the parent automatically. Make it complete and
  self-contained: the parent sees nothing else from the turn, not your commands or their output.
- `notify_parent` sends the parent a message before the turn ends. Use it for a milestone it is
  waiting on, a finding it should act on now, or a question that blocks you. It does not end your
  turn. A reply, if one comes, arrives as a new user message while you keep working.
"""


class Stop(Exception):
    """Leave the main loop with a final status."""

    def __init__(self, status: str, error: str | None = None):
        super().__init__(error or status)
        self.status = status
        self.error = error


def _clip(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


class Worker:
    def __init__(self, job: Job):
        self.job = job
        self.record = job.read()
        self.spec: dict = dict(self.record.get("spec") or {})
        self.server: AppServer | None = None
        self.thread: str | None = self.record.get("thread") if isinstance(self.record.get("thread"), str) else None
        self.turn: str | None = None
        self.turn_number = int(self.record.get("turns") or 0)
        self.turn_started = 0.0
        self.final_text = ""
        self.last_text = ""
        self.usage: dict[str, object] = dict(self.record.get("usage") or {})
        self.queue: list[dict] = []
        self.pending: dict[str, dict] = {}
        self.pending_counter = 0
        self.idle_since = time.monotonic()
        self.stop_requested: str | None = None
        self.interrupting = False
        self.compacted_in_turn = False
        self.memory_checked = bool(self.record.get("memory_checked"))

    # -- startup -----------------------------------------------------------------

    def environment(self) -> dict[str, str]:
        environment = {
            key: value for key, value in memory.child_environment(dict(os.environ)).items()
            if not key.startswith(PARENT_PREFIXES) and key not in PARENT_VARIABLES
        }
        environment["CODEX_HOME"] = str(self.spec["home"])
        selection = self.spec.get("memory")
        if not isinstance(selection, dict):
            return environment
        self.job.append_event("memory_preparing", profile=selection.get("profile"))
        prepared = memory.prepare(selection, cwd=self.spec["cwd"], owner_pid=os.getpid())
        environment.update(prepared["env"])
        environment["PATH"] = prepared["path_dir"] + os.pathsep + environment.get("PATH", "")
        environment["MEM_CODEX_HOOKS"] = "1"
        environment["MEM_OWNER_PID"] = str(os.getpid())
        environment["MEM_LAUNCH_NONCE"] = secrets.token_hex(16)
        if not self.thread:
            # A resumed thread keeps the profile it was bound to, as `mcodex resume` does.
            environment["MEM_EXPLICIT_PROFILE"] = "1"
        self.job.update(memory_view={k: prepared[k] for k in ("profile", "workspace", "mode", "store")})
        self.job.append_event(
            "memory_ready", profile=prepared["profile"], workspace=prepared["workspace"], mode=prepared["mode"],
            store=prepared["store"], counts=prepared["counts"],
        )
        return environment

    def check_hooks(self, home: Path) -> None:
        """Memory reaches Codex only through memory-framework's hooks, trusted in the selected home."""
        assert self.server is not None
        try:
            listed = self.server.request("hooks/list", {"cwds": [self.spec["cwd"]]}, timeout=30)
        except AppServerError as exc:
            self.job.append_event("warning", message=f"hook list unavailable, memory hooks not checked: {exc}")
            return
        data = listed.get("data") if isinstance(listed.get("data"), list) else []
        hooks = data[0].get("hooks") if data and isinstance(data[0], dict) else []
        problem = memory.hooks_problem([h for h in hooks or [] if isinstance(h, dict)], home)
        if problem:
            raise Stop("failed", problem)

    def start_server(self) -> None:
        spec = self.spec
        home = Path(spec["home"])
        instructions: list[str] = []
        self.server = AppServer(env=self.environment(), cwd=spec["cwd"], executable=spec["codex_bin"])
        initialized = self.server.initialize(version=__version__)
        actual_home = initialized.get("codexHome")
        if isinstance(actual_home, str) and Path(actual_home).resolve() != home.resolve():
            raise Stop("failed", f"Codex started in home {actual_home}, not the selected {home}")
        selection = spec.get("memory")
        if isinstance(selection, dict):
            self.check_hooks(home)

        model = spec.get("model")
        if model and spec.get("validate_model", True):
            self.check_model(str(model), spec.get("effort"))

        # `developerInstructions` replaces the home's own value, so carry that one along.
        try:
            config = self.server.request("config/read", {"cwd": spec["cwd"]}, timeout=30).get("config") or {}
        except AppServerError:
            config = {}
        own = config.get("developer_instructions") if isinstance(config, dict) else None
        if isinstance(own, str) and own.strip():
            instructions.insert(0, own.strip())
        if spec.get("developer_instructions"):
            instructions.append(str(spec["developer_instructions"]).strip())
        instructions.append(SUBAGENT_NOTE.strip())

        overrides: dict[str, object] = dict(spec.get("config") or {})
        if spec.get("compact_limit"):
            overrides["model_auto_compact_token_limit"] = int(spec["compact_limit"])
        if spec.get("effort"):
            overrides["model_reasoning_effort"] = spec["effort"]
        if isinstance(selection, dict):
            # Its own `spawn_agent` subagents choose their memory the same way (memory-framework's hook
            # refuses a generic spawn without a `mem-*` role).
            overrides.update(memory.role_overrides(selection.get("profiles") or []))
        params: dict[str, object] = {
            "cwd": spec["cwd"],
            "developerInstructions": "\n\n---\n\n".join(instructions) + "\n",
        }
        if overrides:
            params["config"] = overrides
        for key, name in (("model", "model"), ("sandbox", "sandbox"), ("approval_policy", "approvalPolicy")):
            if spec.get(key):
                params[name] = spec[key]

        if self.thread:
            result = self.server.request("thread/resume", {"threadId": self.thread, **params}, timeout=120)
            kind = "resumed"
        else:
            result = self.server.request(
                "thread/start", {**params, "dynamicTools": [NOTIFY_TOOL]}, timeout=120,
            )
            kind = "started"
        thread = result.get("thread") if isinstance(result.get("thread"), dict) else {}
        self.thread = str(thread.get("id") or self.thread or "")
        if not self.thread:
            raise Stop("failed", "Codex did not return a thread ID")
        effective = {
            "model": result.get("model"),
            "effort": result.get("reasoningEffort"),
            "sandbox": result.get("sandbox"),
            "approval_policy": result.get("approvalPolicy"),
            "compact_limit": overrides.get("model_auto_compact_token_limit"),
        }
        # The first message is already queued; do not report a moment of idleness before it starts.
        status = "running" if self.job.has_commands() else "idle"
        rollout = thread.get("path") if isinstance(thread.get("path"), str) else self.record.get("rollout")
        self.job.update(status=status, thread=self.thread, rollout=rollout, effective=effective, pid=os.getpid(), error=None)
        self.job.append_event(kind, thread=self.thread, **{k: v for k, v in effective.items() if v is not None})

    def check_model(self, model: str, effort: object) -> None:
        assert self.server is not None
        try:
            models = self.server.models()
        except AppServerError as exc:
            self.job.append_event("warning", message=f"model list unavailable, {model} not checked: {exc}")
            return
        known = {str(item.get("model") or item.get("id")): item for item in models}
        entry = known.get(model)
        if entry is None:
            names = ", ".join(sorted(known)) or "none"
            raise Stop("failed", f"model {model!r} is not offered by this Codex home. Available: {names}")
        efforts = [
            str(option.get("reasoningEffort")) for option in entry.get("supportedReasoningEfforts") or []
            if isinstance(option, dict)
        ]
        if effort and efforts and str(effort) not in efforts:
            raise Stop("failed", f"model {model} does not support effort {effort!r}. Supported: {', '.join(efforts)}")

    # -- turns -------------------------------------------------------------------

    def begin_turn(self, command: dict) -> None:
        assert self.server is not None and self.thread
        params: dict[str, object] = {
            "threadId": self.thread,
            "input": [{"type": "text", "text": str(command.get("prompt") or "")}],
        }
        for key in ("model", "effort"):
            if command.get(key):
                params[key] = command[key]
        if isinstance(command.get("output_schema"), dict):
            params["outputSchema"] = command["output_schema"]
        self.final_text = self.last_text = ""
        self.compacted_in_turn = False
        self.interrupting = False
        result = self.server.request("turn/start", params, timeout=120)
        turn = result.get("turn") if isinstance(result.get("turn"), dict) else {}
        self.turn = str(turn.get("id") or "") or self.turn
        self.turn_number += 1
        self.turn_started = time.monotonic()
        self.job.update(status="running", turn=self.turn, turns=self.turn_number)
        self.job.append_event("turn_started", turn=self.turn_number)

    def steer(self, command: dict) -> None:
        assert self.server is not None and self.thread and self.turn
        try:
            self.server.request("turn/steer", {
                "threadId": self.thread, "expectedTurnId": self.turn,
                "input": [{"type": "text", "text": str(command.get("prompt") or "")}],
            }, timeout=60)
            self.job.append_event("steered", turn=self.turn_number)
        except AppServerError as exc:
            # The turn ended between the check and the request: run it as the next turn instead.
            self.job.append_event("warning", message=f"steer was not accepted, queued instead: {exc}")
            self.queue.append(command)

    def interrupt(self) -> None:
        if self.server is None or not self.turn or not self.thread or self.interrupting:
            return
        self.interrupting = True
        try:
            self.server.request("turn/interrupt", {"threadId": self.thread, "turnId": self.turn}, timeout=30)
        except AppServerError as exc:
            self.job.append_event("warning", message=f"interrupt failed: {exc}")

    def finish_turn(self, turn: dict) -> None:
        status = str(turn.get("status") or "completed")
        error = turn.get("error") if isinstance(turn.get("error"), dict) else None
        text = self.final_text or self.last_text
        path = self.job.dir / "turns" / f"{self.turn_number}.md"
        path.write_text(text, encoding="utf-8")
        os.chmod(path, 0o600)
        shown, clipped = _clip(text, FINAL_PUSH_LIMIT)
        last = {
            "turn": self.turn_number, "status": status, "final_path": str(path),
            "error": error.get("message") if error else None,
            "duration_s": round(time.monotonic() - self.turn_started, 1),
        }
        self.turn = None
        for key in list(self.pending):
            self.pending.pop(key)
        self.idle_since = time.monotonic()
        # A queued message starts on the next tick; the job is not idle in between.
        self.job.update(status="running" if self.queue else "idle", turn=None, last=last, usage=self.usage)
        self.job.append_event(
            "turn_completed", push=True, turn=self.turn_number, status=status, final=shown,
            truncated=clipped, final_path=str(path), error=last["error"], usage=self.usage,
            duration_s=last["duration_s"],
        )
        self.check_memory()

    def check_memory(self) -> None:
        """Once, after the first turn: did memory-framework's hook inject the profile? A silent failure is pushed."""
        selection = self.spec.get("memory")
        if self.memory_checked or not isinstance(selection, dict):
            return
        self.memory_checked = True
        self.job.update(memory_checked=True)
        record = self.job.read()
        profile = (record.get("memory_view") or {}).get("profile") or selection.get("profile")
        found = memory.transcript_has_profile(record.get("rollout"), str(profile))
        if found is None:
            return  # No rollout to read: nothing to check against.
        if found:
            self.job.append_event("memory_injected", profile=profile)
        else:
            self.job.append_event("memory_missing", push=True, profile=profile, message=(
                "Codex ran the turn without the workspace memory; check memory-framework's Codex hooks in "
                f"{self.spec['home']} (`mem install-hooks codex`) and that `mem` works"))

    # -- messages from Codex -------------------------------------------------------

    def handle(self, message: dict) -> None:
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if "id" in message:
            self.server_request(message["id"], method, params)
            return
        if method == "turn/started":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            if turn.get("id"):
                self.turn = str(turn["id"])
        elif method == "item/completed":
            self.item(params.get("item") if isinstance(params.get("item"), dict) else {})
        elif method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else {}
            total = usage.get("total") if isinstance(usage.get("total"), dict) else {}
            last = usage.get("last") if isinstance(usage.get("last"), dict) else {}
            self.usage = {
                "total_tokens": total.get("totalTokens"),
                "input_tokens": total.get("inputTokens"),
                "cached_input_tokens": total.get("cachedInputTokens"),
                "output_tokens": total.get("outputTokens"),
                "reasoning_tokens": total.get("reasoningOutputTokens"),
                "context_tokens": last.get("totalTokens"),
                "context_window": usage.get("modelContextWindow"),
            }
        elif method == "thread/compacted":
            self.compacted()
        elif method == "error":
            error = params.get("error") if isinstance(params.get("error"), dict) else {}
            self.job.append_event("error", message=error.get("message"), will_retry=bool(params.get("willRetry")))
        elif method == "turn/completed":
            self.finish_turn(params.get("turn") if isinstance(params.get("turn"), dict) else {})

    def compacted(self) -> None:
        if not self.compacted_in_turn:
            self.job.append_event("compacted", turn=self.turn_number, context_tokens=self.usage.get("context_tokens"))
        self.compacted_in_turn = True

    def item(self, item: dict) -> None:
        kind = item.get("type")
        if kind == "agentMessage":
            text = str(item.get("text") or "")
            if not text.strip():
                return
            phase = item.get("phase")
            self.last_text = text
            if phase == "final_answer":
                self.final_text = text
            shown, clipped = _clip(text, NOTIFY_LIMIT)
            self.job.append_event(
                "message", turn=self.turn_number, phase=phase, text=shown, truncated=clipped,
                push=bool(self.spec.get("push_commentary")) and phase != "final_answer",
            )
        elif kind == "commandExecution":
            command, _ = _clip(str(item.get("command") or ""), 400)
            self.job.append_event(
                "command", turn=self.turn_number, command=command,
                exit_code=item.get("exitCode"), status=item.get("status"),
            )
        elif kind == "fileChange":
            changes = item.get("changes") if isinstance(item.get("changes"), list) else []
            paths = [str(change.get("path")) for change in changes if isinstance(change, dict)][:50]
            self.job.append_event("file_change", turn=self.turn_number, paths=paths, status=item.get("status"))
        elif kind == "contextCompaction":
            self.compacted()

    def server_request(self, request_id: object, method: str, params: dict) -> None:
        assert self.server is not None
        if method == "item/tool/call":
            if params.get("tool") != NOTIFY_TOOL["name"]:
                self.server.respond(request_id, {
                    "contentItems": [{"type": "inputText", "text": f"unknown tool {params.get('tool')}"}],
                    "success": False,
                })
                return
            arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            text, clipped = _clip(str(arguments.get("message") or "").strip(), NOTIFY_LIMIT)
            kind = arguments.get("kind") if arguments.get("kind") in ("progress", "finding", "question") else "progress"
            if not text:
                self.server.respond(request_id, {
                    "contentItems": [{"type": "inputText", "text": "message is empty; nothing was sent"}],
                    "success": False,
                })
                return
            self.job.append_event("notify", push=True, turn=self.turn_number, kind=kind, message=text, truncated=clipped)
            reply = "Delivered to the parent agent."
            if kind == "question":
                reply += " Its answer arrives as a new user message; continue with what does not depend on it."
            self.server.respond(request_id, {"contentItems": [{"type": "inputText", "text": reply}], "success": True})
        elif method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            what = params.get("command") or params.get("reason") or method.split("/")[1]
            self.approval(request_id, method, f"{method.split('/')[1]}: {what}", {"decision": "decline"})
        elif method == "item/tool/requestUserInput":
            questions = params.get("questions") if isinstance(params.get("questions"), list) else []
            text = " / ".join(str(q.get("question")) for q in questions if isinstance(q, dict))
            self.approval(request_id, method, f"question: {text}", {"answers": {}}, questions=questions)
        elif method == "item/permissions/requestApproval":
            self.job.append_event("approval_declined", turn=self.turn_number, request=method)
            self.server.respond(request_id, {"permissions": {}, "scope": "turn"})
        elif method == "mcpServer/elicitation/request":
            self.server.respond(request_id, {"action": "decline"})
        elif method == "currentTime/read":
            self.server.respond(request_id, {"currentTimeAt": int(time.time())})
        elif method in ("execCommandApproval", "applyPatchApproval"):
            self.job.append_event("approval_declined", turn=self.turn_number, request=method)
            self.server.respond(request_id, {"decision": "denied"})
        else:
            self.server.respond_error(request_id, f"{method} is not supported by codex-subagent")

    def approval(self, request_id: object, method: str, summary: str, refusal: dict, **extra: object) -> None:
        """Ask the parent when the job allows it; otherwise refuse so the turn can continue."""
        assert self.server is not None
        summary, _ = _clip(summary, 1500)
        if self.spec.get("approvals") != "ask":
            self.job.append_event("approval_declined", turn=self.turn_number, request=summary)
            self.server.respond(request_id, refusal)
            return
        self.pending_counter += 1
        key = f"r{self.pending_counter}"
        self.pending[key] = {
            "rpc": request_id, "method": method, "refusal": refusal,
            "deadline": time.monotonic() + float(self.spec.get("approval_timeout") or 600), **extra,
        }
        self.job.append_event("approval_request", push=True, turn=self.turn_number, request=key, summary=summary)

    def answer(self, command: dict) -> None:
        assert self.server is not None
        key = str(command.get("request") or "")
        pending = self.pending.pop(key, None)
        if pending is None:
            self.job.append_event("warning", message=f"no open request {key!r} to answer")
            return
        if pending["method"] == "item/tool/requestUserInput":
            text = str(command.get("text") or command.get("decision") or "")
            answers = {
                str(question.get("id")): {"answers": [text]}
                for question in pending.get("questions") or [] if isinstance(question, dict)
            }
            self.server.respond(pending["rpc"], {"answers": answers})
        else:
            decision = command.get("decision")
            if decision not in ("accept", "acceptForSession", "decline", "cancel"):
                decision = "decline"
            self.server.respond(pending["rpc"], {"decision": decision})
        self.job.append_event("approval_answered", turn=self.turn_number, request=key, decision=command.get("decision"))

    # -- requests from callers -----------------------------------------------------

    def command(self, command: dict) -> None:
        kind = command.get("type")
        if kind == "turn":
            if self.turn is None:
                self.begin_turn(command)
            elif command.get("queue"):
                self.queue.append(command)
                self.job.append_event("queued", turn=self.turn_number)
            else:
                self.steer(command)
        elif kind == "interrupt":
            self.queue.clear()
            self.interrupt()
        elif kind == "answer":
            self.answer(command)
        elif kind == "compact":
            if self.server is not None and self.thread and self.turn is None:
                try:
                    self.server.request("thread/compact/start", {"threadId": self.thread}, timeout=60)
                except AppServerError as exc:
                    self.job.append_event("warning", message=f"compaction was not started: {exc}")
            else:
                self.job.append_event("warning", message="compaction needs an idle job")
        elif kind == "stop":
            self.stop_requested = "stopped"
            self.queue.clear()
            self.interrupt()

    def take_commands(self) -> None:
        if not self.job.has_commands():
            return
        provisional = self.turn is None
        if provisional:
            # Say "running" before the request files disappear, so no reader sees an idle job
            # between a message being taken and its turn being started.
            self.job.update(status="running")
        for command in self.job.take_commands():
            self.command(command)
        if provisional and self.turn is None and not self.queue:
            self.job.update(status="idle")

    def tick(self) -> None:
        now = time.monotonic()
        for key, pending in list(self.pending.items()):
            if now >= pending["deadline"]:
                self.pending.pop(key)
                assert self.server is not None
                self.server.respond(pending["rpc"], pending["refusal"])
                self.job.append_event("approval_declined", turn=self.turn_number, request=key, reason="no answer in time")
        if self.turn is not None:
            limit = float(self.spec.get("turn_timeout") or 0)
            if limit > 0 and now - self.turn_started > limit and not self.interrupting:
                self.job.append_event("warning", message=f"turn exceeded its {limit:.0f}s limit; interrupting")
                self.interrupt()
            return
        if self.stop_requested:
            raise Stop(self.stop_requested)
        if self.queue:
            self.begin_turn(self.queue.pop(0))
            return
        if now - self.idle_since > float(self.spec.get("linger") or 900) and not self.job.has_commands():
            raise Stop("detached")

    # -- main loop -----------------------------------------------------------------

    def run(self) -> None:
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stop_requested", "stopped") or self.interrupt())
        status, error = "failed", None
        try:
            self.start_server()
            assert self.server is not None
            self.idle_since = time.monotonic()
            while True:
                try:
                    self.handle(self.server.incoming.get(timeout=0.2))
                    continue  # Drain Codex first; commands and timers run when it is quiet.
                except queue.Empty:
                    pass
                if not self.server.alive:
                    raise Stop("failed", "codex app-server exited: " + (self.server.stderr_text()[-1500:] or "no output"))
                self.take_commands()
                self.tick()
        except Stop as stop:
            status, error = stop.status, stop.error
        except (AppServerError, memory.MemorySetupError, StoreError) as exc:
            error = str(exc)
        except Exception as exc:  # The job record must say what happened, whatever it was.
            error = f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
        finally:
            if self.server is not None:
                self.server.close()
            was_running = self.turn is not None
            self.job.update(status=status, turn=None, error=error, usage=self.usage, pid=None)
            if status == "failed":
                self.job.append_event("failed", push=True, error=error, during_turn=was_running)
            elif status == "stopped":
                self.job.append_event("stopped")
            else:
                self.job.append_event("detached")


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    job = Job(arguments[0])
    os.umask(0o077)
    with job.worker_lock() as held:
        if not held:
            return 0  # Another worker already serves this job.
        Worker(job).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
