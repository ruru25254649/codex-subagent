"""Command-line binding of the common interface.

Every command prints text an agent can read directly; `--json` prints the
operation's result object instead. Exit status: 0 done, 1 the request failed,
3 `wait` ended at its timeout with jobs still working.
"""
from __future__ import annotations

import argparse
import json
import sys

from . import __version__, api, fmt, hostpush


def _print_job(view: dict) -> None:
    print(fmt.job_text(view))


def _emit(arguments: argparse.Namespace, value: dict, text) -> None:
    if arguments.json:
        print(json.dumps(value, ensure_ascii=False, indent=1))
    else:
        text(value)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codex-subagent",
        description="Run Codex as a subagent: start a job, hear what it pushes, send follow-ups.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text, description=help_text)
        sub.add_argument("--json", action="store_true", help="print the result object")
        return sub

    start = command("start", "start a subagent on a task; returns immediately")
    start.add_argument("prompt", nargs="?", help="the task; read from stdin when omitted or `-`")
    start.add_argument("--home", help="Codex home: ABC or codex-ABC means ~/.codex-ABC; default ~/.codex")
    start.add_argument("--model")
    start.add_argument("--effort", help="reasoning effort the model supports, e.g. low, medium, high")
    start.add_argument("--memory", required=True, metavar="PROFILE",
                       help="the subagent's workspace memory: inherit (yours), none, or a profile (see memory-profiles)")
    start.add_argument("--memory-workspace", help="directory whose memory store to use (default: yours, else found from cwd)")
    start.add_argument("--memory-mode", choices=("mainline", "readonly"), help="default: yours, else mainline")
    start.add_argument("--compact-limit", help="auto-compact threshold in tokens, e.g. 400k")
    start.add_argument("--cwd", help="working directory of the subagent (default: here)")
    start.add_argument("--sandbox", choices=api.SANDBOXES, help="default: the Codex home's own setting")
    start.add_argument("--approval-policy", choices=api.APPROVAL_POLICIES, help="default: the home's own setting")
    start.add_argument("--approvals", choices=("decline", "ask"), default="decline",
                       help="what to do when Codex asks for approval: decline, or ask the parent")
    start.add_argument("--instructions", help="extra developer instructions for the subagent")
    start.add_argument("--config", action="append", default=[], metavar="KEY=JSON",
                       help="Codex config override for this thread; may repeat")
    start.add_argument("--name", help="a label shown with the job")
    start.add_argument("--parent", help="ID of the agent to push to (default: detected from the host)")
    start.add_argument("--linger", type=float, default=900, help="seconds an idle job keeps its Codex process")
    start.add_argument("--turn-timeout", type=float, default=0, help="interrupt a turn after this many seconds")
    start.add_argument("--push-commentary", action="store_true", help="also push the subagent's interim messages")
    start.add_argument("--no-model-check", action="store_true", help="do not check the model against Codex's list")
    start.add_argument("--wait", action="store_true", help="then wait like `wait`, printing what is pushed")
    start.add_argument("--timeout", type=float, default=0, help="with --wait: give up after this many seconds")

    send = command("send", "send a job another message: steers a running turn, else starts a new one")
    send.add_argument("job")
    send.add_argument("prompt", nargs="?", help="read from stdin when omitted or `-`")
    send.add_argument("--queue", action="store_true", help="run after the current turn instead of steering it")
    send.add_argument("--model")
    send.add_argument("--effort")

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
        ("stop", "end the job's Codex process; the thread stays resumable"),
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
    answer.add_argument("decision", nargs="?", default="decline", help="accept, acceptForSession, decline, cancel")
    answer.add_argument("--text", help="the answer to a question")

    listing = command("list", "list this parent's jobs")
    listing.add_argument("--parent")
    listing.add_argument("--all", action="store_true", help="jobs of every parent")

    command("homes", "list Codex homes on this machine")
    command("models", "list the models a Codex home offers").add_argument("--home")
    profiles = command("memory-profiles", "list the memory a subagent can be given here")
    profiles.add_argument("--cwd")
    profiles.add_argument("--memory-workspace")

    adopt = command("adopt", "bind a job to the parent agent that started it")
    adopt.add_argument("job")
    adopt.add_argument("parent")
    adopt.add_argument("--host")

    hook = commands.add_parser("hook", help="host hook entry point (used by the plugins)")
    hook.add_argument("host", choices=("claude", "agy"))
    hook.add_argument("event")
    hook.set_defaults(json=False)

    mcp = commands.add_parser("mcp", help="serve the interface as an MCP server on stdio")
    mcp.add_argument("--listen", action="store_true",
                     help="for hosts that run tool calls in the background: codex_start and codex_send return "
                          "when the subagent reports, not at once")
    mcp.set_defaults(json=False)
    return parser


def _prompt(value: str | None) -> str:
    if value is None or value == "-":
        return sys.stdin.read()
    return value


def _config(pairs: list[str]) -> dict:
    config = {}
    for pair in pairs:
        key, separator, raw = pair.partition("=")
        if not separator or not key.strip():
            raise api.ApiError(f"--config needs KEY=JSON, got {pair!r}")
        try:
            config[key.strip()] = json.loads(raw)
        except ValueError:
            config[key.strip()] = raw
    return config


def _print_wait(value: dict) -> None:
    print(fmt.wait_text(value))


def _wait(arguments: argparse.Namespace, job: str | None, parent: str | None, follow: bool) -> int:
    while True:
        value = api.wait(job, parent=parent, timeout=arguments.timeout)
        if arguments.json:
            print(json.dumps(value, ensure_ascii=False), flush=True)
        elif follow:
            if value["text"]:
                print(value["text"], flush=True)
        else:
            _print_wait(value)
        if value["reason"] == "timeout":
            return 3
        if not follow or not value["working"]:
            if follow and not arguments.json:
                for view in value["jobs"]:
                    _print_job(view)
            return 0


def run(arguments: argparse.Namespace) -> int:
    name = arguments.command
    if name == "hook":
        return hostpush.main(arguments.host, arguments.event)
    if name == "mcp":
        from . import mcp
        return mcp.serve(arguments.listen)
    if name == "start":
        view = api.start(
            _prompt(arguments.prompt), cwd=arguments.cwd, home=arguments.home, model=arguments.model,
            effort=arguments.effort, memory_choice=arguments.memory,
            memory_workspace=arguments.memory_workspace, memory_mode=arguments.memory_mode,
            compact_limit=arguments.compact_limit,
            sandbox=arguments.sandbox, approval_policy=arguments.approval_policy, approvals=arguments.approvals,
            developer_instructions=arguments.instructions, config=_config(arguments.config),
            name=arguments.name, parent=arguments.parent, linger=arguments.linger,
            turn_timeout=arguments.turn_timeout, push_commentary=arguments.push_commentary,
            validate_model=not arguments.no_model_check,
        )
        if arguments.wait:
            if not arguments.json:
                _print_job(view)
            return _wait(arguments, str(view["job"]), None, follow=False)
        _emit(arguments, view, _print_job)
    elif name == "send":
        _emit(arguments, api.send(arguments.job, _prompt(arguments.prompt), queue=arguments.queue,
                                  model=arguments.model, effort=arguments.effort), _print_job)
    elif name == "wait":
        return _wait(arguments, arguments.job, arguments.parent, arguments.follow)
    elif name == "inbox":
        value = api.inbox(arguments.parent, job_id=arguments.job, peek=arguments.peek)
        _emit(arguments, value, lambda v: print(v["text"] or "No unread updates."))
    elif name in ("status", "cancel", "stop", "compact"):
        _emit(arguments, getattr(api, name)(arguments.job), _print_job)
    elif name == "result":
        value = api.result(arguments.job, arguments.turn)
        _emit(arguments, value, lambda v: print(v["final"] if v.get("final") is not None else v.get("note")))
    elif name == "events":
        value = api.events(arguments.job, arguments.after, arguments.limit)

        def text(v: dict) -> None:
            for event in v["events"]:
                mark = "*" if event.get("push") else " "
                print(f"{event['seq']:>4}{mark} {event['at']} {api.describe_event(event)}")
        _emit(arguments, value, text)
    elif name == "answer":
        _emit(arguments, api.answer(arguments.job, arguments.request, arguments.decision, arguments.text), _print_job)
    elif name == "list":
        value = api.list_jobs(arguments.parent, everything=arguments.all)

        def text(v: dict) -> None:
            if not v["jobs"]:
                print("No jobs.")
            for view in v["jobs"]:
                _print_job(view)
        _emit(arguments, value, text)
    elif name == "homes":
        def text(v: dict) -> None:
            for home in v["homes"]:
                flags = [flag for flag, on in (("default", home["is_default"]), ("logged in", home["logged_in"])) if on]
                print(f"{home['name']}: {home['path']}" + (f" ({', '.join(flags)})" if flags else " (not logged in)"))
        _emit(arguments, api.list_homes(), text)
    elif name == "models":
        def text(v: dict) -> None:
            for model in v["models"]:
                if model["hidden"]:
                    continue
                mark = " (default)" if model["default"] else ""
                print(f"{model['model']}{mark}: efforts {', '.join(str(e) for e in model['efforts'])}")
        _emit(arguments, api.models(arguments.home), text)
    elif name == "memory-profiles":
        value = api.memory_profiles(cwd=arguments.cwd, memory_workspace=arguments.memory_workspace)
        _emit(arguments, value, lambda v: print(fmt.profiles_text(v)))
    elif name == "adopt":
        _emit(arguments, api.adopt(arguments.job, arguments.parent, arguments.host), _print_job)
    return 0


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = _parser()
    arguments, extra = parser.parse_known_args(argv)
    # argparse leaves a positional prompt unread when options sit between it and the job
    # (`send JOB --effort high "text"`); take it as the prompt.
    if extra and getattr(arguments, "prompt", "unset") is None and len(extra) == 1 and not extra[0].startswith("-"):
        arguments.prompt = extra[0]
    elif extra:
        parser.error("unrecognized arguments: " + " ".join(extra))
    return arguments


def main(argv: list[str] | None = None) -> int:
    arguments = _parse(argv)
    try:
        return run(arguments)
    except api.ApiError as exc:
        if getattr(arguments, "json", False):
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
