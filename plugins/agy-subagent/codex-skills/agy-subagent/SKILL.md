---
name: agy-subagent
description: Delegate a task to Antigravity (agy) running as a background subagent, with the workspace memory you choose for it and an agy model. Use when the user asks for agy, Antigravity, a Gemini subagent or an agy subagent, or wants a second implementation, review or investigation done by agy.
---

# agy as a subagent

The `agy-subagent` MCP tools run Antigravity (`agy`) in the background. `agy_start` returns at
once; the subagent starts with no knowledge of this conversation, so the prompt you give it is
its whole brief.

## Start

Call `agy_start` with `prompt`, a short `name` (it works wherever a job is asked for) and
`memory`, which you must choose:

- `inherit`: your own memory profile (only if you were started by mcodex, mclaude or magy);
- `none`: no workspace memory;
- a profile of the workspace's memory store: `agy_memory_profiles` lists them with their
  titles. Pick the one whose memory fits the subagent's task, not necessarily yours.

Set `model`/`effort`, `mode`, `cwd` or `approvals: "ask"` only when the user asked for them or
the task needs them. Each model takes its own set of efforts (some none): `agy_models` lists
them. The subagent runs in agy's `auto` mode unless you choose `plan` or `default`.

## Hear back

You do not wait or poll. The subagent reports to you by itself: a question that blocks it, a
finding, and the final answer of each turn arrive in your context marked "Updates from agy
subagents you started". If you end your turn while a subagent is still working, the turn stays
open at no cost until it reports, and then you continue with its update. Each update arrives
once, and updates that come close together arrive together. Routine progress does not reach
you by itself; status shows the latest when you need to look.

So after starting a subagent, carry on with other work, or end your turn if there is nothing
else to do.

## Continue

- `agy_send` answers a question or gives the subagent more work. If its turn is running the
  message joins that turn; otherwise it starts the next turn in the same agy conversation, with
  its context intact. Prefer this to a new subagent for follow-up work.
- `agy_status` shows your subagents; `agy_stop` ends one; `agy_cancel` only interrupts its
  current turn; `agy_result` gives a full final answer when an update was truncated;
  `agy_events` shows what the subagent did.

Report to the user what the subagent found, not that it ran. Check its claims before you rely
on them: it worked from your brief alone.
