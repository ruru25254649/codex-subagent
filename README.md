# codex-subagent

Run OpenAI Codex as a subagent of another coding agent (Claude Code, Antigravity `agy`), and
let the subagent push messages to its parent while it works.

Per subagent you choose:

- the **Codex home**: `codex-ABC` means `~/.codex-ABC`, so each subagent can run under a
  different account and configuration;
- the **model** and reasoning effort;
- a **memory task**: a [memory-framework](https://github.com/platelett/memory-framework) task
  type whose memory the subagent loads, as `memory-codex --task` would;
- the **auto-compact threshold** of its context.

Underneath, every subagent is a thread in its own `codex app-server` process. Python 3.11+,
standard library only.

## Install

```bash
ln -s "$PWD/bin/codex-subagent" ~/.local/bin/codex-subagent   # the CLI must be on PATH
```

Then the plugin for your host:

```bash
# Claude Code
claude plugin marketplace add /path/to/codex-subagent
claude plugin install codex-subagent@codex-subagent

# Antigravity
agy plugin install /path/to/codex-subagent/plugins/agy
```

The plugins contain no code of their own: a skill that teaches the agent the interface, hooks
that deliver pushes, and (agy) the MCP server entry. They call the `codex-subagent` on PATH.

## The interface

One set of operations, exposed twice: as CLI commands (used by the Claude Code plugin) and as
MCP tools (`codex-subagent mcp`, used by the agy plugin).

| Operation | CLI | MCP tool | What it does |
|---|---|---|---|
| start | `start --name N PROMPT [options]` | `codex_start` | Start a subagent; returns at once. Its reports reach the parent by themselves |
| send | `send JOB PROMPT [--queue]` | `codex_send` | Steer the running turn, or start the next turn of the same thread |
| wait | `wait [JOB] [--timeout S]` | `codex_wait` | Optional: block until the next push, or until no job is working |
| inbox | `inbox [JOB] [--peek]` | | Unread pushes, without waiting |
| status / list | `status JOB`, `list [--all]` | `codex_status` | State, model, context usage, unread pushes |
| result | `result JOB [--turn N]` | `codex_result` | Full final answer of a turn |
| events | `events JOB [--after N]` | `codex_events` | The job's journal: messages, commands, file changes, compactions |
| cancel / stop | `cancel JOB`, `stop JOB` | `codex_cancel` | Interrupt the turn / end the Codex process (the thread stays resumable) |
| answer | `answer JOB REQUEST DECISION` | `codex_answer` | Answer an approval request or question |
| compact | `compact JOB` | | Compact an idle job's context now |
| discovery | `homes`, `models [--home H]`, `memory-tasks` | `codex_homes`, `codex_models`, `codex_memory_tasks` | What can be selected |

`start` options (the MCP tool has the same names with underscores):

| Option | Meaning | When omitted |
|---|---|---|
| `--home H` | `ABC`, `codex-ABC` or a path | `$CODEX_HOME`, else `~/.codex` |
| `--model M`, `--effort E` | checked against that home's `model/list` | the home's configured model |
| `--memory-task T` | memory-framework task type | no memory |
| `--memory-workspace DIR`, `--memory-mode M`, `--memory-framework DIR` | which bank, `mainline`/`readonly`/`worktree[=ID]`, which checkout | found from `--cwd`; `mainline`; `MEMORY_FRAMEWORK_ROOT` or `memory-codex` on PATH |
| `--compact-limit N` | auto-compact threshold in tokens (`400k`) | the home's setting |
| `--sandbox`, `--approval-policy` | passed to Codex | the home's settings; nothing is forced |
| `--approvals decline\|ask` | what to do when Codex asks for approval | `decline`; `ask` pushes the request to the parent |
| `--cwd`, `--name`, `--instructions`, `--config KEY=JSON` | working directory, label, extra developer instructions, other Codex config | |
| `--linger S`, `--turn-timeout S` | how long an idle job keeps its process; interrupt a long turn | 900 s; no limit |

```console
$ codex-subagent start --name perf --home ABC --model gpt-6.2-astra --effort high \
    --memory-task build --compact-limit 400k "Find why the nightly build is slow."
cx-1a2b3c4d "perf": running - home codex-ABC, model gpt-6.2-astra (high), memory build, auto-compact at 400000 tokens, turns 0
```

Later, in the parent's context, without the parent having asked:

```text
Updates from Codex subagents you started (delivered once, by codex-subagent):
- Codex subagent cx-1a2b3c4d "perf" asks: may I delete the stale cache directory?
Still working: cx-1a2b3c4d.
```

```console
$ codex-subagent send perf "Yes, delete it."
```

## The subagent reports; the parent does not listen

A subagent *pushes* these events to its parent:

- the final answer of each turn, with context usage;
- a call of its `notify_parent` tool: a question that blocks it, a finding, progress;
- an approval request or question (jobs started with `--approvals ask`);
- a failure of the job.

`notify_parent` is a tool codex-subagent registers on the Codex thread; the subagent is told
it works for another agent and when to use the tool. A question does not end its turn: the
parent answers with `send`, which steers the running turn.

Delivery is the plugin's job, not the parent agent's. The parent starts a subagent and goes
on working or ends its turn; it is never asked to wait, poll, or leave a listener running.
This is the model of the hosts' own subagents (Claude Code's `Agent` tool, Codex's
`multi_agent_v2`): the runtime puts the child's messages and final answer into the parent's
context and wakes it.

| Parent is... | Claude Code | Antigravity |
|---|---|---|
| working | `PostToolUse` hook adds the push to its context after the next tool call | the background call below completes; agy tells the agent at its next step |
| idle, turn ended | the `Stop` hook stayed behind as a background listener (`asyncRewake`); the push makes it exit with status 2, which wakes the agent with the push as a system message | `codex_start` and `codex_send` run as background tool calls that complete when the subagent reports; agy wakes the agent with the result |
| typing a new prompt | `UserPromptSubmit` hook | `PreInvocation` hook |

Each push is delivered exactly once, by whichever path gets there first. `wait`
(`codex_wait`) still exists for scripts and for hosts without the plugin; with the plugin it
is not needed.

Why the two hosts differ: Claude Code can wake an agent from a background hook, and a process
started by one of its shell commands outlives the command, so there the CLI is enough. agy
kills what a shell command leaves behind, puts a command in the background only when the
model asks for it, and has no hook that wakes an idle agent. Its plugin therefore uses the MCP
server: the server keeps the subagent's process alive, and the plugin's config, not the model,
makes the calls background tasks. If a subagent is working and no call is waiting for it (the
agent was woken by one report and sent nothing back), agy's `Stop` hook keeps the turn open
until the next report.

Jobs know their parent: the CLI reads `CLAUDE_CODE_SESSION_ID` or `ANTIGRAVITY_CONVERSATION_ID`
from the host (or `--parent`), and for MCP calls the agy `PostToolUse` hook binds a new job to
the calling conversation. A job is addressed by its ID or by the `--name` it was given.

## How a job runs

- `start` creates a job directory, queues the prompt and spawns a detached worker. The worker
  starts `codex app-server` with `CODEX_HOME` set to the selected home and checks that Codex
  reports that home.
- With a memory task, the worker asks the memory-framework checkout to preflight and render the
  task with its Codex adapter. The view becomes the thread's developer instructions, after the
  home's own `developer_instructions` and before the subagent note; the loader's environment
  (`MEMORY_WORKSPACE`, `MEMORY_TASK`, ...) is set for the Codex process. A job whose memory
  cannot be prepared fails before Codex starts.
- The worker writes every event to `events.jsonl` with a sequence number. Callers read files;
  no request depends on a long-lived connection.
- After `--linger` seconds without a turn the worker exits. The thread remains in the Codex
  home; the next `send` starts a worker that resumes it. There is no shared broker and nothing
  to clean up when the host session ends.

State lives in `$CODEX_SUBAGENT_STATE` (default `~/.local/state/codex-subagent`).
`CODEX_SUBAGENT_CODEX_BIN` selects the Codex executable (default: `codex` on PATH; shell
aliases do not apply).

## Limits

- A job runs with the permissions of the process that started it. Started from a sandboxed
  host command, Codex's own sandbox may fail to start, as it does for a `read-only` job
  started from inside Claude Code's Bash sandbox. On agy the MCP server starts jobs, outside
  the command sandbox.
- A push started by a Claude Code *subagent* is delivered to that session's main agent: the
  session ID is all a hook or command can see.
- Token usage and the auto-compact limit are per Codex thread. Compaction itself is Codex's.
- Tested with codex-cli 0.170.0. The `notify_parent` tool needs the app-server's experimental
  `dynamicTools`.
- `DESIGN.md` lists what was run against real Codex and real hosts, and what was not.

## Development

```bash
python -m pytest tests          # uses tests/fake_codex.py; needs pytest only
```

The memory tests run when a memory-framework checkout sits next to this repository.
