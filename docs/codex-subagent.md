# codex-subagent

Run OpenAI Codex as a subagent of another coding agent (Claude Code, Antigravity `agy`), and
let the subagent push messages to its parent while it works.

Per subagent you choose:

- the **Codex home**: `codex-ABC` means `~/.codex-ABC`, so each subagent can run under a
  different account and configuration;
- the **model** and reasoning effort;
- its **memory**: a [memory-framework](https://github.com/platelett/memory-framework) v4
  profile, delivered as `mcodex` delivers it. The parent always chooses: `inherit` (its own
  profile), `none`, or a profile of the workspace's store;
- the **auto-compact threshold** of its context;
- its **service tier**: standard unless asked otherwise, whatever the home's `service_tier` says.

Underneath, every subagent is a thread in its own `codex app-server` process. Python 3.11+,
standard library only.

## Install

See the [README](../README.md): put `bin/codex-subagent` on PATH, then install the plugin for
your host (`codex-subagent@subagents` in Claude Code, `plugins/codex-subagent-agy` in agy).

The plugins contain no code of their own: a skill that teaches the agent the interface, hooks
that deliver pushes, and (agy) the MCP server entry. They call the `codex-subagent` on PATH.

## The interface

One set of operations, exposed twice: as CLI commands (used by the Claude Code plugin) and as
MCP tools (`codex-subagent mcp`, used by the agy plugin).

| Operation | CLI | MCP tool | What it does |
|---|---|---|---|
| start | `start --name N PROMPT [options]` | `codex_start` | Start a subagent; returns at once (or, under `mcp --listen`, stays open in the background until it reports) |
| send | `send JOB PROMPT [--queue] [--model M] [--effort E]` | `codex_send` | Steer the running turn, or start the next turn of the same thread, switching model or effort from then on (under `mcp --listen`, stays open until the next report when nothing else is listening) |
| wait | `wait [JOB] [--timeout S]` | `codex_wait` | Optional: block until the next push, or until no job is working |
| inbox | `inbox [JOB] [--peek]` | | Unread pushes, without waiting |
| status / list | `status JOB`, `list [--all]` | `codex_status` | State, model, context usage, unread pushes |
| result | `result JOB [--turn N]` | `codex_result` | Full final answer of a turn |
| events | `events JOB [--after N]` | `codex_events` | The job's journal: messages, commands, file changes, compactions |
| cancel / stop | `cancel JOB`, `stop JOB` | `codex_cancel`, `codex_stop` | Interrupt the turn / end the Codex process (the thread stays resumable) |
| answer | `answer JOB REQUEST DECISION [--text T]` | `codex_answer` | Answer an approval request or question |
| compact | `compact JOB` | | Compact an idle job's context now |
| discovery | `homes`, `models [--home H]`, `memory-profiles` | `codex_homes`, `codex_models`, `codex_memory_profiles` | What can be selected |

`start` options (the MCP tool has the same names with underscores):

| Option | Meaning | When omitted |
|---|---|---|
| `--home H` | `ABC`, `codex-ABC` or a path | `$CODEX_HOME`, else `~/.codex` |
| `--model M`, `--effort E` | checked against that home's `model/list` | the home's configured model |
| `--memory inherit\|none\|PROFILE` | the subagent's memory: the caller's own profile (when it was started by `mclaude`, `mcodex` or `magy`), none, or a profile of the store (`memory-profiles`) | required |
| `--memory-workspace DIR`, `--memory-mode mainline\|readonly` | which store, and whether the subagent may write to it | the caller's, else found from `--cwd`; the caller's, else `mainline` |
| `--compact-limit N` | auto-compact threshold in tokens (`400k`) | the home's setting |
| `--service-tier T` | `standard`, `home` (the home's own `service_tier`), or a tier the model offers (`fast`, `ultrafast`; `models` lists them). `--config service_tier=...` counts as explicit too | `standard`, overriding the home's setting (sent to Codex as `default`) |
| `--sandbox`, `--approval-policy` | passed to Codex | the home's settings; nothing is forced |
| `--approvals decline\|ask` | what to do when Codex asks for approval | `decline`; `ask` pushes the request to the parent |
| `--cwd`, `--name`, `--instructions`, `--config KEY=JSON` | working directory, label, extra developer instructions, other Codex config | |
| `--linger S`, `--turn-timeout S` | how long an idle job keeps its process; interrupt a long turn | 900 s; no limit |

```console
$ codex-subagent start --name perf --home ABC --model gpt-6.2-astra --effort high \
    --memory build --compact-limit 400k "Find why the nightly build is slow."
cx-1a2b3c4d "perf": running - home codex-ABC, model gpt-6.2-astra (high), service tier standard, memory build, auto-compact at 400000 tokens, turns 0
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
- With a memory profile, the worker runs `mem prepare --client codex` and starts Codex with
  that session environment and `MEM_CODEX_HOOKS=1`, as `mcodex` does. memory-framework's Codex
  hooks then inject the profile at the first prompt, a compact delta after an external
  `mem publish`, and the profile again after a compaction. Each memory choice is also a
  `spawn_agent` role of the thread (`mem-<profile>`, `mem-inherit`, `mem-none`), so the
  subagent's own subagents choose theirs too. The caller's own `MEM_*` session is not passed on.
- The worker checks with `hooks/list` that those hooks are installed and trusted in the selected
  home, and fails the job otherwise, naming the command that installs them. After the first
  turn it looks for the injected profile in the thread's rollout and pushes `memory_missing`
  if it is not there.
- The worker writes every event to `events.jsonl` with a sequence number. Callers read files;
  no request depends on a long-lived connection.
- After `--linger` seconds without a turn the worker exits. The thread remains in the Codex
  home; the next `send` starts a worker that resumes it. There is no shared broker and nothing
  to clean up when the host session ends.

State lives in `$CODEX_SUBAGENT_STATE` (default `~/.local/state/codex-subagent`).
`CODEX_SUBAGENT_CODEX_BIN` selects the Codex executable and `CODEX_SUBAGENT_MEM_BIN` the `mem`
CLI (default: on PATH; shell aliases do not apply).

## Limits

- A job runs with the permissions of the process that started it. Started from a sandboxed
  host command, Codex's own sandbox may fail to start, as it does for a `read-only` job
  started from inside Claude Code's Bash sandbox. On agy the MCP server starts jobs, outside
  the command sandbox.
- A push started by a Claude Code *subagent* is delivered to that session's main agent: the
  session ID is all a hook or command can see.
- Token usage and the auto-compact limit are per Codex thread. Compaction itself is Codex's.
- Memory needs memory-framework v4 (`mem` on PATH) and its Codex hooks trusted in each home a
  subagent with memory uses: `CODEX_HOME=~/.codex-ABC mem install-hooks codex` once per home
  (`mcodex` does it for the home it starts in). codex-subagent never trusts hooks itself.
- Tested with codex-cli 0.170.0 and 0.174. The `notify_parent` tool needs the app-server's
  experimental `dynamicTools`.
- `DESIGN.md` lists what was run against real Codex and real hosts, and what was not.

## Development

See the [README](../README.md#development).
