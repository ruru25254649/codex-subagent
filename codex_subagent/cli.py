"""Command-line binding of the common interface for Codex subagents (`codex-subagent`).

The shared commands, plus Codex's own `start` options and the `homes` and `models` commands.
"""
from __future__ import annotations

import argparse
import json

from subagent_core.api import ApiError
from subagent_core.cli import Cli

from . import __version__, api, fmt, hostpush


def _config(pairs: list[str]) -> dict:
    config = {}
    for pair in pairs:
        key, separator, raw = pair.partition("=")
        if not separator or not key.strip():
            raise ApiError(f"--config needs KEY=JSON, got {pair!r}")
        try:
            config[key.strip()] = json.loads(raw)
        except ValueError:
            config[key.strip()] = raw
    return config


class CodexCli(Cli):
    PROG = "codex-subagent"
    DESCRIPTION = "Run Codex as a subagent: start a job, hear what it pushes, send follow-ups."
    TITLE = "Codex"
    CONVERSATION = "thread"
    JOINS = "steers"
    LINGER = 900.0
    LINGER_HELP = "seconds an idle job keeps its Codex process"

    def add_start_options(self, start: argparse.ArgumentParser) -> None:
        start.add_argument("--home", help="Codex home: ABC or codex-ABC means ~/.codex-ABC; default ~/.codex")
        start.add_argument("--model")
        start.add_argument("--effort", help="reasoning effort the model supports, e.g. low, medium, high")
        start.add_argument("--service-tier", metavar="TIER",
                           help="standard (default, whatever the home sets), home (the home's own setting), "
                                "or a tier the model offers, e.g. fast (see models)")
        start.add_argument("--compact-limit", help="auto-compact threshold in tokens, e.g. 400k")
        start.add_argument("--sandbox", choices=api.SANDBOXES, help="default: the Codex home's own setting")
        start.add_argument("--approval-policy", choices=api.APPROVAL_POLICIES, help="default: the home's own setting")
        start.add_argument("--config", action="append", default=[], metavar="KEY=JSON",
                           help="Codex config override for this thread; may repeat")
        start.add_argument("--no-model-check", action="store_true", help="do not check the model against Codex's list")

    def start_options(self, arguments: argparse.Namespace) -> dict:
        return {
            "home": arguments.home, "model": arguments.model, "effort": arguments.effort,
            "compact_limit": arguments.compact_limit, "sandbox": arguments.sandbox,
            "approval_policy": arguments.approval_policy, "developer_instructions": arguments.instructions,
            "config": _config(arguments.config), "validate_model": not arguments.no_model_check,
            "service_tier": arguments.service_tier,
        }

    def add_commands(self, command) -> None:
        command("homes", "list Codex homes on this machine")
        command("models", "list the models a Codex home offers").add_argument("--home")

    def run_command(self, name: str, arguments: argparse.Namespace) -> bool:
        if name == "homes":
            self.emit(arguments, api.list_homes(), lambda v: print(fmt.homes_text(v)))
        elif name == "models":
            self.emit(arguments, api.models(arguments.home), lambda v: print(fmt.models_text(v)))
        else:
            return False
        return True

    def serve_mcp(self, arguments: argparse.Namespace) -> int:
        from . import mcp
        return mcp.serve(arguments.listen, arguments.host, getattr(arguments, "bells", False))


CLI = CodexCli(api, hostpush, __version__)
main = CLI.main

if __name__ == "__main__":
    raise SystemExit(main())
