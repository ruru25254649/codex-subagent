---
name: codex-subagent
description: Delegate a task to OpenAI Codex running as a background subagent, with a chosen Codex home (account), model, memory and auto-compact limit. Use when the user asks for Codex, a Codex subagent or a named Codex account such as "codex-ABC", or wants a second implementation, review or investigation done by Codex.
---

# Codex as a subagent

`codex-subagent` runs Codex in the background. Starting one returns at once; the subagent
starts with no knowledge of this conversation, so the prompt you give it is its whole brief.

## Start

```bash
codex-subagent start --name reviewer --memory M "the complete brief" [options]
```

Give every subagent a short `--name`; the name works wherever a job is asked for.

Choose its `--memory` every time: `inherit` gives it your own memory profile, `none` gives it
none, or name a profile of the workspace's memory store (`codex-subagent memory-profiles` lists
them). Pick the memory that fits the subagent's task, not necessarily yours.

Add whichever of these the user asked for:

- `--home ABC`: which Codex account and config to use. `ABC` or `codex-ABC` means
  `~/.codex-ABC`; omit it for the default `~/.codex`. `codex-subagent homes` lists what exists.
- `--model M --effort E`: omit them to use that home's configured model.
  `codex-subagent models --home ABC` lists valid values.
- `--compact-limit 400k`: auto-compact threshold in tokens.
- `--service-tier fast`: subagents run at the standard tier even if the home's config sets
  `fast`; give a tier only when the user asks for one (`home` keeps the home's setting).
- `--sandbox`, `--approval-policy`: omit them to keep the home's settings.
- `--cwd DIR`.

For a long brief, pipe it: `codex-subagent start --name reviewer --memory M - <<'EOF' ... EOF`.

## Hear back

You do not wait, poll or sleep. The subagent reports to you by itself: a question that blocks
it, a finding, and the final answer of each turn arrive in your context marked "Updates from
Codex subagents you started". If you have ended your turn by then, the update wakes you. Each
update arrives once, and updates that come close together arrive together. Routine progress does
not reach you by itself; status shows the latest when you need to look.

So after starting a subagent, carry on with other work, or end your turn if there is nothing
else to do.

## Continue

- `codex-subagent send reviewer "message"` answers a question or gives the subagent more work.
  If its turn is running the message steers that turn; otherwise it starts the next turn in the
  same thread, with the subagent's context intact. Prefer this to a new subagent for follow-up
  work.
- `codex-subagent list` shows your subagents with model and context usage;
  `codex-subagent stop reviewer` ends one; `cancel` only interrupts its current turn.
- `codex-subagent result reviewer` prints a full final answer when an update was truncated;
  `events` shows what the subagent did.

Report to the user what the subagent found, not that it ran. Check its claims before you rely
on them: it worked from your brief alone.
