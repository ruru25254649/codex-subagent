"""A client for `codex app-server` over stdio (newline-delimited JSON-RPC).

One reader thread owns stdout. Responses are handed to the waiting request;
notifications and server-to-client requests go to `incoming` for the owner's
loop. stdin is closed on shutdown, which is how the server is told to exit.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
from collections import deque
from pathlib import Path

# High-volume streams a subagent host never shows; opting out keeps the pipe quiet.
QUIET_NOTIFICATIONS = [
    "item/agentMessage/delta",
    "item/reasoning/textDelta",
    "item/reasoning/summaryTextDelta",
    "item/reasoning/summaryPartAdded",
    "item/commandExecution/outputDelta",
    "item/fileChange/outputDelta",
    "item/plan/delta",
    "account/rateLimits/updated",
    "mcpServer/startupStatus/updated",
]


class AppServerError(Exception):
    """The server refused a request, timed out or went away."""


def codex_executable() -> str:
    """The real Codex binary. Shell aliases and wrappers are not visible here on purpose."""
    explicit = os.environ.get("CODEX_SUBAGENT_CODEX_BIN")
    if explicit:
        return explicit
    found = shutil.which("codex")
    if found:
        return found
    for candidate in (Path.home() / ".local/bin/codex", Path("/usr/local/bin/codex")):
        if candidate.exists():
            return str(candidate)
    raise AppServerError("cannot find the codex executable; set CODEX_SUBAGENT_CODEX_BIN")


class AppServer:
    def __init__(self, *, env: dict[str, str], cwd: str, executable: str | None = None):
        self.executable = executable or codex_executable()
        try:
            self.process = subprocess.Popen(
                [self.executable, "app-server", "--listen", "stdio://"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=cwd, env=env,
            )
        except OSError as exc:
            raise AppServerError(f"cannot start {self.executable} app-server: {exc}") from exc
        self.incoming: queue.Queue[dict[str, object]] = queue.Queue()
        self.stderr_tail: deque[str] = deque(maxlen=40)
        self._responses: dict[int, queue.Queue[dict[str, object]]] = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()  # Separate: the reader must never wait on a blocked write.
        self._next_id = 0
        self.closed = threading.Event()
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    # -- transport -------------------------------------------------------------

    def _read_stdout(self) -> None:
        assert self.process.stdout is not None
        for raw in self.process.stdout:
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            if "method" not in message and "id" in message:
                with self._lock:
                    waiter = self._responses.pop(message["id"], None)
                if waiter is not None:
                    waiter.put(message)
                continue
            self.incoming.put(message)
        self.closed.set()
        with self._lock:
            waiters, self._responses = list(self._responses.values()), {}
        for waiter in waiters:
            waiter.put({"error": {"code": -1, "message": "app-server closed its output"}})

    def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        for raw in self.process.stderr:
            self.stderr_tail.append(raw.decode("utf-8", "replace").rstrip())

    def _send(self, message: dict[str, object]) -> None:
        assert self.process.stdin is not None
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            with self._write_lock:
                self.process.stdin.write(data)
                self.process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise AppServerError(f"app-server is gone: {exc}") from exc

    def request(self, method: str, params: dict[str, object] | None = None, *, timeout: float = 60) -> dict:
        waiter: queue.Queue[dict[str, object]] = queue.Queue(maxsize=1)
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            self._responses[request_id] = waiter
        self._send({"id": request_id, "method": method, "params": params or {}})
        try:
            response = waiter.get(timeout=timeout)
        except queue.Empty:
            with self._lock:
                self._responses.pop(request_id, None)
            raise AppServerError(f"{method} got no answer in {timeout:.0f}s") from None
        error = response.get("error")
        if error is not None:
            message = error.get("message") if isinstance(error, dict) else error
            raise AppServerError(f"{method} failed: {message}")
        result = response.get("result")
        return result if isinstance(result, dict) else {}

    def notify(self, method: str, params: dict[str, object] | None = None) -> None:
        message: dict[str, object] = {"method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def respond(self, request_id: object, result: dict[str, object]) -> None:
        self._send({"id": request_id, "result": result})

    def respond_error(self, request_id: object, message: str, code: int = -32601) -> None:
        self._send({"id": request_id, "error": {"code": code, "message": message}})

    # -- lifecycle ---------------------------------------------------------------

    def initialize(self, client_name: str = "codex-subagent", version: str = "0") -> dict:
        result = self.request("initialize", {
            "clientInfo": {"name": client_name, "title": "Codex Subagent", "version": version},
            "capabilities": {"experimentalApi": True, "optOutNotificationMethods": QUIET_NOTIFICATIONS},
        }, timeout=45)
        self.notify("initialized")
        return result

    def models(self) -> list[dict[str, object]]:
        found: list[dict[str, object]] = []
        cursor: str | None = None
        for _ in range(20):
            params: dict[str, object] = {"includeHidden": True}
            if cursor:
                params["cursor"] = cursor
            page = self.request("model/list", params, timeout=45)
            found.extend(item for item in page.get("data") or [] if isinstance(item, dict))
            cursor = page.get("nextCursor") if isinstance(page.get("nextCursor"), str) else None
            if not cursor:
                break
        return found

    @property
    def alive(self) -> bool:
        return self.process.poll() is None and not self.closed.is_set()

    def stderr_text(self) -> str:
        return "\n".join(self.stderr_tail)

    def close(self) -> None:
        try:
            if self.process.stdin is not None:
                self.process.stdin.close()
        except OSError:
            pass
        for wait, action in ((8, self.process.terminate), (4, self.process.kill), (2, None)):
            try:
                self.process.wait(timeout=wait)
                return
            except subprocess.TimeoutExpired:
                if action is not None:
                    try:
                        action()
                    except OSError:
                        return
