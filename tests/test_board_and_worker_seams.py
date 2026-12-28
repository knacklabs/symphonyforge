"""Checks that board_facts and worker stay under 900 lines and keep live monkeypatch seams."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from conftest import ROOT

STORY = "split-board-facts-and-worker"


def test_1_board_facts_and_worker_seams_stay_intact(tmp_path):
    modules = (
        "src/forge/workflows/board_facts.py",
        "src/forge/workflows/board_runs.py",
        "src/forge/workflows/worker.py",
        "src/forge/workflows/worker_brief.py",
    )
    sizes = {
        rel: (ROOT / rel).read_bytes().count(b"\n")
        for rel in modules
        if (ROOT / rel).is_file()
    }
    over = {rel: count for rel, count in sizes.items() if count > 900}
    assert not over, f"modules over 900 lines: {over}"

    script = r"""
import json, subprocess, sys
from pathlib import Path
from unittest import mock

import forge.board_facts as old_board_facts
import forge.worker as old_worker
from forge.workflows import board_facts, board_runs, worker, worker_brief

assert old_board_facts is board_facts
assert old_worker is worker

top = Path(sys.argv[1])
(top / "forge.toml").write_text('test_place = "ci"\ninterfaces = []\n', encoding="utf-8")

orig_cached = board_runs._cached
orig_run_failure = board_runs.run_failure
orig_design_context = worker_brief.design_context

# 1. Patching board_facts._cached intercepts replace_outdated_run.
seen_keys = []
def fake_cached(_top, name, _fetch, **_kwargs):
    seen_keys.append(name)
    return True

with mock.patch.object(board_facts, "_cached", side_effect=fake_cached):
    assert board_facts.replace_outdated_run(top, {"id": 42, "file": "forge.yml", "branch": "main"}) is True
    assert seen_keys == ["run-42-replacement"]
assert board_runs._cached is orig_cached

# 2. Patching board_facts.run_failure intercepts failed_schedules (both full and non-full paths).
run_failure_calls = []
def fake_run_failure(_top, run, _branch, *, full):
    run_failure_calls.append((run["id"], full))
    return {"jobs": ["patched-job"], "tests": ["patched::test"], "outdated": False}

def run_directly(_top, _name, fetch, **_kwargs):
    return fetch(None)

payload = {
    "workflow_runs": [
        {
            "id": 101,
            "workflow_id": 1,
            "name": "Full suite",
            "path": ".github/workflows/forge.yml@main",
            "event": "schedule",
            "status": "completed",
            "conclusion": "failure",
            "html_url": "https://example.invalid/runs/101",
            "created_at": "2026-12-01T00:00:00Z",
        },
        {
            "id": 102,
            "workflow_id": 2,
            "name": "Other schedule",
            "path": ".github/workflows/other.yml@main",
            "event": "schedule",
            "status": "completed",
            "conclusion": "failure",
            "html_url": "https://example.invalid/runs/102",
            "created_at": "2026-12-01T00:00:00Z",
        },
    ]
}
fake_proc = subprocess.CompletedProcess([], 0, stdout=json.dumps(payload), stderr="")

with (
    mock.patch.object(board_facts, "_cached", side_effect=run_directly),
    mock.patch.object(board_facts, "run_failure", side_effect=fake_run_failure),
    mock.patch.object(board_facts.repo, "default_branch", return_value="main"),
    mock.patch.object(board_facts.repo, "config", return_value={"test_place": "ci"}),
    mock.patch.object(board_facts.repo, "run", return_value=fake_proc),
):
    rows = board_facts.failed_schedules(top)
assert sorted(run_failure_calls) == [(101, True), (102, False)], run_failure_calls
assert {r["id"]: r["jobs"] for r in rows} == {101: ["patched-job"], 102: ["patched-job"]}
assert board_runs.run_failure is orig_run_failure
assert board_runs._cached is orig_cached

# 3. Patching worker.design_context intercepts _brief.
brief_calls = []
def fake_design_context(*args, **kwargs):
    brief_calls.append((args, kwargs))
    return "PATCHED DESIGN CONTEXT", ""

import re
match = re.fullmatch(r"(?P<key>[A-Z]+-\d+)?(?:/(?P<task>[A-Z]+))?(?P<fix>[a-z-]+)?", "sample-fix")
assert match is not None
state = {"why": "Check seam", "done_when": "Seam holds", "fix_kind": "backend", "fix_kind_explicit": True}
with (
    mock.patch.object(worker, "design_context", side_effect=fake_design_context),
    mock.patch.object(worker.repo, "config", return_value={"interfaces": []}),
    mock.patch.object(worker.repo, "sample_data", return_value=False),
    mock.patch.object(worker.repo, "is_prototype", return_value=False),
    mock.patch.object(worker.task, "settings_allowed", return_value=False),
):
    brief, subject = worker._brief(match, top, state, [], [])
assert subject == "Check seam"
assert brief_calls
assert "PATCHED DESIGN CONTEXT" in brief
assert worker_brief.design_context is orig_design_context

# 4. Dropped worker.py bindings remain importable and patchable through both worker paths.
from forge.workflows.worker import (
    Callable as worker_callable,
    antigravity as worker_antigravity,
    claude_sdk as worker_claude_sdk,
    merge_timings as worker_merge_timings,
    run_usage as worker_run_usage,
    subprocess as worker_subprocess,
    uuid as worker_uuid,
)
for name, expected in (
    ("Callable", worker_callable),
    ("antigravity", worker_antigravity),
    ("claude_sdk", worker_claude_sdk),
    ("merge_timings", worker_merge_timings),
    ("run_usage", worker_run_usage),
    ("subprocess", worker_subprocess),
    ("uuid", worker_uuid),
):
    assert getattr(worker, name) is expected
    assert getattr(old_worker, name) is expected

sentinel_run = object()
with mock.patch.object(worker.subprocess, "run", sentinel_run):
    assert old_worker.subprocess.run is sentinel_run
assert old_worker.subprocess.run is worker_subprocess.run

sentinel_sdk = object()
with mock.patch.object(worker, "claude_sdk", sentinel_sdk):
    assert old_worker.claude_sdk is sentinel_sdk
assert old_worker.claude_sdk is worker_claude_sdk

print("seams ok")
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "seams ok"
