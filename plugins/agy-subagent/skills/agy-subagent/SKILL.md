---
name: agy-subagent
description: Delegate a task to Antigravity (agy) running as a background subagent, with the workspace memory you choose for it and an agy model. Use when the user asks for agy, Antigravity, a Gemini subagent or an agy subagent, or wants a second implementation, review or investigation done by agy.
---

# agy as a subagent

`agy-subagent` runs Antigravity (`agy`) in the background. Starting one returns at once; the
subagent starts with no knowledge of this conversation, so the prompt you give it is its whole
brief.

## Start

```bash
agy-subagent start --name reviewer --memory PROFILE "the complete brief" [options]
```

Give every subagent a short `--name`; the name works wherever a job is asked for.

`--memory` is required: you decide what workspace memory the subagent starts with.

- `inherit`: your own memory profile (only if you were started by mclaude, mcodex or magy);
- `none`: no workspace memory;
- a profile of the workspace's memory store: `agy-subagent memory-profiles` lists them with
  their titles. Pick the one whose memory fits the subagent's task, not necessarily yours.

Other options, only when the user asked for them or the task needs them:

- `--model M --effort E`: each model takes its own set of efforts (some none);
  `agy-subagent models` lists them. `--model gemini-4-neon-high` sets both. Omit them for agy's
  default model and that model's default effort.
- `--mode`: the subagent runs in agy's `auto` mode (edits and safe commands without asking,
  irreversible actions need approval). `plan` has it plan first; `default` asks per agy's
  permission settings.
- `--cwd DIR`, `--memory-workspace DIR`, `--memory-mode mainline|readonly`.
- `--approvals ask`: permission requests are pushed to you (answer with `agy-subagent answer`)
  instead of being declined.

For a long brief, pipe it: `agy-subagent start --name reviewer --memory none - <<'EOF' ... EOF`.

## Hear back

You do not wait, poll or sleep. The subagent reports to you by itself: a question that blocks
it, a finding, and the final answer of each turn arrive in your context marked "Updates from
agy subagents you started". If you have ended your turn by then, the update wakes you. Each
update arrives once, and updates that come close together arrive together. Routine progress does
not reach you by itself; status shows the latest when you need to look.

So after starting a subagent, carry on with other work, or end your turn if there is nothing
else to do.

## Continue

- `agy-subagent send reviewer "message"` answers a question or gives the subagent more work.
  If its turn is running the message joins that turn; otherwise it starts the next turn in the
  same agy conversation, with its context intact. Prefer this to a new subagent for follow-up
  work. `--model`/`--effort` on `send` switch the subagent from that message on.
- `agy-subagent list` shows your subagents with model, memory and context usage;
  `agy-subagent stop reviewer` ends one; `cancel` only interrupts its current turn.
- `agy-subagent result reviewer` prints a full final answer when an update was truncated;
  `events` shows what the subagent did.

Report to the user what the subagent found, not that it ran. Check its claims before you rely
on them: it worked from your brief alone.
