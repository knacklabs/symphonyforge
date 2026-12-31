"""One conflicted story branch or failing stop update must not freeze the runner for the repo.

Test-audit:
1. Protects per-item error isolation inside `stops.maintain()` across classification (Loop 1),
   question delivery (Loop 2), and PR stop sharing (Loop 3), confirms error details are logged
   alongside each failing item (including `CalledProcessError` stderr), and confirms
   `runner_dispatch._scan_repo()` continues delivering subsequent questions, sharing healthy
   stops, and dispatching unrelated story, task, and fix work after those failures.
2. Credible regressions that fail this test:
   - unisolated `story._plan()` `Refused` in `stops.maintain()` Loop 1 (pre-fix bug);
   - removing `subprocess.CalledProcessError` from Loop 1, Loop 2, or Loop 3 handlers;
   - replacing `continue` with `break` in Loop 2 (prevents `healthy_q_item` delivery);
   - dropping exception details or `CalledProcessError.stderr` in `_log_stop_error()`;
   - corrupting or clearing a failing item's saved `runner_stops` / `shared_stops` record;
   - dispatching unrelated work only before the failing items are parked or failing.
3. Closest existing tests: `tests/test_next_survives_conflicted_state_record.py` (covers conflict
   markers in `.factory/.../*.json` during `forge next` / `--queue` / `--offline`, not
   `stops.maintain()` during runner passes) and `tests/test_runner_recovers_by_itself.py` (covers
   repo-level retry and transient errors, not per-item isolation in `stops.maintain()`).
4. No production seam needed; uses real Git worktrees, a real `git merge-file` conflict between
   `story/BROKEN-1` and `origin/story/BROKEN-1`, a real unborn fix branch where
   `git rev-parse HEAD` exits 128, a `git` edge wrapper that fails `Q-FAIL-1`'s `branch --show-current`
   inside Loop 2 (`notify_stop`), a real `gh` edge stub failing `pr list --head` for one fix and
   `pr edit` for another PR, and the real `forge` runner subprocess.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

import pytest

from test_close import env  # noqa: F401 -- pytest fixture import
from test_land import _agent, land  # noqa: F401 -- pytest fixture import
from test_lanes_agents import make_work
from test_runner_moves_approved_work_to_merge import (  # noqa: F401 -- pytest fixture import
    TWO_PART_PLAN,
    _approve,
    _install_multi_gh,
    _runner_log,
    _setup_two_part_story,
    _wait_for,
    runner_cleanup,
)
from test_runner_stops_one_item_and_tells_the_owner import _install_notifier, _notices

from conftest import _install

STORY = "fix-stops-maintain-per-item-isolation"
pytestmark = pytest.mark.platform


def _make_conflicted_story(land, key: str = "BROKEN-1") -> Path:
    """Create a real story worktree whose local plan conflicts with origin/story/<key>."""
    folder = _setup_two_part_story(land, key=key, plan=TWO_PART_PLAN)
    rel = f"plans/{key}.md"
    remote_plan = TWO_PART_PLAN.replace("First part", "Remote part A")
    land.commit(folder, rel, remote_plan, f"Remote edit to {key}")
    land.repo.git("push", "-q", "origin", f"story/{key}", cwd=folder)
    land.repo.git("reset", "-q", "--hard", "HEAD~1", cwd=folder)
    local_plan = TWO_PART_PLAN.replace("First part", "Local part B")
    land.commit(folder, rel, local_plan, f"Local conflicting edit to {key}")
    return folder


def _write_pr(bin_dir: Path, branch: str, number: int) -> Path:
    path = bin_dir / f"pr-{branch.replace('/', '-')}.json"
    path.write_text(json.dumps({
        "number": number,
        "state": "OPEN",
        "body": "<!-- forge:begin -->\n<!-- forge:end -->",
        "headRefName": branch,
        "baseRefName": "main",
        "mergedAt": None,
        "mergeCommit": None,
        "mergedBy": None,
    }), "utf-8")
    return path


def _stop_sig(repo, item: str, tree: Path, *, is_story: bool = False) -> str:
    """Compute the parked notice signature using git and state file contents."""
    if is_story:
        state_rel = f".factory/stories/{item}/story.json"
        head = repo.git("log", "-1", "--format=%H", "--", f"plans/{item}.md", f"plans/{item}.read.md", state_rel, cwd=tree)
    else:
        state_rel = f".factory/fixes/{item}.json"
        head = repo.git("rev-parse", "HEAD", cwd=tree)
    state_text = (tree / state_rel).read_text("utf-8")
    payload = json.dumps([head, state_text, ""], sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _install_deliver_git_failure(land, tmp_path: Path, story_key: str, story_tree: Path) -> None:
    """Fail `git branch --show-current` inside Loop 2 (`notify_stop`) on every pass for `story_key`."""
    real_git = shutil.which("git")
    assert real_git, "git must be available on PATH"
    deliver_flag = tmp_path / "qfail-in-deliver"
    script = f"""#!{sys.executable}
import pathlib, subprocess, sys

args = sys.argv[1:]
target = pathlib.Path({json.dumps(story_tree.resolve().as_posix())})
cwd = pathlib.Path.cwd().resolve()
deliver_flag = pathlib.Path({json.dumps(deliver_flag.as_posix())})

# `runner_questions.source()` finishes with `git cat-file blob HEAD:plans/{story_key}.md`.
# Loop 1 follows `source()` with `git rev-parse HEAD`, which disarms the flag;
# Loop 2 (`deliver()`) follows `source()` with `notify_stop()` -> `git branch --show-current`.
# `stops.open_list()` never calls `git cat-file blob HEAD:plans/{story_key}.md`, so start eligibility is unaffected.
if cwd == target and args == ["cat-file", "blob", "HEAD:plans/{story_key}.md"]:
    deliver_flag.write_text("1", "utf-8")
elif cwd == target and args[:2] == ["rev-parse", "HEAD"] and deliver_flag.exists():
    deliver_flag.unlink()
elif cwd == target and args == ["branch", "--show-current"] and deliver_flag.exists():
    deliver_flag.unlink()
    sys.stderr.write("simulated git error delivering {story_key}\\n")
    sys.exit(1)

raise SystemExit(subprocess.call([{json.dumps(real_git)}, *args]))
"""
    _install(land.repo.bin, "git", script)


def test_1_stops_maintain_isolates_conflicted_story_and_failed_pr_share(land, tmp_path, monkeypatch, claude_payload):
    _install_multi_gh(land, tmp_path)
    notice_log = _install_notifier(land)
    _agent(land)

    # 1) Real conflicted story branch (Loop 1 hits real repo.Refused in story._plan()).
    broken_story = "BROKEN-1"
    _make_conflicted_story(land, broken_story)

    # 2) Story waiting for approval whose Loop 2 delivery hits a real nonzero git command
    #    (CalledProcessError in notify_stop -> repo.current_branch).
    broken_q_story = "Q-FAIL-1"
    qfail_tree = _setup_two_part_story(land, key=broken_q_story, plan=TWO_PART_PLAN)

    # 2b) Healthy story waiting for planning dispatch (_dispatch_plans -> planrun).
    ready_story = "READY-PLAN-1"
    _setup_two_part_story(land, key=ready_story, plan=TWO_PART_PLAN)

    # 2c) Healthy approved story whose first task is unstarted and runnable (_dispatch_ordered -> task start).
    ready_task_story = "READY-TASK-1"
    ready_task = f"{ready_task_story}/ONE"
    ready_task_plan = TWO_PART_PLAN.replace("First part lands", "Task story first part lands")
    ready_task_tree = _setup_two_part_story(land, key=ready_task_story, plan=ready_task_plan)

    # Keep all stories in plans/roadmap.json so later _setup_two_part_story writes do not drop earlier ones.
    land.commit(
        land.repo.path,
        "plans/roadmap.json",
        json.dumps({"items": [
            {"key": broken_story, "title": "Two-part story"},
            {"key": broken_q_story, "title": "Two-part story"},
            {"key": ready_story, "title": "Two-part story"},
            {"key": ready_task_story, "title": "Two-part story"},
        ]}),
        "Keep all stories on roadmap",
    )
    land.repo.git("push", "-q", "origin", "main")
    with monkeypatch.context() as approve_env:
        _approve(land, ready_task_tree, ready_task_plan, claude_payload, approve_env)

    # 3) Stopped fix on an unborn branch (Loop 1 hits real CalledProcessError in `git rev-parse HEAD`).
    broken_git_item, broken_git_name = make_work(land.repo, "Broken git fix")
    broken_git_tree = tmp_path / broken_git_name
    land.repo.git("update-ref", "-d", f"refs/heads/fix/{broken_git_item}", cwd=broken_git_tree)

    # 4) Fix with an open owner stop question whose PR lookup fails during Loop 3 (`share_stop()`
    #    raises real CalledProcessError with stderr; `deliver()` suppresses branch_pr errors).
    broken_q_item, broken_q_name = make_work(land.repo, "Broken question fix")
    broken_q_tree = tmp_path / broken_q_name
    q_state_rel = f".factory/fixes/{broken_q_item}.json"
    q_state = json.loads((broken_q_tree / q_state_rel).read_text("utf-8"))
    q_state["stop"] = {"wait_id": "q-1", "question": "Need owner choice?"}
    land.commit(broken_q_tree, q_state_rel, json.dumps(q_state, indent=2) + "\n", "Add open stop question")
    land.repo.git("push", "-q", "-u", "origin", f"fix/{broken_q_item}", cwd=broken_q_tree)

    # 5) Second healthy fix with an open owner stop question placed after Q-FAIL-1 so Loop 2 must
    #    continue past the delivery failure rather than breaking.
    healthy_q_item, healthy_q_name = make_work(land.repo, "Healthy question fix")
    healthy_q_tree = tmp_path / healthy_q_name
    hq_state_rel = f".factory/fixes/{healthy_q_item}.json"
    hq_state = json.loads((healthy_q_tree / hq_state_rel).read_text("utf-8"))
    hq_state["stop"] = {"wait_id": "q-2", "question": "Confirm healthy choice?"}
    land.commit(healthy_q_tree, hq_state_rel, json.dumps(hq_state, indent=2) + "\n", "Add healthy stop question")

    # Fail `gh pr edit` only for PR #2 (broken-pr-fix) so Loop 3 hits a real per-item Refused,
    # and fail `gh pr list --head fix/<broken_q_item>` so Loop 3 hits a real per-item CalledProcessError.
    gh = land.repo.bin / "gh"
    source = gh.read_text("utf-8")
    edit_marker = 'if args[:2] == ["pr", "edit"] and "--body-file" in args and len(args) > 2 and args[2].isdigit():'
    edit_hook = (
        edit_marker + '\n'
        '    if args[2] == "2":\n'
        '        answer("", 1, "simulated GitHub error on broken-pr-fix\\n")'
    )
    list_marker = 'if args[:2] == ["pr", "list"] and "--head" in args:'
    list_hook = (
        list_marker + '\n'
        f'    if args[args.index("--head") + 1] == "fix/{broken_q_item}":\n'
        f'        answer("", 1, "simulated GitHub error on {broken_q_item}\\n")'
    )
    assert edit_marker in source and list_marker in source
    gh.write_text(source.replace(edit_marker, edit_hook, 1).replace(list_marker, list_hook, 1), "utf-8")

    # 6) Stopped fix whose PR edit fails (Loop 3 hits real repo.Refused in share_stop()).
    broken_pr_item, broken_pr_name = make_work(land.repo, "Broken PR share fix")
    broken_pr_tree = tmp_path / broken_pr_name
    land.repo.git("push", "-q", "-u", "origin", f"fix/{broken_pr_item}", cwd=broken_pr_tree)
    _write_pr(land.repo.bin, f"fix/{broken_pr_item}", 2)

    # 7) Healthy stopped fix whose classification AND PR stop publication must succeed.
    healthy_item, healthy_name = make_work(land.repo, "Healthy stopped fix")
    healthy_tree = tmp_path / healthy_name
    land.repo.git("push", "-q", "-u", "origin", f"fix/{healthy_item}", cwd=healthy_tree)
    healthy_pr_path = _write_pr(land.repo.bin, f"fix/{healthy_item}", 3)

    # 8) Unstopped fix that the runner must dispatch only after stop maintenance handles the failures.
    ready_item, _ = make_work(land.repo, "Ready fix")

    # Seed runner.json before starting the runner so pass 1 hits all failing items before dispatching ready_item.
    stale_broken_record = {
        "branch": f"story/{broken_story}",
        "head": "0" * 40,
        "kind": "manual",
        "reason": "Existing saved stop.",
        "next_step": f"Run forge land {broken_story} when ready.",
        "retry_at": None,
        "recipient_login": None,
    }
    qfail_sig = _stop_sig(land.repo, broken_q_story, qfail_tree, is_story=True)
    broken_q_sig = _stop_sig(land.repo, broken_q_item, broken_q_tree)
    healthy_q_sig = _stop_sig(land.repo, healthy_q_item, healthy_q_tree)
    runner_json = land.repo.path / ".git" / "forge" / "runner.json"
    runner_json.parent.mkdir(parents=True, exist_ok=True)
    runner_json.write_text(json.dumps({
        "stopped": [broken_story, broken_git_item, broken_pr_item, healthy_item],
        "told": {
            broken_q_story: qfail_sig,
            broken_q_item: broken_q_sig,
            healthy_q_item: healthy_q_sig,
        },
        "stop_messages": {
            broken_q_story: [qfail_sig, f"The plan is ready for your approval.\nNext: forge story approve {broken_q_story}"],
            broken_q_item: [broken_q_sig, "Need owner choice?\nNext: forge next"],
            healthy_q_item: [healthy_q_sig, "Confirm healthy choice?\nNext: forge next"],
        },
        "runner_stops": {broken_story: stale_broken_record},
        "shared_stops": {broken_story: stale_broken_record},
    }), "utf-8")

    # Install the git edge failure after all setup git commands have completed.
    _install_deliver_git_failure(land, tmp_path, broken_q_story, qfail_tree)

    # Record when the runner dispatches ready_item, ready_story, and ready_task.
    dispatched = tmp_path / "dispatched-ready-fix"
    dispatched_story = tmp_path / "dispatched-ready-story"
    dispatched_task = tmp_path / "dispatched-ready-task"
    shim = land.repo.bin / "sitecustomize.py"
    with shim.open("a", encoding="utf-8") as out:
        out.write(f"""
if _s.argv[1:] == ['land', {ready_item!r}] and _o.environ.get('FORGE_RUNNER'):
    _p.Path({json.dumps(dispatched.as_posix())}).write_text('dispatched', encoding='utf-8')
    print('Stopped: {ready_item} test dispatch complete.', flush=True)
    _o._exit(1)
if _s.argv[1:2] == [{ready_story!r}] and any('planrun' in _a for _a in getattr(_s, 'orig_argv', ())) and _o.environ.get('FORGE_RUNNER'):
    _p.Path({json.dumps(dispatched_story.as_posix())}).write_text('dispatched', encoding='utf-8')
    print('Stopped: {ready_story} test dispatch complete.', flush=True)
    _o._exit(1)
if _s.argv[1:] == ['task', 'start', {ready_task!r}] and _o.environ.get('FORGE_RUNNER'):
    _p.Path({json.dumps(dispatched_task.as_posix())}).write_text('dispatched', encoding='utf-8')
    print('Stopped: {ready_task} test dispatch complete.', flush=True)
    _o._exit(1)
""")

    monkeypatch.setenv("FORGE_RUNNER_TICK", "0.05")
    monkeypatch.setenv("FORGE_RUNNER_PASS", "0.5")
    monkeypatch.delenv("FORGE_NO_RUNNER", raising=False)
    started = land.repo.forge("lanes")
    assert started.returncode == 0, started.stdout + started.stderr

    def state() -> dict:
        return json.loads(runner_json.read_text("utf-8")) if runner_json.exists() else {}

    def healthy_shared() -> bool:
        body = json.loads(healthy_pr_path.read_text("utf-8")).get("body", "")
        return "<!-- forge:runner-stop " in body

    def healthy_q_delivered() -> bool:
        record = state().get("runner_stops", {}).get(healthy_q_item, {})
        question = record.get("question") or {}
        notices = _notices(notice_log)
        return (
            question.get("first_accepted_at") is not None
            and any(healthy_q_item in " ".join(entry) for entry in notices)
        )

    def log_text() -> str:
        return _runner_log(land)

    _wait_for(
        lambda: (
            dispatched.exists()
            and dispatched_story.exists()
            and dispatched_task.exists()
            and f"[{ready_item}] " in log_text()
            and f"[{ready_story}] " in log_text()
            and f"[task start {ready_task}] " in log_text()
            and healthy_shared()
            and healthy_q_delivered()
            and f"stop maintenance failed for {broken_story}:" in log_text()
            and f"stop maintenance failed for {broken_git_item}:" in log_text()
            and f"stop maintenance failed for {broken_q_story}:" in log_text()
            and f"stop maintenance failed for {broken_q_item}:" in log_text()
            and f"stop maintenance failed for {broken_pr_item}:" in log_text()
        ),
        timeout=60,
        detail=lambda: (
            f"dispatched={dispatched.exists()} dispatched_story={dispatched_story.exists()} "
            f"dispatched_task={dispatched_task.exists()} healthy_shared={healthy_shared()} "
            f"healthy_q_delivered={healthy_q_delivered()}\n{log_text()}\n{state()}"
        ),
    )

    saved = state()
    # Conflicted story's existing saved and shared stop records remain untouched.
    assert saved["runner_stops"][broken_story] == stale_broken_record
    assert saved["shared_stops"][broken_story] == stale_broken_record
    # Unborn fix branch failed Loop 1 classification without leaving corrupt records behind.
    assert broken_git_item not in saved["runner_stops"]
    assert broken_git_item not in saved.get("shared_stops", {})
    # Failed delivery on Q-FAIL-1 did not record acceptance or block healthy_q_item delivery.
    assert saved["runner_stops"][broken_q_story]["question"]["first_accepted_at"] is None
    assert saved["runner_stops"][healthy_q_item]["question"]["id"] == "q-2"
    assert saved["runner_stops"][healthy_q_item]["question"]["first_accepted_at"] is not None
    assert any(healthy_q_item in " ".join(entry) for entry in _notices(notice_log))
    # Healthy stopped fix was classified and shared to its PR.
    assert saved["runner_stops"][healthy_item]["kind"] == "manual"
    assert saved["shared_stops"][healthy_item]["branch"] == f"fix/{healthy_item}"
    # Share failure on broken_q_item preserved its delivered question record cleanly.
    assert saved["runner_stops"][broken_q_item]["question"]["id"] == "q-1"
    assert broken_q_item not in saved.get("shared_stops", {})
    # PR edit failure on broken_pr_item was isolated without preventing healthy_item's share.
    assert saved["runner_stops"][broken_pr_item]["kind"] == "manual"
    assert broken_pr_item not in saved.get("shared_stops", {})
    # Runner log recorded every isolated failure with its item and corresponding error detail,
    # before ready_item, ready_story, and ready_task were dispatched, and never aborted repo stop sharing.
    log = log_text()
    lines = log.splitlines()
    expected_errors = {
        broken_story: f"plans/{broken_story}.md conflict",
        broken_git_item: "ambiguous argument 'HEAD'",
        broken_q_story: f"simulated git error delivering {broken_q_story}",
        broken_q_item: f"simulated GitHub error on {broken_q_item}",
        broken_pr_item: "simulated GitHub error on broken-pr-fix",
    }
    dispatch_positions = {
        ready_item: log.index(f"[{ready_item}] "),
        ready_story: log.index(f"[{ready_story}] "),
        ready_task: log.index(f"[task start {ready_task}] "),
    }
    for item, detail in expected_errors.items():
        prefix = f"[runner] stop maintenance failed for {item}:"
        matching = [line for line in lines if prefix in line and detail in line]
        assert matching, f"missing log line with {prefix!r} and {detail!r}\n{log}"
        error_pos = log.index(matching[0])
        for target, dispatch_pos in dispatch_positions.items():
            assert error_pos < dispatch_pos, f"{item} failed after {target} dispatched\n{log}"
    assert "Forge could not share a saved stop." not in log
