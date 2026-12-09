---
name: agy-subagent
description: Delegate a task to another Antigravity (agy) running as a background subagent, for what your own invoke_subagent cannot do. Use it for a subagent on a particular agy model or thinking level, with its own execution mode or approval handling, or with a workspace memory profile you cannot give it through invoke_subagent; or when the user asks for agy-subagent by name. For any other subtask use invoke_subagent.
---

# Another agy as a subagent

The `agy_*` tools run another Antigravity (`agy`) as a subagent: a separate agy process with a
conversation of its own. It starts with no knowledge of this conversation, so the prompt you give
it is its whole brief.

## When to use it, and when invoke_subagent

Your own `invoke_subagent` is the default for a subtask. It starts at once inside this session,
takes a model tier (`Model`: `flash_lite`, `flash`, `pro`) and an isolated workspace
(`Workspace`), and, if you were started by magy, a memory profile (a first prompt line
`Memory-Profile: <profile>`).

Use `agy_start` only when the subagent needs what `invoke_subagent` cannot give:

- a particular agy model or thinking level (`agy_models` lists them, with each model's efforts);
- its own execution mode (`plan`, `accept-edits`, `default`) or approval handling:
  `invoke_subagent` has no setting for either, and permissions granted in this session apply to
  its subagents too;
- a workspace memory profile when you were not started by magy.

## Start

Call `agy_start` with `prompt`, `name` and `memory`, and whichever of these the task needs.

Choose its `memory` every time: `inherit` gives it your own memory profile (only if you were
started by magy, mclaude or mcodex), `none` gives it none, or name a profile of the workspace's
memory store (`agy_memory_profiles` lists them with their titles). Pick the memory that fits the
subagent's task, not necessarily yours.

- `model`, `effort`: omit them for agy's default model and that model's default effort. Each
  model takes its own set of efforts (some none): `agy_models` lists them.
- `mode`: `auto` unless you choose `plan`, `accept-edits` or `default`.
- `approvals`: `decline` (the default) declines what agy would ask permission for; `ask` sends
  you the request, which you answer with `agy_answer`.
- `cwd`, `instructions`, `meta`: its working directory, extra instructions, your own labels.

Always pass `name`, a short name such as `reviewer`; it is how you refer to the subagent
afterwards.

## Hear back

`agy_start` runs in the background: the call returns when the subagent reports, not when it
starts. You do not wait or poll. Carry on with other work, or finish your reply if there is
nothing else to do; you are woken with the subagent's report: a question that blocks it, a
finding, or its final answer, together with any other update your subagents have. Routine
progress does not wake you. A long-running `agy_start` or `agy_send` call means the subagent is
still working: do not cancel it. `agy_status` with its name shows its latest progress when you
need to look; do not poll it.

## Continue

- `agy_send` with the subagent's name answers a question or gives it more work. If its turn is
  running the message joins that turn; otherwise it starts the next turn in the same agy
  conversation, with the subagent's context intact. Prefer this to a new subagent for follow-up
  work. Like `agy_start`, the call runs in the background and returns with the subagent's next
  report.
- `agy_status` shows your subagents with model and context usage. `agy_cancel` interrupts a
  turn; `agy_stop` ends the subagent's process (its conversation stays resumable).
- `agy_result` returns a full final answer when an update was truncated. `agy_events` shows
  what the subagent did.

Report to the user what the subagent found, not that it ran. Check its claims before you rely
on them: it worked from your brief alone.
