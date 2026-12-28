"""Checks workqueue git-cache decoupling, 900-line split, monkeypatch seams, and queue docstrings."""
from __future__ import annotations

import ast
import os
import subprocess
import sys

from conftest import ROOT

STORY = "decouple-workqueue-git-cache"


def test_1_workqueue_git_cache_decoupling_split_and_seams():
    # Test-audit:
    # 1. Protects Done-when of decouple-workqueue-git-cache: workqueue.py no longer imports private
    #    _GIT_CACHE/_GIT_CACHE_LOCK from work_queue, workqueue.py and workqueue_eligibility.py stay
    #    <= 900 lines, existing legacy exports and monkeypatch seams remain intact, and all three
    #    queue module docstrings distinguish work_queue, workqueue, and file_queue.
    # 2. Regression: re-importing _GIT_CACHE/_GIT_CACHE_LOCK in workqueue.py, growing workqueue.py
    #    above 900 lines, dropping seam forwarding to workqueue_eligibility, or stripping queue
    #    module role docstrings fails this test (and fails on origin/main).
    # 3. Closest existing test: tests/test_board_and_worker_seams.py::test_1_board_facts_and_worker_seams_stay_intact;
    #    new file keeps workqueue decoupling separate from board_facts/worker checks.
    # 4. No test-only production seam; verifies public work_queue.git_cache_state() and module APIs.
    workqueue_path = ROOT / "src/forge/workflows/workqueue.py"
    eligibility_path = ROOT / "src/forge/workflows/workqueue_eligibility.py"
    work_queue_path = ROOT / "src/forge/workflows/work_queue.py"
    file_queue_path = ROOT / "src/forge/workflows/file_queue.py"

    for path in (workqueue_path, eligibility_path):
        assert path.is_file(), f"missing {path}"
        lines = path.read_bytes().count(b"\n")
        assert lines <= 900, f"{path.name} has {lines} lines (> 900)"

    tree = ast.parse(workqueue_path.read_text(encoding="utf-8"), filename=str(workqueue_path))
    private_cache_names = {"_GIT_CACHE", "_GIT_CACHE_LOCK"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("work_queue"):
            imported = {alias.name for alias in node.names}
            assert not (imported & private_cache_names), (
                f"workqueue.py still imports private cache symbols from work_queue: {imported & private_cache_names}"
            )
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "work_queue":
            assert node.attr not in private_cache_names, (
                f"workqueue.py directly accesses private work_queue.{node.attr}"
            )

    for path in (work_queue_path, workqueue_path, file_queue_path):
        doc = ast.get_docstring(ast.parse(path.read_text(encoding="utf-8"))) or ""
        for token in ("work_queue", "workqueue", "file_queue"):
            assert token in doc, f"{path.name} docstring should explain role relative to {token}"

    script = r"""
from pathlib import Path
from unittest import mock

import forge.work_queue as root_work_queue
import forge.workqueue as root_workqueue
from forge.workflows import work_queue, workqueue, workqueue_eligibility

assert root_workqueue is workqueue

# Public cache accessor returns the canonical shared cache and lock.
cache, lock = work_queue.git_cache_state()
assert cache is work_queue._GIT_CACHE
assert lock is work_queue._GIT_CACHE_LOCK
assert workqueue._GIT_CACHE is work_queue._GIT_CACHE
assert workqueue._GIT_CACHE_LOCK is work_queue._GIT_CACHE_LOCK
assert root_workqueue._GIT_CACHE is work_queue._GIT_CACHE
assert root_workqueue._GIT_CACHE_LOCK is work_queue._GIT_CACHE_LOCK

# Legacy re-exports resolve to canonical owners.
assert root_work_queue.blocked_story is workqueue.blocked_story
assert root_work_queue.story_blockers is workqueue.story_blockers
assert workqueue.start_eligibility is workqueue_eligibility.start_eligibility
assert workqueue.story_eligibility is workqueue_eligibility.story_eligibility
assert workqueue.incomplete_task_checkout is workqueue_eligibility.incomplete_task_checkout

# Monkeypatching workqueue seams forwards into workqueue_eligibility and restores cleanly.
orig_start = workqueue_eligibility.start_eligibility
orig_blocked = workqueue_eligibility.blocked_story
seen = []
fake_entry = workqueue.PartEligibility(
    item="STORY-1", story="STORY-1", part="", blockers=(), assignee=None, who="approver",
    can_start_manually=False, can_start_automatically=False, plan_wait=("Needs you", "Fix plan."),
)

def fake_start_eligibility(top, **kwargs):
    seen.append((top, kwargs))
    return workqueue.EligibilityPlan(parts=(fake_entry,))

with mock.patch.object(workqueue, "start_eligibility", side_effect=fake_start_eligibility):
    blockers = workqueue.story_blockers(Path("."), {}, ["STORY-1"], {}, set())
    assert blockers == {"STORY-1": fake_entry}
    assert len(seen) == 1
assert workqueue_eligibility.start_eligibility is orig_start
assert workqueue.start_eligibility is orig_start

sentinel = object()
with mock.patch.object(workqueue, "blocked_story", sentinel):
    assert workqueue_eligibility.blocked_story is sentinel
    assert root_workqueue.blocked_story is sentinel
assert workqueue_eligibility.blocked_story is orig_blocked
assert workqueue.blocked_story is orig_blocked

print("workqueue ok")
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "workqueue ok"
