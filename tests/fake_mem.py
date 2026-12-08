#!/usr/bin/env python3
"""A stand-in for memory-framework v4's `mem` CLI: `profiles --json` and `prepare --client codex|agy --json`.

Profiles come from $FAKE_MEM_PROFILES (comma-separated); every call is logged to $FAKE_MEM_LOG.
"""
import argparse
import json
import os
import sys

LOG = os.environ.get("FAKE_MEM_LOG")
if LOG:
    with open(LOG, "a") as handle:
        handle.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\n")

parser = argparse.ArgumentParser()
parser.add_argument("command")
parser.add_argument("--workspace")
parser.add_argument("--client")
parser.add_argument("--profile")
parser.add_argument("--mode")
parser.add_argument("--owner-pid")
parser.add_argument("--json", action="store_true")
arguments = parser.parse_args()
workspace = arguments.workspace or os.getcwd()
ids = [p for p in os.environ.get("FAKE_MEM_PROFILES", "default").split(",") if p]
if arguments.command == "profiles":
    print(json.dumps({"api_version": 4, "workspace": workspace, "store": workspace + "/.memory",
                      "profiles": [{"id": p, "title": f"{p} title", "built_in": p == "none", "stale": False}
                                   for p in ids + ["none"]]}))
elif arguments.command == "prepare":
    if arguments.profile not in ids:
        print(f"mem: unknown profile {arguments.profile}", file=sys.stderr)
        sys.exit(2)
    print(json.dumps({"api_version": 4, "store": workspace + "/.memory", "counts": {"entries": 3}, "env": {
        "MEM_API_VERSION": "4", "MEM_CLIENT": arguments.client, "MEM_GENERATION_ID": "g1", "MEM_MODE": arguments.mode or "mainline",
        "MEM_PROFILE": arguments.profile, "MEM_SESSION_ID": "ms-" + str(arguments.owner_pid),
        "MEM_SNAPSHOT": "/snap", "MEM_STATE_DIR": os.environ.get("MEM_STATE_DIR", "/state"), "MEM_WORKSPACE": workspace}}))
else:
    sys.exit(2)
