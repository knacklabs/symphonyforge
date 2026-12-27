"""Verify split runner and board_cto modules stay under 900 lines and keep monkeypatch seams.

Test-audit answers:
1. Protects the split Done-when contract: touched modules are <= 900 lines and existing public
   imports and monkeypatch seams work on both runner._loop and direct runner.RunnerLoop(...),
   as well as board_cto helpers.
2. Catches regressions where extracted submodules call local bindings directly and bypass patches
   applied to forge.workflows.runner / forge.runner or forge.workflows.board_cto.
3. Closest existing tests: tests/test_runner_batch_order.py (covers only runner._loop with
   _spawn/_write_json/_collect_output) and tests/test_rules.py::test_5_forge_stays_small
   (checks the 1,200-line ceiling, not 900 lines). Neither covers direct RunnerLoop construction,
   _lock_free/_retry_wait/_log_append seams, or board_cto internal helper seams.
4. Uses no test-only production seam; exercises the real original module imports.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

STORY = "SPLIT-RUNNER-BOARD-CTO-1"
ROOT = Path(__file__).resolve().parents[1]
SPLIT_MODULES = (
    "src/forge/workflows/runner.py",
    "src/forge/workflows/runner_loop.py",
    "src/forge/workflows/runner_dispatch.py",
    "src/forge/workflows/board_cto.py",
    "src/forge/workflows/board_cto_metrics.py",
)


def _run_py(script: str, cwd: Path, home: Path) -> dict:
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "PYTHONPATH": str(ROOT / "src"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    return json.loads(proc.stdout)


def test_1_runner_and_board_cto_modules_stay_under_900_lines() -> None:
    sizes = {}
    for rel in SPLIT_MODULES:
        path = ROOT / rel
        assert path.is_file(), f"missing split module: {rel}"
        sizes[rel] = path.read_bytes().count(b"\n")
    over = {rel: count for rel, count in sizes.items() if count > 900}
    assert not over, f"split modules over 900 lines: {over}"


def test_2_original_monkeypatch_seams_hold_for_runner_and_board_cto(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    script = r"""
import datetime as dt
import json
from pathlib import Path
from forge import runner
from forge.workflows import (
    board_cto,
    board_cto_metrics,
    runner as wf_runner,
    runner_dispatch,
    runner_loop,
)

assert runner is wf_runner
assert runner.RunnerLoop is runner_loop.RunnerLoop

calls = []
top = Path.cwd()
wake = top / "runner.wake"
wake.write_text("", encoding="utf-8")
info = top / "runner.json"
out = top / "child.log"
out.write_text("hello\n", encoding="utf-8")

orig_spawn = runner._spawn
orig_write_json = runner._write_json
orig_collect = runner._collect_output
orig_lock_free = runner._lock_free
orig_retry_wait = runner._retry_wait
orig_log_append = runner._log_append
orig_wake_mtime = runner._wake_mtime
orig_dep_dropped = runner._dependency_dropped
orig_source_mtime = runner._source_mtime
orig_install_lock = runner.install_lock
orig_allowed_repo = runner._allowed_repo
orig_machine = runner.machine
orig_version = runner.__version__

class FakeMachine:
    def _repos_file(self):
        calls.append("machine._repos_file")
        return top / "repos.json"
    def remembered(self):
        calls.append("machine.remembered")
        return [top]
    def entries(self):
        calls.append("machine.entries")
        return []

fake_repo_dir = top / "pinned-repo"
fake_repo_dir.mkdir()
(fake_repo_dir / "forge.toml").write_text('version = "9.9.9"\n', encoding="utf-8")

runner._spawn = lambda *a, **kw: (calls.append("spawn"), ("proc", out))[1]
runner._write_json = lambda path, data: calls.append(("write_json", data.get("polling")))
runner._collect_output = lambda t, item, p: (calls.append(("collect", item)), ["line"])[1]
runner._lock_free = lambda t, item, kind="land": (calls.append(("lock_free", item, kind)), False)[1]
runner._retry_wait = lambda count: (calls.append(("retry_wait", count)), 42.0)[1]
runner._log_append = lambda t, text: calls.append(("log_append", text.strip()))
runner._wake_mtime = lambda p: (calls.append("wake_mtime"), 7.0)[1]
runner._dependency_dropped = lambda t, item: (calls.append(("dep_dropped", item)), True)[1]
runner._source_mtime = lambda: 11.0
runner.install_lock = lambda: top / "install.lock"
runner._allowed_repo = lambda t: True
runner.machine = FakeMachine()
runner.__version__ = "9.9.9"

loop = runner.RunnerLoop(wake, info, {"pid": 1})
try:
    repos_file = loop.repos_file
    remembered, _, _, _ = loop._sync_repos_and_events(set(), 100.0)
    spawn_result = loop._spawn(top, "demo")
    loop.polling[(top, "demo")] = {"deadline": 1.0}
    loop.update_poll((top, "demo"), None)
    collected = loop._collect_output(top, "demo", out)
    locked = loop.lock_free_or_watch(top, "demo", "land")
    loop.schedule_item_retry((top, "demo"), 1, [], 100.0)
    retry_due = loop.retries[(top, "demo")]
    loop.fail_startable(top, 100.0, RuntimeError("boom"))
    dep_drop = runner._item_dropped(top, "demo")
    orig_collect(top, "demo", out)
    # _scan_repo must honor patched runner.__version__ (9.9.9) and reach stops.maintain
    # instead of returning early on version mismatch.
    orig_stops_path = runner_dispatch.stops._path
    orig_maintain = runner_dispatch.stops.maintain
    orig_retain = runner_dispatch.doctor.retain_local
    def fake_maintain(repo_top, utc_now, wake=False):
        calls.append(("version_passed_pin", repo_top.name))
        raise runner_dispatch.repo.Refused("stop after pin check", "continue")
    runner_dispatch.stops._path = lambda repo_top: repo_top / "stops.json"
    runner_dispatch.stops.maintain = fake_maintain
    runner_dispatch.doctor.retain_local = lambda repo_top: None
    try:
        loop._scan_repo(fake_repo_dir, [], 100.0, 100.0)
    finally:
        runner_dispatch.stops._path = orig_stops_path
        runner_dispatch.stops.maintain = orig_maintain
        runner_dispatch.doctor.retain_local = orig_retain
    # run_pass with pass_needed must call patched runner.machine.entries().
    loop.pass_needed.add(top)
    loop.repo_retries[top] = 9999.0
    loop.run_pass(set())
finally:
    loop.watches.close()
    loop.events.close()

# Direct submodule patch fallback when facade attribute is unchanged.
runner._retry_wait = orig_retry_wait
orig_dispatch_retry = runner_dispatch._retry_wait
runner_dispatch._retry_wait = lambda count: 99.0
try:
    fallback_wait = runner_dispatch._seam("_retry_wait", runner_dispatch._retry_wait)(0)
finally:
    runner_dispatch._retry_wait = orig_dispatch_retry

# Restore runner attributes.
runner._spawn = orig_spawn
runner._write_json = orig_write_json
runner._collect_output = orig_collect
runner._lock_free = orig_lock_free
runner._log_append = orig_log_append
runner._wake_mtime = orig_wake_mtime
runner._dependency_dropped = orig_dep_dropped
runner._source_mtime = orig_source_mtime
runner.install_lock = orig_install_lock
runner._allowed_repo = orig_allowed_repo
runner.machine = orig_machine
runner.__version__ = orig_version

# Verify board_cto helper monkeypatch seams through original board_cto imports.
cto_calls = []
fake_group = {
    "model": "m",
    "activity": "build",
    "billing": "api_key",
    "price_date": "2026-01-01",
    "attempts": 1,
    "unknown_attempts": 0,
    "tokens": {"uncached_input_tokens": 10},
}
board_cto._usage_groups = lambda events, published: (cto_calls.append("usage_groups"), [fake_group])[1]
board_cto._billable_tokens = lambda mapping: (cto_calls.append("billable_tokens"), 123)[1]
board_cto._has_measured_billable_tokens = lambda mapping: (cto_calls.append("has_measured"), True)[1]
board_cto._is_non_ai_review = lambda event: (cto_calls.append(("is_non_ai", event.get("id"))), event.get("skip", False))[1]
board_cto._model_billing = lambda groups: (cto_calls.append("model_billing"), "plan")[1]
board_cto._story_finished_at = lambda parent, st, ch: (
    cto_calls.append("story_finished_at"),
    dt.datetime(2026, 1, 2, tzinfo=dt.timezone.utc),
)[1]
class FakeRates:
    def estimate_cost(self, groups, *, has_legacy_unknown=False, include_non_api=False):
        cto_calls.append("usage_rates.estimate_cost")
        return {
            "usd": 7.5,
            "status": "estimated",
            "attempts": 1,
            "unknown_attempts": 0,
            "plan_attempts": 0,
        }
orig_usage_rates = board_cto.usage_rates
board_cto.usage_rates = FakeRates()

usage = board_cto._item_usage_summary([], {})
outcome = board_cto._single_review_outcome(
    [{"event": "review result", "id": "r1", "outcome": "clean", "skip": True},
     {"event": "review result", "id": "r2", "outcome": "blocked"}],
    [],
)
cost = board_cto._build_ai_cost([usage], [], [], False, 0, 1)
board_cto.usage_rates = orig_usage_rates
completed, _, _ = board_cto._story_metrics(
    top,
    {"items": [{"id": "S1", "kind": "story", "stage": "done", "children": []}]},
    (dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc), dt.datetime(2026, 1, 10, tzinfo=dt.timezone.utc)),
    {}, {}, {}, {}, {}, {}, {},
)

# Direct submodule patch fallback for board_cto_metrics.
orig_cto_groups = board_cto_metrics._ORIGINALS["_usage_groups"]
board_cto._usage_groups = orig_cto_groups
orig_sub_groups = board_cto_metrics._usage_groups
board_cto_metrics._usage_groups = lambda events, published: [fake_group]
try:
    cto_fallback = board_cto_metrics._item_usage_summary([], {})
finally:
    board_cto_metrics._usage_groups = orig_sub_groups

print(json.dumps({
    "spawn_result": [spawn_result[0], spawn_result[1].name],
    "repos_file": repos_file.name,
    "remembered": [p.name for p in remembered],
    "version_passed_pin": ["version_passed_pin", "pinned-repo"] in [list(c) if isinstance(c, tuple) else c for c in calls],
    "collected": collected,
    "locked": locked,
    "retry_due": retry_due,
    "dep_drop": dep_drop,
    "fallback_wait": fallback_wait,
    "calls_has_spawn": "spawn" in calls,
    "calls_has_machine_repos": "machine._repos_file" in calls,
    "calls_has_machine_remembered": "machine.remembered" in calls,
    "calls_has_machine_entries": "machine.entries" in calls,
    "calls_has_write_json": ["write_json", []] in [list(c) if isinstance(c, tuple) else c for c in calls],
    "calls_has_collect": ["collect", "demo"] in [list(c) if isinstance(c, tuple) else c for c in calls],
    "calls_has_lock_free": ["lock_free", "demo", "land"] in [list(c) if isinstance(c, tuple) else c for c in calls],
    "calls_has_retry_wait": ["retry_wait", 0] in [list(c) if isinstance(c, tuple) else c for c in calls],
    "calls_has_log_append": any(isinstance(c, tuple) and c[0] == "log_append" and "startable failed" in c[1] for c in calls),
    "calls_has_collect_log": any(isinstance(c, tuple) and c[0] == "log_append" and "[demo] hello" in c[1] for c in calls),
    "usage_tokens": usage["tokens"],
    "usage_measured": usage["measured"],
    "usage_cost_usd": usage["estimate"]["usd"],
    "cost_total_usd": cost["total_cost_usd"],
    "outcome": outcome,
    "model_billing": cost["by_model"][0]["billing"],
    "completed_stories": completed,
    "cto_calls": [list(c) if isinstance(c, tuple) else c for c in cto_calls],
    "cto_fallback_tokens": cto_fallback["tokens"],
}))
"""
    data = _run_py(script, tmp_path, home)
    assert data["spawn_result"] == ["proc", "child.log"]
    assert data["repos_file"] == "repos.json"
    assert data["remembered"] == [tmp_path.name]
    assert data["version_passed_pin"] is True
    assert data["collected"] == ["line"]
    assert data["locked"] is False
    assert data["retry_due"] == 142.0
    assert data["dep_drop"] is True
    assert data["fallback_wait"] == 99.0
    assert data["calls_has_spawn"] is True
    assert data["calls_has_machine_repos"] is True
    assert data["calls_has_machine_remembered"] is True
    assert data["calls_has_machine_entries"] is True
    assert data["calls_has_write_json"] is True
    assert data["calls_has_collect"] is True
    assert data["calls_has_lock_free"] is True
    assert data["calls_has_retry_wait"] is True
    assert data["calls_has_log_append"] is True
    assert data["calls_has_collect_log"] is True
    assert data["usage_tokens"] == 123
    assert data["usage_measured"] is True
    assert data["usage_cost_usd"] == 7.5
    assert data["cost_total_usd"] == 7.5
    assert data["outcome"] == "blocked"
    assert data["model_billing"] == "plan"
    assert data["completed_stories"] == 1
    assert "usage_groups" in data["cto_calls"]
    assert "billable_tokens" in data["cto_calls"]
    assert "has_measured" in data["cto_calls"]
    assert "usage_rates.estimate_cost" in data["cto_calls"]
    assert ["is_non_ai", "r1"] in data["cto_calls"]
    assert "model_billing" in data["cto_calls"]
    assert "story_finished_at" in data["cto_calls"]
    assert data["cto_fallback_tokens"] == 123
