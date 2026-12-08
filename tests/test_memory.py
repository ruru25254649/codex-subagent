from __future__ import annotations

import json

import pytest

from agy_subagent import api, store


def memory_reply(agy, job_id: str) -> dict:
    [event] = [e for e in agy.pushes(job_id) if e["type"] == "turn_completed"]
    return json.loads(event["final"].removeprefix("memory: "))


def test_a_profile_is_prepared_by_mem_and_injected_by_the_agy_hook(agy):
    view = api.start("MEMORY", memory_choice="review", linger=60)
    reply = memory_reply(agy, view["job"])
    assert reply["MEM_PROFILE"] == "review" and reply["MEM_AGY_HOOKS"] == "1"
    assert reply["MEM_EXPLICIT_PROFILE"] == "1" and reply["MEM_SESSION_ID"].startswith("ms-")
    prepare = [call for call in agy.mem_calls() if call[0] == "prepare"]
    assert prepare and prepare[0][:5] == ["prepare", "--client", "agy", "--profile", "review"]
    assert api.status(view["job"])["memory"] == "review"
    kinds = [e["type"] for e in api.events(view["job"])["events"]]
    assert "memory_ready" in kinds and "memory_injected" in kinds and "memory_missing" not in kinds


def test_none_gives_no_memory_and_drops_the_parents_own(agy, monkeypatch):
    for name, value in (("MEM_PROFILE", "default"), ("MEM_WORKSPACE", "/w"), ("MEM_SESSION_ID", "parent"),
                        ("MEMORY_FRAMEWORK_ROOT", "/old"), ("MEM_AGY_HOOKS", "1"), ("MEM_FROZEN_MANIFEST", "/m")):
        monkeypatch.setenv(name, value)
    view = api.start("MEMORY", memory_choice="none", linger=60)
    reply = memory_reply(agy, view["job"])
    assert set(reply.values()) == {None}
    assert agy.mem_calls() == []
    assert agy.logged("env") == [{"MEM_FROZEN_MANIFEST": "/m"}]  # A frozen policy still applies.
    assert api.status(view["job"])["memory"] == "none"


def test_inherit_takes_the_parents_profile_workspace_and_mode(agy, monkeypatch, tmp_path):
    monkeypatch.setenv("MEM_PROFILE", "default")
    monkeypatch.setenv("MEM_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("MEM_MODE", "readonly")
    monkeypatch.setenv("MEM_SESSION_ID", "the-parents-session")
    view = api.start("MEMORY", memory_choice="inherit", linger=60)
    reply = memory_reply(agy, view["job"])
    assert reply["MEM_PROFILE"] == "default" and reply["MEM_MODE"] == "readonly"
    assert reply["MEM_WORKSPACE"] == str(tmp_path)
    assert reply["MEM_SESSION_ID"] != "the-parents-session"
    [prepare] = [call for call in agy.mem_calls() if call[0] == "prepare"]
    assert ["--workspace", str(tmp_path)] == prepare[prepare.index("--workspace"):prepare.index("--workspace") + 2]


def test_inherit_without_a_memory_of_ones_own_is_refused(agy):
    with pytest.raises(api.ApiError, match="no memory profile to pass on"):
        api.start("x", memory_choice="inherit")


def test_unknown_profile_is_refused_with_the_choices(agy):
    with pytest.raises(api.ApiError, match="Choose one of: inherit, none, default, review"):
        api.start("x", memory_choice="nope")
    assert store.all_jobs() == []


def test_missing_agy_plugin_fails_the_job_before_agy_starts(agy, monkeypatch):
    monkeypatch.delenv("FAKE_AGY_MEM_PLUGIN")
    with pytest.raises(api.ApiError, match="agy plugin install"):
        api.start("x", memory_choice="review")
    assert agy.requests() == []
    monkeypatch.setenv("FAKE_AGY_MEM_PLUGIN", "disabled")
    with pytest.raises(api.ApiError, match="agy plugin enable mem-v4"):
        api.start("x", memory_choice="review")


def test_memory_that_was_not_injected_is_pushed_as_a_warning(agy, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_NO_INJECT", "1")
    view = api.start("hi", memory_choice="review", linger=60)
    events = []
    for _ in range(3):
        events += agy.pushes(view["job"], seconds=5)
        if any(e["type"] == "memory_missing" for e in events):
            break
    assert [e["type"] for e in events] == ["turn_completed", "memory_missing"]


def test_a_resumed_session_keeps_its_bound_profile(agy):
    view = api.start("MEMORY", memory_choice="review", linger=0.5)
    first = memory_reply(agy, view["job"])
    agy.settle(view["job"], "detached")
    api.send(view["job"], "MEMORY again")
    second = memory_reply(agy, view["job"])
    assert first["MEM_EXPLICIT_PROFILE"] == "1" and second["MEM_EXPLICIT_PROFILE"] is None
    assert second["MEM_PROFILE"] == "review"
    assert len([call for call in agy.mem_calls() if call[0] == "prepare"]) == 2


def test_profiles_are_listed_with_inherit_and_none(agy, monkeypatch):
    monkeypatch.setenv("MEM_PROFILE", "default")
    listing = api.memory_profiles()
    assert [p["id"] for p in listing["profiles"]] == ["default", "review", "none"]
    assert listing["inherit"] == "default"
