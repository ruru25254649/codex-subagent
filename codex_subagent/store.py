"""The job store of Codex subagents: the shared store, with this kind's job IDs and state directory."""
from __future__ import annotations

from subagent_core import store as _core
from subagent_core.store import (
    ACTIVE_STATUSES, PLACEHOLDER_PARENT, StoreError, _read_json, _write_json, now, parent_key,
)


class Job(_core.Job):
    PREFIX = "cx-"
    STATE_ENV = "CODEX_SUBAGENT_STATE"
    STATE_DIR = "codex-subagent"


JOB_PREFIX = Job.PREFIX
state_root = Job.state_root
all_jobs = Job.all_jobs
jobs_of = Job.jobs_of
listener_lock = Job.listener_lock
has_jobs = Job.has_jobs
prune = Job.prune

__all__ = [
    "ACTIVE_STATUSES", "JOB_PREFIX", "PLACEHOLDER_PARENT", "Job", "StoreError", "_read_json", "_write_json",
    "all_jobs", "has_jobs", "jobs_of", "listener_lock", "now", "parent_key", "prune", "state_root",
]
