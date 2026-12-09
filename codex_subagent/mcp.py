"""MCP binding for Codex subagents (`codex-subagent mcp`, used by the agy plugin): the shared tools,
plus Codex's own start parameters and the `codex_models` and `codex_homes` tools."""
from __future__ import annotations

from subagent_core.mcp import McpServer

from . import __version__, api, fmt


class CodexMcp(McpServer):
    NAME = "codex-subagent"
    PREFIX = "codex"
    TITLE = "Codex"
    PROCESS = "Codex"
    CONVERSATION = "Codex thread"
    JOINS = "steers"
    PARENT_ENV = "CODEX_SUBAGENT_PARENT"
    EXAMPLE_ID = "cx-1a2b3c4d"
    VERSION = __version__
    api = api
    fmt = fmt
    HOST_NOTES = {"codex": (
        "You also have your own spawn_agent; it is the default for a subtask: it starts at once, can take "
        "your conversation along (fork_turns) and, if you were started by mcodex, offers a mem-* agent type "
        "per memory profile. Use codex_start only when the subagent needs what spawn_agent cannot give: "
        "another Codex home (account), its own auto-compact limit, sandbox or approval policy, or a memory "
        "profile you have no mem-* agent type for."
    )}

    @classmethod
    def start_properties(cls) -> dict:
        return {
            "home": {"type": "string", "description": "Codex home (account and config). `ABC` or `codex-ABC` means ~/.codex-ABC. Default: ~/.codex. See codex_homes."},
            "model": {"type": "string", "description": "Model ID from codex_models. Default: the home's configured model."},
            "effort": {"type": "string", "description": "Reasoning effort the model supports, e.g. low, medium, high."},
            "service_tier": {"type": "string", "description": (
                "Service tier. Default `standard`, whatever the home sets; `home` keeps the home's own setting; "
                "or a tier the model offers, e.g. `fast` (see codex_models). Only when the user asks for one.")},
            "compact_limit": {"type": ["integer", "string"], "description": "Auto-compact threshold in tokens, e.g. 400000 or \"400k\". Default: the home's setting."},
            "sandbox": {"type": "string", "enum": list(api.SANDBOXES), "description": "Default: the home's setting."},
            "approval_policy": {"type": "string", "enum": list(api.APPROVAL_POLICIES), "description": "Default: the home's setting."},
            "config": {"type": "object", "description": "Other Codex config overrides for this thread."},
        }

    @classmethod
    def own_tools(cls) -> list[dict]:
        return [
            {"name": "codex_models", "description": "Models and reasoning efforts a Codex home offers.",
             "inputSchema": {"type": "object", "properties": {"home": {"type": "string"}}, "required": [],
                             "additionalProperties": False}},
            {"name": "codex_homes", "description": "Codex homes on this machine (each is a separate account and configuration).",
             "inputSchema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}},
        ]

    def start_job(self, a: dict, launch: dict) -> dict:
        return api.start(
            a["prompt"], memory_choice=a.get("memory"), cwd=a.get("cwd"), home=a.get("home"), model=a.get("model"),
            effort=a.get("effort"), memory_workspace=a.get("memory_workspace"), memory_mode=a.get("memory_mode"),
            compact_limit=a.get("compact_limit"), sandbox=a.get("sandbox"), approval_policy=a.get("approval_policy"),
            approvals=a.get("approvals") or "decline", developer_instructions=a.get("instructions"),
            config=a.get("config"), service_tier=a.get("service_tier"), name=a.get("name"),
            turn_timeout=float(a.get("turn_timeout") or 0), **launch,
        )

    def call_own(self, name: str, a: dict) -> str | None:
        if name == "codex_models":
            return fmt.models_text(api.models(a.get("home")))
        if name == "codex_homes":
            return fmt.homes_text(api.list_homes())
        return None


TOOLS = CodexMcp.tools()
INSTRUCTIONS = CodexMcp.instructions()
LISTEN_INSTRUCTIONS = CodexMcp.instructions(listen=True)
LISTEN_DESCRIPTIONS = CodexMcp.listen_descriptions()
LISTEN_JOB = CodexMcp.listen_job()


def serve(listen: bool = False, host: str | None = None) -> int:
    return CodexMcp(listen, host).serve()
