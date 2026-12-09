"""Command-line binding of the common interface, for every kind of subagent.

Every command prints text an agent can read directly; `--json` prints the operation's result
object instead. Exit status: 0 done, 1 the request failed, 2 bad arguments, 3 `wait` ended at its
timeout with jobs still working.

A kind subclasses `Cli` with its name, its `start` options and the commands only it has.
"""
from __future__ import annotations

import argparse
import json
import sys
from types import ModuleType

from . import fmt
from .api import DECISIONS, ApiError, meta_pairs
from .hostpush import HOSTS


class Cli:
    PROG = ""            # e.g. codex-subagent
    DESCRIPTION = ""
    TITLE = ""           # e.g. Codex
    CONVERSATION = ""    # e.g. thread
    JOINS = "joins"      # what `send` does to a running turn
    LINGER = 300.0
    LINGER_HELP = ""

    def __init__(self, api: ModuleType, hostpush: ModuleType, version: str):
        self.api = api
        self.hostpush = hostpush
        self.version = version

    # -- what only a kind has ----------------------------------------------------------

    def add_start_options(self, start: argparse.ArgumentParser) -> None:
        """Options of `start` that only this kind has (model, effort, ...)."""

    def start_options(self, arguments: argparse.Namespace) -> dict:
        """Keyword arguments for the kind's `api.start` from those options."""
        return {}

    def add_send_options(self, send: argparse.ArgumentParser) -> None:
        send.add_argument("--model", help="switch the job to this model from this message on")
        send.add_argument("--effort", help="switch the effort from this message on")

    def add_commands(self, command) -> None:
        """Commands only this kind has (`models`, ...)."""

    def run_command(self, name: str, arguments: argparse.Namespace) -> bool:
        """Run one of those commands; False when `name` is not one of them."""
        return False

    def serve_mcp(self, arguments: argparse.Namespace) -> int:
        raise NotImplementedError

    # -- the parser -------------------------------------------------------------------------

    def parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(prog=self.PROG, description=self.DESCRIPTION)
        parser.add_argument("--version", action="version", version=self.version)
        commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

        def command(name: str, help_text: str) -> argparse.ArgumentParser:
            sub = commands.add_parser(name, help=help_text, description=help_text)
            sub.add_argument("--json", action="store_true", help="print the result object")
            return sub

        start = command("start", "start a subagent on a task; returns immediately")
        start.add_argument("prompt", nargs="?", help="the task; read from stdin when omitted or `-`")
        start.add_argument("--memory", required=True, metavar="PROFILE",
                           help="the subagent's workspace memory: inherit (yours), none, or a profile (see memory-profiles)")
        start.add_argument("--memory-workspace", help="directory whose memory store to use (default: yours, else found from cwd)")
        start.add_argument("--memory-mode", choices=("mainline", "readonly"), help="default: yours, else mainline")
        self.add_start_options(start)
        start.add_argument("--cwd", help="working directory of the subagent (default: here)")
        start.add_argument("--approvals", choices=("decline", "ask"), default="decline",
                           help=f"when {self.TITLE} asks for approval: decline, or ask the parent")
        start.add_argument("--instructions", help="extra instructions for the subagent")
        start.add_argument("--name", help="a label shown with the job; usable in place of its ID")
        start.add_argument("--parent", help="ID of the agent to push to (default: detected from the host)")
        start.add_argument("--meta", action="append", default=[], metavar="KEY=VALUE",
                           help="your own label for the job, kept and shown as given; may repeat")
        start.add_argument("--linger", type=float, default=self.LINGER, help=self.LINGER_HELP)
        start.add_argument("--turn-timeout", type=float, default=0, help="interrupt a turn after this many seconds")
        start.add_argument("--push-commentary", action="store_true", help="also push the subagent's interim messages")
        start.add_argument("--wait", action="store_true", help="then wait like `wait`, printing what is pushed")
        start.add_argument("--timeout", type=float, default=0, help="with --wait: give up after this many seconds")

        send = command("send", f"send a job another message: {self.JOINS} a running turn, else starts a new one")
        send.add_argument("job")
        send.add_argument("prompt", nargs="?", help="read from stdin when omitted or `-`")
        send.add_argument("--queue", action="store_true", help="run after the current turn instead")
        self.add_send_options(send)

        wait = command("wait", "block until a subagent pushes something or stops working")
        wait.add_argument("job", nargs="?", help="default: every job of this parent")
        wait.add_argument("--parent")
        wait.add_argument("--timeout", type=float, default=0, help="seconds; 0 waits without limit")
        wait.add_argument("--follow", action="store_true", help="keep printing pushes until no job is working")

        inbox = command("inbox", "print pushed updates not read yet, without waiting")
        inbox.add_argument("job", nargs="?")
        inbox.add_argument("--parent")
        inbox.add_argument("--peek", action="store_true", help="leave them unread")

        for name, help_text in (
            ("status", "show one job"), ("cancel", "interrupt the running turn"),
            ("stop", f"end the job's {self.TITLE} process; the {self.CONVERSATION} stays resumable"),
            ("compact", "compact an idle job's context now"),
        ):
            command(name, help_text).add_argument("job")

        result = command("result", "print the full final answer of a turn")
        result.add_argument("job")
        result.add_argument("--turn", type=int)

        events = command("events", "print the job's journal")
        events.add_argument("job")
        events.add_argument("--after", type=int, default=0)
        events.add_argument("--limit", type=int, default=200)

        answer = command("answer", "answer an approval request or question a job pushed")
        answer.add_argument("job")
        answer.add_argument("request")
        answer.add_argument("decision", nargs="?", default="decline", help=", ".join(DECISIONS))
        answer.add_argument("--text", help="the answer, when the request is a question")

        listing = command("list", "list this parent's jobs")
        listing.add_argument("--parent")
        listing.add_argument("--all", action="store_true", help="jobs of every parent")

        profiles = command("memory-profiles", "list the memory a subagent can be given here")
        profiles.add_argument("--cwd")
        profiles.add_argument("--memory-workspace")

        self.add_commands(command)

        adopt = command("adopt", "bind a job to the parent agent that started it")
        adopt.add_argument("job")
        adopt.add_argument("parent")
        adopt.add_argument("--host")

        hook = commands.add_parser("hook", help="host hook entry point (used by the plugins)")
        hook.add_argument("host", choices=HOSTS)
        hook.add_argument("event")
        hook.set_defaults(json=False)

        mcp = commands.add_parser("mcp", help="serve the interface as an MCP server on stdio")
        mcp.add_argument("--listen", action="store_true", help=argparse.SUPPRESS)  # gone in 0.7; ignored
        mcp.add_argument("--host", choices=HOSTS,
                         help="the host that runs this server: only its own session variable may name the caller")
        mcp.add_argument("--bells", action="store_true",
                         help="leave start, send and answer calls open until there is news (agy runs them in the background)")
        mcp.set_defaults(json=False)
        return parser

    def parse(self, argv: list[str] | None) -> argparse.Namespace:
        parser = self.parser()
        arguments, extra = parser.parse_known_args(argv)
        # argparse leaves a positional prompt unread when options sit between it and the job
        # (`send JOB --effort high "text"`); take it as the prompt.
        if extra and getattr(arguments, "prompt", "unset") is None and len(extra) == 1 and not extra[0].startswith("-"):
            arguments.prompt = extra[0]
        elif extra:
            parser.error("unrecognized arguments: " + " ".join(extra))
        return arguments

    # -- running ----------------------------------------------------------------------------

    @staticmethod
    def emit(arguments: argparse.Namespace, value: dict, text) -> None:
        if arguments.json:
            print(json.dumps(value, ensure_ascii=False, indent=1))
        else:
            text(value)

    @staticmethod
    def print_job(view: dict) -> None:
        print(fmt.job_text(view))

    @staticmethod
    def prompt(value: str | None) -> str:
        if value is None or value == "-":
            return sys.stdin.read()
        return value

    def wait(self, arguments: argparse.Namespace, job: str | None, parent: str | None, follow: bool) -> int:
        while True:
            value = self.api.wait(job, parent=parent, timeout=arguments.timeout)
            if arguments.json:
                print(json.dumps(value, ensure_ascii=False), flush=True)
            elif follow:
                if value["text"]:
                    print(value["text"], flush=True)
            else:
                print(fmt.wait_text(value))
            if value["reason"] == "timeout":
                return 3
            if not follow or not value["working"]:
                if follow and not arguments.json:
                    for view in value["jobs"]:
                        self.print_job(view)
                return 0

    def run(self, arguments: argparse.Namespace) -> int:
        api, name = self.api, arguments.command
        if name == "hook":
            return self.hostpush.main(arguments.host, arguments.event)
        if name == "mcp":
            return self.serve_mcp(arguments)
        if name == "start":
            view = api.start(
                self.prompt(arguments.prompt), memory_choice=arguments.memory, cwd=arguments.cwd,
                memory_workspace=arguments.memory_workspace, memory_mode=arguments.memory_mode,
                approvals=arguments.approvals, name=arguments.name, parent=arguments.parent,
                linger=arguments.linger, turn_timeout=arguments.turn_timeout,
                push_commentary=arguments.push_commentary, meta=meta_pairs(arguments.meta),
                **self.start_options(arguments),
            )
            if arguments.wait:
                if not arguments.json:
                    self.print_job(view)
                return self.wait(arguments, str(view["job"]), None, follow=False)
            self.emit(arguments, view, self.print_job)
        elif name == "send":
            self.emit(arguments, api.send(arguments.job, self.prompt(arguments.prompt), queue=arguments.queue,
                                          model=arguments.model, effort=arguments.effort), self.print_job)
        elif name == "wait":
            return self.wait(arguments, arguments.job, arguments.parent, arguments.follow)
        elif name == "inbox":
            value = api.inbox(arguments.parent, job_id=arguments.job, peek=arguments.peek)
            self.emit(arguments, value, lambda v: print(v["text"] or "No unread updates."))
        elif name in ("status", "cancel", "stop", "compact"):
            self.emit(arguments, getattr(api, name)(arguments.job), self.print_job)
        elif name == "result":
            value = api.result(arguments.job, arguments.turn)
            self.emit(arguments, value, lambda v: print(v["final"] if v.get("final") is not None else v.get("note")))
        elif name == "events":
            value = api.events(arguments.job, arguments.after, arguments.limit)

            def text(v: dict) -> None:
                for event in v["events"]:
                    mark = "*" if event.get("push") else " "
                    print(f"{event['seq']:>4}{mark} {event['at']} {api.describe_event(event)}")
            self.emit(arguments, value, text)
        elif name == "answer":
            self.emit(arguments, api.answer(arguments.job, arguments.request, arguments.decision, arguments.text),
                      self.print_job)
        elif name == "list":
            value = api.list_jobs(arguments.parent, everything=arguments.all)

            def text(v: dict) -> None:
                if not v["jobs"]:
                    print("No jobs.")
                for view in v["jobs"]:
                    self.print_job(view)
            self.emit(arguments, value, text)
        elif name == "memory-profiles":
            value = api.memory_profiles(cwd=arguments.cwd, memory_workspace=arguments.memory_workspace)
            self.emit(arguments, value, lambda v: print(fmt.profiles_text(v)))
        elif name == "adopt":
            self.emit(arguments, api.adopt(arguments.job, arguments.parent, arguments.host), self.print_job)
        elif not self.run_command(name, arguments):
            raise ApiError(f"unknown command: {name}")
        return 0

    def main(self, argv: list[str] | None = None) -> int:
        arguments = self.parse(argv)
        try:
            return self.run(arguments)
        except ApiError as exc:
            if getattr(arguments, "json", False):
                print(json.dumps({"error": str(exc)}, ensure_ascii=False))
            else:
                print(f"error: {exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
