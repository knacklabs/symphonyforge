"""Real background runner handles plan stops and queued PRs through typed land_outcome results."""
from __future__ import annotations

import json
import re

from test_close import env  # noqa: F401 -- pytest fixture
from test_land import _agent, land  # noqa: F401 -- pytest fixture
from test_runner_moves_approved_work_to_merge import (
    _install_batch_gh,
    _install_process_tracker,
    _runner_log,
    _start_runner_fix,
    _wait_for,
    runner_cleanup,
)
from test_runner_stops_one_item_and_tells_the_owner import _install_notifier
from test_terminal_approval import ready, setup

STORY = "use-typed-runner-outcomes-for-plan-stops"


def test_1_runner_uses_typed_outcomes_when_printed_banners_change(land, tmp_path, monkeypatch, runner_cleanup):
    """Real runner records plan approval stops and polls the specific queued PR when stdout banners vary."""
    repo = land.repo
    _install_batch_gh(land, tmp_path)
    _install_process_tracker(land, tmp_path)
    _install_notifier(land)

    # 1. Story waiting for owner approval: set up before _agent(land) so merge = "agent" stays active.
    setup(repo)
    _agent(land, 'merge = "agent"\ntest_place = "ci"\nchecks = ["forge-pr-check"]\n')
    ready(repo, "SHOP")

    # 2. Queued PR: capture its exact PR number before the runner enqueues and polls it.
    (repo.bin / "merge-queue-enabled").touch()
    _start_runner_fix(land, "queued-item", "queued.txt")
    closed = land.close("queued-item")
    assert closed.returncode == 0 and "Ready: queued-item " in closed.stdout, closed.stdout + closed.stderr
    match = re.search(r"/pull/(\d+)", closed.stdout)
    assert match, closed.stdout
    queued_pr_number = match.group(1)

    # Select child processes by orig_argv at the subprocess boundary, redirect fd 1 independently
    # of individual print() calls, and log plan starts on process startup.
    plan_runs_log = tmp_path / "plan-runs.log"
    sitecustom = repo.bin / "sitecustomize.py"
    existing_site = sitecustom.read_text(encoding="utf-8") if sitecustom.is_file() else ""
    sitecustom.write_text(
        existing_site
        + "\nimport atexit as _forge_test_atexit, os as _forge_test_os, sys as _forge_test_sys\n"
        + f"_PLAN_RUNS_LOG = {str(plan_runs_log)!r}\n"
        + "_ORIG_ARGV = tuple(getattr(_forge_test_sys, 'orig_argv', ()))\n"
        + "def _replace_stdout_stream(_msg):\n"
        + "    _orig_fd = _forge_test_os.dup(1)\n"
        + "    _null_fd = _forge_test_os.open(_forge_test_os.devnull, _forge_test_os.O_WRONLY)\n"
        + "    _forge_test_os.dup2(_null_fd, 1)\n"
        + "    _forge_test_os.close(_null_fd)\n"
        + "    def _emit():\n"
        + "        _forge_test_sys.stdout.flush()\n"
        + "        _forge_test_os.write(_orig_fd, _msg.encode('utf-8'))\n"
        + "        _forge_test_os.close(_orig_fd)\n"
        + "    _forge_test_atexit.register(_emit)\n"
        + "if 'SHOP' in _ORIG_ARGV and any('planrun' in a for a in _ORIG_ARGV):\n"
        + "    with open(_PLAN_RUNS_LOG, 'a', encoding='utf-8') as _f:\n"
        + "        _f.write('plan-start\\n')\n"
        + "    _replace_stdout_stream('Custom plan pause output for SHOP\\n')\n"
        + "elif 'queued-item' in _ORIG_ARGV and 'land' in _ORIG_ARGV:\n"
        + "    _replace_stdout_stream('Custom queue output for queued-item\\n')\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("FORGE_RUNNER_TICK", "0.05")
    monkeypatch.setenv("FORGE_RUNNER_PASS", "0.5")
    monkeypatch.setenv("FORGE_NETWORK_RETRY_WAIT", "0.05")
    monkeypatch.delenv("FORGE_NO_RUNNER", raising=False)
    assert repo.forge("lanes").returncode == 0

    def _queued_pr_polls_after_enqueue() -> int:
        calls = land.gh_calls()
        enqueue_idx = next(
            (i for i, call in enumerate(calls) if any("enqueuePullRequest" in part for part in call)),
            None,
        )
        if enqueue_idx is None:
            return 0
        return sum(
            1 for call in calls[enqueue_idx + 1:]
            if call[:3] == ["pr", "view", queued_pr_number]
        )

    # Wait for the runner to record SHOP's approval stop and enqueue queued-item.
    runner_state = repo.path / ".git" / "forge" / "runner.json"
    _wait_for(
        lambda: (
            runner_state.is_file()
            and "SHOP" in json.loads(runner_state.read_text(encoding="utf-8")).get("stop_messages", {})
            and "Custom queue output for queued-item" in _runner_log(land)
        ),
        timeout=60,
        detail=lambda: _runner_log(land),
    )

    # Wait for at least two observable post-stop queued-PR polls (subsequent runner passes)
    # to confirm both queued-PR polling and that SHOP's approval stop scheduled no retry.
    polls_at_stop = _queued_pr_polls_after_enqueue()
    _wait_for(
        lambda: _queued_pr_polls_after_enqueue() >= max(2, polls_at_stop + 2),
        timeout=30,
        detail=lambda: f"queued_pr={queued_pr_number} polls={_queued_pr_polls_after_enqueue()} calls={land.gh_calls()[-15:]}",
    )

    saved = json.loads(runner_state.read_text(encoding="utf-8"))
    _, stop_text = saved["stop_messages"]["SHOP"]
    assert "The plan is ready for your approval." in stop_text, stop_text
    assert "Next: forge next" in stop_text, stop_text
    assert "SHOP" not in (saved.get("recovery") or {}), saved
    assert plan_runs_log.read_text(encoding="utf-8").splitlines() == ["plan-start"]
    log = _runner_log(land)
    assert "Custom plan pause output for SHOP" in log, log
    assert "The plan for SHOP needs you." not in log
    assert "queued-item is queued on GitHub:" not in log
    assert "queued-item is queued on GitHub:" not in log
