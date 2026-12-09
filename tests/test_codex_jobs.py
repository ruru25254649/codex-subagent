from __future__ import annotations

import threading
import time

import pytest

from codex_subagent import api, fmt, store
from codex_subagent.worker import NOTIFY_TOOL


def finish(job_id: str, timeout: float = 20) -> list[dict]:
    """Collect pushes until the job stops working."""
    pushes: list[dict] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = api.wait(job_id, timeout=5)
        pushes += [push["event"] for push in value["pushes"]]
        if not value["working"]:
            return pushes
    raise AssertionError("job kept working")


def test_start_returns_at_once_and_the_final_answer_is_pushed(codex):
    view = api.start("say hello", memory_choice="none", parent="parent-1", name="greeter")
    assert view["job"].startswith("cx-") and view["status"] == "running" and view["parent"] == "parent-1"
    (push,) = finish(view["job"])
    assert push["type"] == "turn_completed" and push["status"] == "completed" and push["final"] == "echo: say hello"
    assert push["usage"]["context_tokens"] == 1100 and push["usage"]["context_window"] == 258400
    status = api.status(view["job"])
    assert status["status"] == "idle" and status["turns"] == 1 and status["undelivered_pushes"] == 0
    assert api.result(view["job"])["final"] == "echo: say hello"
    start = codex.requests("thread/start")[0]
    assert start["codex_home"] == str(codex.home_dir / ".codex") and start["cwd"] == str(codex.cwd)
    assert start["params"]["dynamicTools"] == [NOTIFY_TOOL]
    assert "sandbox" not in start["params"] and "model" not in start["params"]  # The home's own settings apply.
    assert "# You are a subagent" in start["params"]["developerInstructions"]
    assert "item/agentMessage/delta" in codex.requests("initialize")[0]["params"]["capabilities"]["optOutNotificationMethods"]


@pytest.mark.parametrize("name", ["ABC", "codex-ABC", ".codex-ABC", "~/.codex-ABC"])
def test_home_names_select_the_matching_directory(codex, name):
    view = api.start("x", memory_choice="none", home=name, parent="p")
    assert view["home"] == "codex-ABC"
    finish(view["job"])
    assert codex.requests("thread/start")[0]["codex_home"] == str(codex.home_dir / ".codex-ABC")


def test_unknown_home_is_refused_with_the_available_ones(codex):
    with pytest.raises(api.ApiError, match=r"Codex home 'XYZ' does not exist .*Available: default, codex-ABC"):
        api.start("x", memory_choice="none", home="XYZ")
    assert [home["name"] for home in api.list_homes()["homes"]] == ["default", "codex-ABC"]
    assert not store.all_jobs()


def test_job_fails_when_codex_runs_in_another_home(codex, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_REPORT_HOME", "/somewhere/else")
    with pytest.raises(api.ApiError, match="Codex started in home /somewhere/else, not the selected"):
        api.start("x", memory_choice="none", home="ABC")
    assert not codex.requests("thread/start")


def test_model_effort_compact_limit_and_policies_reach_the_thread(codex):
    view = api.start(
        "x", memory_choice="none", model="fake-big", effort="high", compact_limit="400k", sandbox="read-only",
        approval_policy="never", config={"model_verbosity": "low"}, developer_instructions="EXTRA RULES", parent="p",
    )
    finish(view["job"])
    params = codex.requests("thread/start")[0]["params"]
    assert params["model"] == "fake-big" and params["sandbox"] == "read-only" and params["approvalPolicy"] == "never"
    assert params["config"] == {
        "model_verbosity": "low", "model_auto_compact_token_limit": 400000, "model_reasoning_effort": "high",
    }
    assert "EXTRA RULES" in params["developerInstructions"]
    assert api.status(view["job"])["effective"]["compact_limit"] == 400000


def test_subagents_run_at_the_standard_tier_whatever_the_home_sets(codex, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_HOME_TIER", "fast")
    view = api.start("x", memory_choice="none", parent="p")
    finish(view["job"])
    assert codex.requests("thread/start")[-1]["params"]["serviceTier"] == "default"
    status = api.status(view["job"])
    assert status["effective"]["service_tier"] == "default"
    assert "service tier standard" in fmt.job_text(status)


@pytest.mark.parametrize("choice,sent,effective", [
    ("fast", "fast", "priority"), ("standard", "default", "default"), ("home", None, "priority"),
])
def test_an_explicit_service_tier_is_kept(codex, monkeypatch, choice, sent, effective):
    monkeypatch.setenv("FAKE_CODEX_HOME_TIER", "fast")
    view = api.start("x", memory_choice="none", parent="p", service_tier=choice)
    finish(view["job"])
    assert codex.requests("thread/start")[-1]["params"].get("serviceTier") == sent
    assert api.status(view["job"])["effective"]["service_tier"] == effective


def test_a_service_tier_in_config_counts_as_explicit(codex):
    view = api.start("x", memory_choice="none", parent="p", config={"service_tier": "flex"})
    finish(view["job"])
    params = codex.requests("thread/start")[-1]["params"]
    assert "serviceTier" not in params and params["config"]["service_tier"] == "flex"
    assert api.status(view["job"])["effective"]["service_tier"] == "flex"
    with pytest.raises(api.ApiError, match="once"):
        api.start("x", memory_choice="none", parent="p", config={"service_tier": "flex"}, service_tier="fast")


def test_a_tier_codex_leaves_out_is_reported(codex):
    view = api.start("x", memory_choice="none", parent="p", service_tier="turbo")
    finish(view["job"])
    warnings = [e["message"] for e in api.events(view["job"])["events"] if e["type"] == "warning"]
    assert any("`turbo` is not advertised" in message for message in warnings)


def test_the_homes_own_developer_instructions_are_kept(codex, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_USER_INSTRUCTIONS", "USER HOME RULES")
    finish(api.start("x", memory_choice="none", parent="p")["job"])
    text = codex.requests("thread/start")[0]["params"]["developerInstructions"]
    assert text.index("USER HOME RULES") < text.index("# You are a subagent")


def test_model_and_effort_are_checked_against_codex(codex):
    with pytest.raises(api.ApiError, match="model 'nope' is not offered .* Available: fake-big, fake-default"):
        api.start("x", memory_choice="none", model="nope")
    with pytest.raises(api.ApiError, match="does not support effort 'low'. Supported: high"):
        api.start("x", memory_choice="none", model="fake-big", effort="low")
    view = api.start("x", memory_choice="none", model="nope", validate_model=False, parent="p")
    finish(view["job"])
    assert codex.requests("thread/start")[-1]["params"]["model"] == "nope"
    assert [model["model"] for model in api.models("ABC")["models"]] == ["fake-default", "fake-big"]


@pytest.mark.parametrize("value,expected", [("400k", 400000), (350000, 350000), ("1.2m", 1200000), (None, None)])
def test_token_counts(value, expected):
    assert api.parse_tokens(value) == expected


@pytest.mark.parametrize("value", ["lots", "12", True])
def test_bad_token_counts_are_refused(value):
    with pytest.raises(api.ApiError):
        api.parse_tokens(value)


def test_subagent_pushes_before_its_turn_ends(codex):
    view = api.start("SLOW NOTIFY:halfway there", memory_choice="none", parent="p")
    first = api.wait(view["job"], timeout=10)
    assert first["reason"] == "push" and first["working"] == [view["job"]]
    assert [(p["event"]["type"], p["event"]["kind"], p["event"]["message"]) for p in first["pushes"]] == [
        ("notify", "progress", "halfway there")]
    assert "reports progress: halfway there" in first["text"]
    assert api.inbox(job_id=view["job"])["pushes"] == []  # Each push is delivered once.
    assert api.send(view["job"], "carry on")["delivery"] == "steered the running turn"
    (done,) = finish(view["job"])
    assert done["final"] == "steered: carry on"
    assert codex.requests("turn/steer")[0]["params"]["expectedTurnId"] == "turn-1"
    journal = api.events(view["job"])["events"]
    assert [event["type"] for event in journal if event["push"]] == ["notify", "turn_completed"]
    assert {"message", "command", "steered", "turn_started", "started"} <= {event["type"] for event in journal}


def test_a_push_is_claimed_by_exactly_one_listener(codex):
    view = api.start("NOTIFY:one", memory_choice="none", parent="p")
    codex.settle(view["job"])
    job = store.Job(view["job"])
    assert len(job.pending_pushes()) == 2
    claimed: list[int] = []
    threads = [threading.Thread(target=lambda: claimed.append(len(job.claim_pushes()))) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(claimed) == [0] * 7 + [2]
    assert api.inbox("p", peek=True)["pushes"] == []


def test_follow_up_runs_in_the_same_thread(codex):
    view = api.start("first", memory_choice="none", parent="p")
    finish(view["job"])
    again = api.send(view["job"], "second")
    assert again["delivery"] == "started a new turn"
    (push,) = finish(view["job"])
    assert push["turn"] == 2 and push["final"] == "echo: second"
    assert len(codex.requests("thread/start")) == 1 and len(codex.requests("turn/start")) == 2
    assert api.result(view["job"], 1)["final"] == "echo: first"


def test_queued_message_waits_for_the_running_turn(codex):
    view = api.start("SLOW", memory_choice="none", parent="p")
    codex.settle(view["job"], "running")
    assert api.send(view["job"], "afterwards", queue=True)["delivery"] == "queued after the running turn"
    api.send(view["job"], "go")
    finals = [push["final"] for push in finish(view["job"])]
    assert finals == ["steered: go", "echo: afterwards"]


def test_cancel_interrupts_the_turn_and_keeps_the_job(codex):
    view = api.start("SLOW", memory_choice="none", parent="p")
    codex.settle(view["job"], "running")
    time.sleep(0.3)
    api.cancel(view["job"])
    (push,) = finish(view["job"])
    assert push["status"] == "interrupted"
    assert api.status(view["job"])["status"] == "idle"
    api.send(view["job"], "next")
    assert finish(view["job"])[0]["final"] == "echo: next"


def test_approval_requests_are_declined_unless_the_parent_is_asked(codex):
    view = api.start("APPROVAL", memory_choice="none", parent="p")
    assert finish(view["job"])[0]["final"] == "approval: decline"
    asked = api.start("APPROVAL", memory_choice="none", parent="p", approvals="ask")
    first = api.wait(asked["job"], timeout=10)
    (request,) = [push["event"] for push in first["pushes"]]
    assert request["type"] == "approval_request" and "rm -rf build" in request["summary"]
    assert "needs a decision (request r1)" in first["text"]
    api.answer(asked["job"], request["request"], "accept")
    assert finish(asked["job"])[0]["final"] == "approval: accept"


def test_idle_job_detaches_and_a_message_resumes_its_thread(codex):
    view = api.start("first", memory_choice="none", parent="p", linger=0.4)
    finish(view["job"])
    detached = codex.settle(view["job"], "detached")
    assert not store.Job(view["job"]).worker_alive()
    again = api.send(view["job"], "NOTIFY:back again")
    assert again["delivery"] == "resumed the Codex thread; the message starts a new turn"
    pushes = finish(view["job"])
    assert [push["type"] for push in pushes] == ["notify", "turn_completed"] and pushes[-1]["turn"] == 2
    (resume,) = codex.requests("thread/resume")
    assert resume["params"]["serviceTier"] == "default"
    assert resume["params"]["threadId"] == detached["thread"] and "dynamicTools" not in resume["params"]
    assert "# You are a subagent" in resume["params"]["developerInstructions"]


def test_stop_ends_the_worker_and_leaves_the_thread(codex):
    view = api.start("SLOW", memory_choice="none", parent="p")
    codex.settle(view["job"], "running")
    stopped = api.stop(view["job"])
    assert stopped["status"] == "stopped" and stopped["thread"]
    with pytest.raises(api.ApiError, match="is stopped; nothing to interrupt"):
        api.cancel(view["job"])


def test_codex_crash_is_pushed_as_a_failure(codex):
    view = api.start("CRASH", memory_choice="none", parent="p")
    (push,) = finish(view["job"])
    assert push["type"] == "failed" and "simulated crash" in push["error"] and push["during_turn"] is True
    status = api.status(view["job"])
    assert status["status"] == "failed" and "codex app-server exited" in status["error"]


def test_compaction_is_recorded_once_per_turn(codex):
    view = api.start("COMPACT", memory_choice="none", parent="p")
    finish(view["job"])
    assert [event["type"] for event in api.events(view["job"])["events"]].count("compacted") == 1


def test_killed_worker_is_reported_as_lost(codex):
    import os
    import signal
    view = api.start("SLOW", memory_choice="none", parent="p")
    codex.settle(view["job"], "running")
    os.kill(int(store.Job(view["job"]).read()["pid"]), signal.SIGKILL)
    codex.settle(view["job"], "lost")
    assert api.wait(view["job"], timeout=3)["reason"] == "no job is working"


def test_jobs_are_listed_per_parent_and_adoption_replaces_a_placeholder(codex, monkeypatch):
    mine = api.start("a", memory_choice="none", parent="conversation-1")
    other = api.start("b", memory_choice="none", parent="mcp-123-abc", host="mcp")
    finish(mine["job"])
    assert [view["job"] for view in api.list_jobs("conversation-1")["jobs"]] == [mine["job"]]
    assert len(api.list_jobs(everything=True)["jobs"]) == 2
    api.adopt(other["job"], "conversation-1", "agy")
    assert {view["job"] for view in api.list_jobs("conversation-1")["jobs"]} == {mine["job"], other["job"]}
    assert api.list_jobs("mcp-123-abc")["jobs"] == []
    with pytest.raises(api.ApiError, match="already belongs to parent conversation-1"):
        api.adopt(other["job"], "conversation-2")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conversation-9")
    assert api.detect_parent() == ("conversation-9", "agy")
    monkeypatch.setenv("CODEX_SUBAGENT_PARENT", "explicit")
    assert api.detect_parent()[0] == "explicit"


def test_bad_requests_are_refused_before_anything_starts(codex):
    for arguments, message in (
        ({"prompt": "  ", "memory_choice": "none"}, "prompt is empty"),
        ({"prompt": "x", "memory_choice": "none", "cwd": "/no/such/dir"}, "cwd is not a directory"),
        ({"prompt": "x", "memory_choice": "none", "sandbox": "open"}, "sandbox must be one of"),
        ({"prompt": "x", "memory_choice": None}, "choose the subagent's memory"),
        ({"prompt": "x", "memory_choice": "none", "memory_mode": "worktree"}, "memory_mode must be"),
        ({"prompt": "x", "memory_choice": "inherit"}, "you have no memory profile to pass on"),
        ({"prompt": "x", "memory_choice": "build"}, "unknown memory profile 'build' .* inherit, none, code-review, ops"),
    ):
        with pytest.raises(api.ApiError, match=message):
            api.start(**arguments)
    with pytest.raises(api.ApiError, match="unknown job"):
        api.status("cx-00000000")
    with pytest.raises(api.ApiError, match="unknown job"):
        api.status("../../etc")
    assert not store.all_jobs()


def test_old_finished_jobs_are_pruned_and_live_ones_kept(codex):
    import os
    old = api.start("old", memory_choice="none", parent="p", linger=0.3)
    finish(old["job"])
    codex.settle(old["job"], "detached")
    live = api.start("SLOW", memory_choice="none", parent="p")
    past = time.time() - 40 * 86400
    for job_id in (old["job"], live["job"]):
        os.utime(store.Job(job_id).dir / "job.json", (past, past))
    assert store.prune() == 1
    assert [view["job"] for view in api.list_jobs("p")["jobs"]] == [live["job"]]


def test_a_job_is_addressed_by_its_name_among_the_callers_jobs(codex, monkeypatch):
    theirs = api.start("SLOW", memory_choice="none", parent="someone-else", name="reviewer")
    monkeypatch.setenv("CODEX_SUBAGENT_PARENT", "me")
    first = api.start("one", memory_choice="none", name="reviewer")
    finish(first["job"])
    assert api.status("reviewer")["job"] == first["job"]
    time.sleep(1.1)  # Creation times have one-second resolution; the newest holder of a name wins.
    second = api.start("two", memory_choice="none", name="reviewer")
    finish(second["job"])
    assert api.send("reviewer", "more")["job"] == second["job"]
    assert finish("reviewer")[0]["final"] == "echo: more"
    assert api.resolve("reviewer", [first["job"]]) == first["job"]
    with pytest.raises(api.ApiError, match="none of your jobs has that name"):
        api.status("builder")
    journal = api.events(theirs["job"])["events"]  # Another parent's job of the same name was never touched.
    assert "steered" not in {event["type"] for event in journal}
