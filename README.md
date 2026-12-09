# subagents

Run another coding agent as a subagent of yours, give it the workspace memory its task needs,
and let it push messages to you while it works.

| Subagent | Command | Parents | Underneath |
|---|---|---|---|
| OpenAI Codex | [`codex-subagent`](docs/codex-subagent.md) | Claude Code, Codex, Antigravity (agy) | `codex app-server`, one process per job |
| Antigravity (agy) | [`agy-subagent`](docs/agy-subagent.md) | Claude Code, Codex, Antigravity (agy) | `agy acp`, one process per job |

Per subagent the parent chooses its model and effort, and always its memory: `inherit` (the
parent's own [memory-framework](https://github.com/platelett/memory-framework) v4 profile),
`none`, or a profile of the workspace's store. Codex subagents also take a Codex home (account and
configuration), an auto-compact threshold and a service tier (standard unless asked otherwise);
agy subagents an execution mode.

A subagent's questions, important findings and final answers reach the parent by themselves:
the host's hooks deliver them into the parent's context, and wake a parent that has gone idle.
Routine progress is only recorded, for `status` to show; it never interrupts the parent. Updates
that come close together, from any of the parent's subagents of either kind, wake it once. The
parent never has to poll; `send` answers or redirects a subagent while it works.

Python 3.11+, standard library only.

## Install

Put the commands on PATH:

```bash
git clone https://github.com/ruru25254649/subagents ~/src/subagents
ln -s ~/src/subagents/bin/codex-subagent ~/.local/bin/codex-subagent
ln -s ~/src/subagents/bin/agy-subagent ~/.local/bin/agy-subagent
```

Then the plugins for your hosts. A plugin holds no code: a skill that teaches the agent the
interface, the hooks that deliver pushes, and where needed the MCP server entry. It calls the
command on PATH.

```bash
# Claude Code: both
claude plugin marketplace add ~/src/subagents
claude plugin install codex-subagent@subagents
claude plugin install agy-subagent@subagents

# Codex: both; then trust each plugin's three hooks in Codex (/hooks)
codex plugin marketplace add ~/src/subagents
codex plugin add codex-subagent@subagents
codex plugin add agy-subagent@subagents

# agy: both
agy plugin install ~/src/subagents/plugins/codex-subagent-agy
agy plugin install ~/src/subagents/plugins/agy-subagent-agy
```

For memory, memory-framework v4's `mem` must be on PATH, and its hooks installed for the
subagent's client:

```bash
mem install-hooks codex                                   # in each Codex home a subagent uses
agy plugin install /path/to/memory-framework/plugins/agy-mem
```

To update: `git pull` updates the commands. `claude plugin marketplace update subagents` and
`claude plugin update <plugin>@subagents`; `codex plugin add <plugin>@subagents`, then trust
its hooks again (Codex trusts hooks by content); `agy plugin install` again.

## Using it

```console
$ codex-subagent start --name reviewer --memory code-review --effort high \
    "Review the diff of the current branch for correctness bugs."
cx-1a2b3c4d "reviewer": running - home default, model gpt-6.2-sol (high), service tier standard, memory code-review, turns 0
```

Later, in the parent's context, without the parent having asked:

```text
Updates from Codex subagents you started (delivered once, by codex-subagent):
- Codex subagent cx-1a2b3c4d "reviewer" asks: the diff also touches generated code; review it too?
```

```console
$ codex-subagent send reviewer "No, skip generated files."
```

`agy-subagent` works the same way. Both have the same commands (`start`, `send`, `wait`,
`inbox`, `status`, `list`, `result`, `events`, `cancel`, `stop`, `compact`, `answer`,
`memory-profiles`, `models`) and the same tools under `codex-subagent mcp` and `agy-subagent
mcp` (`codex_start`, `agy_start`, ...). A subagent can start subagents of either kind.

Codex and agy also start subagents of their own (`spawn_agent`, `invoke_subagent`). A Codex
parent asking for a Codex subagent, or an agy parent for an agy one, is told to use its own by
default and these only for what its own cannot do; each command's reference lists what that is.

Every job records its parent, so the jobs form a tree, and two fields for monitors: `meta`, the
caller's own labels (`--meta KEY=VALUE`), and `live`, a one-line summary of the latest event
with counts of compactions and tool calls. See [the job record](docs/codex-subagent.md#the-job-record).

## Layout

| Path | What |
|---|---|
| `subagent_core/` | What every kind shares: the job store, the operations, memory, push delivery through Claude Code, Codex and agy hooks, the CLI and the MCP server |
| `codex_subagent/` | Codex: the worker that drives `codex app-server`, its options, homes and memory hooks |
| `agy_subagent/` | agy: the worker that drives `agy acp`, its options, models and memory plugin |
| `plugins/` | `codex-subagent` and `agy-subagent` (Claude Code and Codex), `codex-subagent-agy` and `agy-subagent-agy` (agy) |
| `docs/` | Each command's reference, and the design notes |

## Development

```bash
python -m pytest tests          # fake Codex, agy and mem in tests/; needs pytest only
```

`tests/test_codex_protocol.py` checks every method and field used against the installed Codex's
own protocol schema.
