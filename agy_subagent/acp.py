"""A client for `agy acp`, Antigravity's Agent Client Protocol server (stdio, newline-delimited JSON-RPC 2.0).

One reader thread owns stdout. A blocking `request` gets its response handed back directly; a
`start`ed request (a prompt turn, which runs for minutes) has its response put on `incoming`
as `{"response": id, ...}`, next to the agent's notifications and its requests to the client,
for the owner's loop. stdin is closed on shutdown, which is how the server is told to exit.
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

PROTOCOL_VERSION = 1


class AcpError(Exception):
    """The agent refused a request, timed out or went away."""


def agy_executable() -> str:
    """The real agy binary. Shell aliases and wrappers are not visible here on purpose."""
    explicit = os.environ.get("AGY_SUBAGENT_AGY_BIN")
    if explicit:
        return explicit
    found = shutil.which("agy")
    if found:
        return found
    for candidate in (Path.home() / ".local/bin/agy", Path("/usr/local/bin/agy")):
        if candidate.exists():
            return str(candidate)
    raise AcpError("cannot find the agy executable; set AGY_SUBAGENT_AGY_BIN")


def error_text(error: object) -> str:
    if isinstance(error, dict):
        message = str(error.get("message") or error.get("code") or "error")
        data = error.get("data")
        return f"{message}: {data}" if isinstance(data, str) and data else message
    return str(error)


class Acp:
    def __init__(self, *, env: dict[str, str], cwd: str, executable: str | None = None, args: tuple[str, ...] = ()):
        self.executable = executable or agy_executable()
        try:
            self.process = subprocess.Popen(
                [self.executable, "acp", *args],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=env,
            )
        except OSError as exc:
            raise AcpError(f"cannot start {self.executable} acp: {exc}") from exc
        self.incoming: queue.Queue[dict[str, object]] = queue.Queue()
        self.stderr_tail: deque[str] = deque(maxlen=40)
        self._waiters: dict[int, queue.Queue[dict[str, object]]] = {}
        self._started: set[int] = set()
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
                    waiter = self._waiters.pop(message["id"], None)
                    started = message["id"] in self._started
                    self._started.discard(message["id"])
                if waiter is not None:
                    waiter.put(message)
                elif started:
                    self.incoming.put({"response": message["id"], "result": message.get("result"),
                                       "error": message.get("error")})
                continue
            self.incoming.put(message)
        self.closed.set()
        with self._lock:
            waiters, self._waiters = list(self._waiters.values()), {}
            started, self._started = sorted(self._started), set()
        for waiter in waiters:
            waiter.put({"error": {"code": -1, "message": "agy acp closed its output"}})
        for request_id in started:
            self.incoming.put({"response": request_id, "result": None, "closed": True,
                               "error": {"code": -1, "message": "agy acp closed its output"}})

    def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        for raw in self.process.stderr:
            self.stderr_tail.append(raw.decode("utf-8", "replace").rstrip())

    def _send(self, message: dict[str, object]) -> None:
        assert self.process.stdin is not None
        data = (json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            with self._write_lock:
                self.process.stdin.write(data)
                self.process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise AcpError(f"agy acp is gone: {exc}") from exc

    def _new_id(self) -> int:
        with self._lock:
            self._next_id += 1
            return self._next_id

    def request(self, method: str, params: dict[str, object] | None = None, *, timeout: float = 60) -> dict:
        waiter: queue.Queue[dict[str, object]] = queue.Queue(maxsize=1)
        request_id = self._new_id()
        with self._lock:
            self._waiters[request_id] = waiter
        self._send({"id": request_id, "method": method, "params": params or {}})
        try:
            response = waiter.get(timeout=timeout)
        except queue.Empty:
            with self._lock:
                self._waiters.pop(request_id, None)
            raise AcpError(f"{method} got no answer in {timeout:.0f}s") from None
        if response.get("error") is not None:
            raise AcpError(f"{method} failed: {error_text(response['error'])}")
        result = response.get("result")
        return result if isinstance(result, dict) else {}

    def start(self, method: str, params: dict[str, object]) -> int:
        """Send a long request; its response arrives on `incoming` as `{"response": id, ...}`."""
        request_id = self._new_id()
        with self._lock:
            self._started.add(request_id)
        self._send({"id": request_id, "method": method, "params": params})
        return request_id

    def notify(self, method: str, params: dict[str, object]) -> None:
        self._send({"method": method, "params": params})

    def respond(self, request_id: object, result: dict[str, object]) -> None:
        self._send({"id": request_id, "result": result})

    def respond_error(self, request_id: object, message: str, code: int = -32601) -> None:
        self._send({"id": request_id, "error": {"code": code, "message": message}})

    # -- lifecycle ---------------------------------------------------------------

    def initialize(self, version: str = "0") -> dict:
        # No file system or terminal capability: agy keeps using its own tools and permission settings.
        return self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "agy-subagent", "title": "agy subagent", "version": version},
        }, timeout=60)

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
