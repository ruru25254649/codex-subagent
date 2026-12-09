"""Plain-text rendering of results, shared by the CLI and the MCP server."""
from __future__ import annotations


def job_text(view: dict) -> str:
    name = f" \"{view['name']}\"" if view.get("name") else ""
    effective = view.get("effective") or {}
    details = [f"home {view['home']}"] if view.get("home") else []
    if effective.get("model"):
        details.append(f"model {effective['model']}" + (f" ({effective['effort']})" if effective.get("effort") else ""))
    if effective.get("service_tier"):
        tier = effective["service_tier"]
        details.append(f"service tier {'standard' if tier == 'default' else tier}")
    if effective.get("mode"):
        details.append(f"mode {effective['mode']}")
    details.append(f"memory {view.get('memory') or 'none'}")
    if effective.get("compact_limit"):
        details.append(f"auto-compact at {effective['compact_limit']} tokens")
    usage = view.get("usage") or {}
    if usage.get("context_tokens"):
        window = f"/{usage['context_window']}" if usage.get("context_window") else ""
        details.append(f"context {usage['context_tokens']}{window} tokens")
    details.append(f"turns {view.get('turns', 0)}")
    lines = [f"{view['job']}{name}: {view['status']} - " + ", ".join(details)]
    if view.get("error"):
        lines.append(f"  error: {view['error']}")
    if view.get("meta"):
        lines.append("  meta: " + ", ".join(f"{key}={value}" for key, value in view["meta"].items()))
    live = view.get("live") or {}
    if view.get("status") in ("starting", "running") and live.get("last_event"):
        # What it is doing, from its journal: free, and current, unlike a progress note.
        lines.append(f"  activity: {live.get('tool_calls') or 0} tool calls so far; last at {live.get('last_event_at')}: "
                     f"{live['last_event']}")
    if live.get("last_progress"):
        lines.append(f"  progress ({live.get('last_progress_at')}): {live['last_progress']}")
    if view.get("undelivered_pushes"):
        lines.append(f"  {view['undelivered_pushes']} update(s) not read yet")
    for key in ("note", "delivery"):
        if view.get(key):
            lines.append(f"  {view[key]}")
    return "\n".join(lines)


def wait_text(value: dict) -> str:
    lines = [value["text"]] if value.get("text") else []
    lines += [job_text(view) for view in value.get("jobs") or []]
    working = value.get("working") or []
    if value.get("reason") == "timeout":
        lines.append("No news yet; still working: " + ", ".join(working) + ". You need not wait again: end your "
                     "turn, and the next update reaches you by itself.")
    elif working:
        lines.append("Still working: " + ", ".join(working) + ". Their next updates reach you by themselves.")
    return "\n".join(lines)


def profiles_text(value: dict) -> str:
    lines = [f"Memory store {value.get('store')} in {value.get('workspace')}:"]
    own = value.get("inherit")
    lines.append("- inherit: your own memory" + (f" (profile {own})" if own else " (you have none: not started by mclaude/mcodex/magy)"))
    lines.append("- none: no workspace memory")
    for profile in value.get("profiles") or []:
        if profile["id"] != "none":
            lines.append(f"- {profile['id']}: {profile['title']}")
    return "\n".join(lines)
