---
name: codex-subagent
description: Delegate a task to OpenAI Codex running as a background subagent, with a chosen Codex home (account), model, memory and auto-compact limit. Use when the user asks for Codex, a Codex subagent or a named Codex account such as "codex-ABC", or wants a second implementation, review or investigation done by Codex.
---

# Codex as a subagent

The `codex_*` tools run Codex as a subagent. It starts with no knowledge of this conversation,
so the prompt you give it is its whole brief.

## Start

Call `codex_start` with `prompt`, `name` and `memory`, and whichever of these the user asked for.

Choose its `memory` every time: `inherit` gives it your own memory profile, `none` gives it none,
or name a profile of the workspace's memory store (`codex_memory_profiles` lists them). Pick the
memory that fits the subagent's task, not necessarily yours.

- `home`: which Codex account and config to use. `ABC` or `codex-ABC` means `~/.codex-ABC`;
  omit it for the default `~/.codex`. `codex_homes` lists what exists.
- `model`, `effort`: omit them to use that home's configured model. `codex_models` lists valid values.
- `compact_limit`: auto-compact threshold in tokens, such as `400k`.
- `service_tier`: subagents run at the standard tier even if the home's config sets `fast`; give
  a tier only when the user asks for one (`home` keeps the home's setting).
- `sandbox`, `approval_policy`: omit them to keep the home's settings.

Always pass `name`, a short name such as `reviewer`; it is how you refer to the subagent
afterwards.

## Hear back

`codex_start` runs in the background: the call returns when the subagent reports, not when it
starts. You do not wait or poll. Carry on with other work, or finish your reply if there is
nothing else to do; you are woken with the subagent's report: a question that blocks it, a
finding, or its final answer, together with any other update your subagents have. Routine
progress does not wake you. A long-running `codex_start` or `codex_send` call means the subagent is
still working: do not cancel it. `codex_status` with its name shows its latest progress when you
need to look; do not poll it.

## Continue

- `codex_send` with the subagent's name answers a question or gives it more work. If its turn is
  running the message steers that turn; otherwise it starts the next turn in the same thread,
  with the subagent's context intact. Prefer this to a new subagent for follow-up work. Like
  `codex_start`, the call runs in the background and returns with the subagent's next report.
- `codex_status` shows your subagents with model and context usage. `codex_cancel` interrupts
  a turn.
- `codex_result` returns a full final answer when an update was truncated. `codex_events`
  shows what the subagent did.

Report to the user what the subagent found, not that it ran. Check its claims before you rely
on them: it worked from your brief alone.
