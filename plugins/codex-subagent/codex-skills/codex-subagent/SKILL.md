---
name: codex-subagent
description: Delegate a task to another Codex running as a background subagent, for what your own spawn_agent cannot do. Use it for a subagent in another Codex home or account such as "codex-ABC", one with its own auto-compact limit, sandbox or approval policy, or one with a memory profile you have no mem-* agent type for. For any other subtask use spawn_agent.
---

# Codex as a subagent

The `codex-subagent` MCP tools run another Codex in the background. `codex_start` returns at
once; the subagent starts with no knowledge of this conversation, so the prompt you give it is
its whole brief.

## When to use it, and when spawn_agent

Your own `spawn_agent` is the default for a subtask. It starts at once, can take your
conversation along (`fork_turns`) and, if you were started by mcodex, offers a `mem-*` agent
type per memory profile. Use `codex_start` only when the subagent needs what `spawn_agent`
cannot give it:

- another Codex home, that is another account or config (`home`);
- its own auto-compact limit, sandbox or approval policy instead of yours;
- a memory profile you have no `mem-*` agent type for.

If none of these applies, use `spawn_agent`.

## Start

Call `codex_start` with `prompt`, a short `name` (it works wherever a job is asked for) and
`memory`, which you must choose:

- `inherit`: your own memory profile (only if you were started by mcodex, mclaude or magy);
- `none`: no workspace memory;
- a profile of the workspace's memory store: `codex_memory_profiles` lists them with their
  titles. Pick the one whose memory fits the subagent's task, not necessarily yours.

Set these only when the user asked for them or the task needs them:

- `home`: which Codex account and config to use. `ABC` or `codex-ABC` means `~/.codex-ABC`;
  omit it for the home you run in. `codex_homes` lists what exists.
- `model`, `effort`: omit them to use that home's configured model. `codex_models` lists valid values.
- `compact_limit`: auto-compact threshold in tokens, such as `400k`.
- `service_tier`: subagents run at the standard tier even if the home's config sets `fast`; give
  a tier only when the user asks for one (`home` keeps the home's setting).
- `sandbox`, `approval_policy`: omit them to keep the home's settings.
- `meta`: your own labels for the job (string values), shown by `codex_status` as given.

## Hear back

You do not wait or poll. The subagent reports to you by itself: a question that blocks it, a
finding, and the final answer of each turn arrive in your context marked "Updates from Codex
subagents you started". If you end your turn while a subagent is still working, the turn stays
open at no cost until it reports, and then you continue with its update. Each update arrives
once, and updates that come close together arrive together. Routine progress does not reach
you by itself; status shows the latest when you need to look.

So after starting a subagent, carry on with other work, or end your turn if there is nothing
else to do.

## Continue

- `codex_send` answers a question or gives the subagent more work. If its turn is running the
  message steers that turn; otherwise it starts the next turn in the same thread, with its
  context intact. Prefer this to a new subagent for follow-up work.
- `codex_status` shows your subagents with model and context usage; `codex_stop` ends one;
  `codex_cancel` only interrupts its current turn; `codex_result` gives a full final answer when
  an update was truncated; `codex_events` shows what the subagent did.

Report to the user what the subagent found, not that it ran. Check its claims before you rely
on them: it worked from your brief alone.
