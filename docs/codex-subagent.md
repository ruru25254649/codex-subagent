# codex-subagent

Run OpenAI Codex as a subagent of another coding agent (Claude Code, Antigravity `agy`, or
Codex itself), and let the subagent push messages to its parent while it works.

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

Codex starts subagents of its own (`spawn_agent`). They start at once, can take the parent's
conversation along and, under mcodex, choose a memory profile through `mem-*` agent types. But
they run under the parent's account, with its compact limit, sandbox and approval policy. A
Codex parent uses codex-subagent only for what those cannot do: another home (account), its own
compact limit, sandbox or approval policy, or a memory profile the parent has no `mem-*` type
for. The plugin's skill and, under `mcp --host codex`, the server's instructions and the
`codex_start` description tell the agent so.

## Install

See the [README](../README.md): put `bin/codex-subagent` on PATH, then install the plugin for
your host (`codex-subagent@subagents` in Claude Code and in Codex, where you then trust its hooks
in `/hooks`; `plugins/codex-subagent-agy` in agy).

The plugins contain no code of their own: a skill that teaches the agent the interface, hooks
that deliver pushes, and (Codex, agy) the MCP server entry. They call the `codex-subagent` on PATH.

On Codex, the plugin's MCP entry settles three things:

- `default_tools_approval_mode = "approve"`: Codex runs the `codex_*` tools without asking.
  Without it, a Codex with `approval_policy = "never"` refuses every call. What the subagent
  itself may do is decided by its own home's settings, or `sandbox` and `approval_policy`.
- `env_vars`: Codex gives an MCP server only a few variables (`HOME`, `PATH`, ...). The entry
  passes the memory variables, `CODEX_HOME` (so a subagent runs in the parent's home unless
  given another), the `CODEX_SUBAGENT_*` ones, `XDG_STATE_HOME` and proxy settings.
- `mcp --host codex`: the server takes the calling thread from each request (`_meta.threadId`).

Codex trusts plugin hooks by content: after updating the plugin, trust its hooks again.

## The interface

One set of operations, exposed twice: as CLI commands (used by the Claude Code plugin) and as
MCP tools (`codex-subagent mcp`, used by the Codex and agy plugins).

| Operation | CLI | MCP tool | What it does |
|---|---|---|---|
| start | `start --name N PROMPT [options]` | `codex_start` | Start a subagent; returns at once (or, under `mcp --listen`, stays open in the background until it reports) |
| send | `send JOB PROMPT [--queue] [--model M] [--effort E]` | `codex_send` | Steer the running turn, or start the next turn of the same thread, switching model or effort from then on (under `mcp --listen`, stays open until the next report when nothing else is listening) |
| wait | `wait [JOB] [--timeout S]` | `codex_wait` | Optional: block until the parent's subagents have news, or until no job is working |
| inbox | `inbox [JOB] [--peek]` | | Unread pushes, without waiting |
| status / list | `status JOB`, `list [--all]` | `codex_status` | State, model, context usage, latest progress, unread pushes |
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
| `--meta KEY=VALUE` (repeatable; MCP: a `meta` object) | your own labels for the job, kept and shown as given (see [The job record](#the-job-record)) | none |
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
- a call of its `notify_parent` tool: a question that blocks it, or a finding the parent must act
  on now (progress notes are only recorded; see below);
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

| Parent is... | Claude Code | Codex | Antigravity |
|---|---|---|---|
| working | `PostToolUse` hook adds the push to its context after the next tool call | the same | the background call below completes; agy tells the agent at its next step |
| idle, turn ended | the `Stop` hook stayed behind as a background listener (`asyncRewake`); the push makes it exit with status 2, which wakes the agent with the push as a system message | Codex has no background hook: the `Stop` hook keeps the turn open while a subagent works, and continues the agent with the push (`decision: block`) | `codex_start` and `codex_send` run as background tool calls that complete when the subagent reports; agy wakes the agent with the result |
| typing a new prompt | `UserPromptSubmit` hook | the same | `PreInvocation` hook |

Each push is delivered exactly once, by whichever path gets there first. `wait`
(`codex_wait`) still exists for scripts and for hosts without the plugin; with the plugin it
is not needed.

### What wakes the parent, and when

Waking a parent costs it a whole step over its full context, so only what it must act on does:

- `notify_parent` takes a `kind`. `question` (the subagent is blocked until the parent decides)
  and `finding` (the parent must act on it now) are pushed. `progress` is not: it is recorded in
  the journal and shown by `status` as the job's latest progress (`live.last_progress`), for the
  parent or a monitor to look at, and never interrupts the parent. A subagent that sends more
  than three in one turn is told to stop.
- Updates that come close together wake the parent once. While a subagent of the parent is still
  working, an update is held until none has come for `CODEX_SUBAGENT_SETTLE` seconds (default 5), and
  at most 30 seconds after the first. A question or an approval request goes at once, and so does
  everything when no subagent is working any more.
- Whatever wakes the parent (a hook, a background call, `wait`) brings everything there is from
  all the parent's subagents, Codex and agy alike, so a report is never held up behind a
  subagent of the other kind that is still working. One hook answers each `Stop` for both kinds:
  the first to take the parent's lock, once per `Stop` even on a host that runs its hooks one
  after another.
- On agy every background call that completes wakes the agent, so the call that delivers brings
  the updates of the other jobs too, and a call whose job's update went that way ends with it.
  A call whose job is still working keeps listening.
- `codex_wait` is for scripts and hosts without the plugin. It waits at least 60 seconds (by default
  1800; under `mcp --listen`, until there is news), and when nothing came it tells the agent to
  end its turn rather than wait again. Status asked for again within two minutes with nothing new
  says not to poll.

Why the two hosts differ: Claude Code can wake an agent from a background hook, and a process
started by one of its shell commands outlives the command, so there the CLI is enough. agy
kills what a shell command leaves behind, puts a command in the background only when the
model asks for it, and has no hook that wakes an idle agent. Its plugin therefore uses the MCP
server: the server keeps the subagent's process alive, and the plugin's config, not the model,
makes the calls background tasks. If a subagent is working and no call is waiting for it (the
agent was woken by one report and sent nothing back), agy's `Stop` hook keeps the turn open
until the next report.

Jobs know their parent. The CLI takes `--parent`, else the host's session variable
(`CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID`, `ANTIGRAVITY_CONVERSATION_ID`). The MCP server
takes, in this order: `CODEX_SUBAGENT_PARENT`; the conversation the request names in its `_meta` (agy
sends `antigravity.google/conversation_id`, Codex `threadId`); the session variable of the host
given with `mcp --host`, from its own environment (another host's variable, inherited from further
up, is ignored); else a placeholder `mcp-<pid>-<hex>`. agy's names the calling conversation
itself, so a job agy starts has its real parent from the moment it exists. All the others but
the variable are provisional, marked `parent_provisional` (`call`,
`environment` or `placeholder`) in the job record, until the host's `PostToolUse` hook sees the
start call and binds the job to the calling conversation. The hook replaces a provisional parent
and never one that is not. Updates reach a provisional parent before that only when the request
named it.

The hook binds a start call that failed after creating its job, too. A start call whose job does
not exist yet when the hook runs (agy runs the call in the background; the server may still be
preparing memory) is remembered for ten minutes and bound at that conversation's next hook event.
A job is addressed by its ID or by the `--name` it was given.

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

## The job record

`<state>/jobs/<job>/job.json` holds what `status --json` and `list --json` show. Two of its
fields are for tools outside the parent, such as a monitor that draws the tree of agents:

- `meta`: the caller's own labels, from `--meta KEY=VALUE` (repeatable) or the MCP `meta`
  object. A flat object of strings (at most 64 keys, 4096 characters each), kept and returned
  as given; nothing here interprets a key.
- `live`: a summary updated with every event, so a monitor need not read `events.jsonl`.

| `live` field | What |
|---|---|
| `last_event_at` | time of the latest event (UTC, ISO 8601) |
| `last_event` | its type and what it is about, one line of at most 100 characters |
| `last_edge` | the same for the latest event between parent and subagent: `created`, `send`, `notify` or `turn_completed` |
| `compacts` | context compactions so far |
| `tool_calls` | `command` and `tool` events so far |

A `live` change does not move `updated`, which tracks the job's own state. A job from an older
version gets `live` from its whole journal at its next event.

State lives in `$CODEX_SUBAGENT_STATE` (default `~/.local/state/codex-subagent`).
`CODEX_SUBAGENT_CODEX_BIN` selects the Codex executable and `CODEX_SUBAGENT_MEM_BIN` the `mem`
CLI (default: on PATH; shell aliases do not apply).

## Limits

- A job runs with the permissions of the process that started it. Started from a sandboxed
  host command, Codex's own sandbox may fail to start, as it does for a `read-only` job
  started from inside Claude Code's Bash sandbox. On Codex and agy the MCP server starts jobs,
  outside the command sandbox.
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
