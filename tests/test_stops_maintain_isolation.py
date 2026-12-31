"""One conflicted story branch or failing stop update must not freeze the runner for the repo.

Test-audit:
1. Protects per-item error isolation inside `stops.maintain()` across classification (Loop 1),
   question delivery (Loop 2), and PR stop sharing (Loop 3), and confirms
   `runner_dispatch._scan_repo()` does not abort with `"Forge could not share a saved stop."`
   when one item fails.
2. Credible regressions that fail this test:
   - unisolated `story._plan()` / `_record()` `Refused` in `stops.maintain()` Loop 1 (pre-fix bug);
   - unisolated `runner_questions.deliver()` `Refused` / `CalledProcessError` in Loop 2;
   - unisolated `_owner_choices.share_stop()` `Refused` / `CalledProcessError` in Loop 3;
   - corrupting or clearing a failing item's saved `runner_stops` / `shared_stops` record;
   - omitting the failing item's error from `runner.log`.
3. Closest existing tests: `tests/test_next_survives_conflicted_state_record.py` (covers conflict
   markers in `.factory/.../*.json` during `forge next` / `--queue` / `--offline`, not
   `stops.maintain()` during runner passes) and `tests/test_runner_recovers_by_itself.py` (covers
   repo-level retry and transient errors, not per-item isolation in `stops.maintain()`).
4. No production seam needed; uses real Git worktrees, a real `git merge-file` conflict between
   `story/BROKEN-1` and `origin/story/BROKEN-1`, a real `gh` edge stub failing `pr list --head`
   for one fix and `pr edit` for another PR, and the real `forge` runner subprocess.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from test_close import env  # noqa: F401 -- pytest fixture import
from test_land import _agent, land  # noqa: F401 -- pytest fixture import
from test_lanes_agents import make_work
from test_runner_moves_approved_work_to_merge import (  # noqa: F401 -- pytest fixture import
    TWO_PART_PLAN,
    _install_multi_gh,
    _runner_log,
    _setup_two_part_story,
    _wait_for,
    runner_cleanup,
)
from test_runner_stops_one_item_and_tells_the_owner import _install_notifier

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


def test_1_stops_maintain_isolates_conflicted_story_and_failed_pr_share(land, tmp_path, monkeypatch):
    _install_multi_gh(land, tmp_path)
    _install_notifier(land)
    _agent(land)

    # 1) Real conflicted story branch (Loop 1 hits real repo.Refused in story._plan()).
    broken_story = "BROKEN-1"
    _make_conflicted_story(land, broken_story)

    # 2) Fix with an open owner stop question whose deliver() PR lookup fails (Loop 2 Refused).
    broken_q_item, broken_q_name = make_work(land.repo, "Broken question fix")
    broken_q_tree = tmp_path / broken_q_name
    q_state_rel = f".factory/fixes/{broken_q_item}.json"
    q_state = json.loads((broken_q_tree / q_state_rel).read_text("utf-8"))
    q_state["stop"] = {"wait_id": "q-1", "question": "Need owner choice?"}
    land.commit(broken_q_tree, q_state_rel, json.dumps(q_state, indent=2) + "\n", "Add open stop question")

    # Fail `gh pr edit` only for PR #2 (broken-pr-fix) so Loop 3 hits a real per-item Refused,
    # and fail `gh pr list --head fix/<broken_q_item>` so Loop 2 hits a real per-item Refused.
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

    # 3) Stopped fix whose PR edit fails (Loop 3 hits real repo.Refused in share_stop()).
    broken_pr_item, broken_pr_name = make_work(land.repo, "Broken PR share fix")
    broken_pr_tree = tmp_path / broken_pr_name
    land.repo.git("push", "-q", "-u", "origin", f"fix/{broken_pr_item}", cwd=broken_pr_tree)
    _write_pr(land.repo.bin, f"fix/{broken_pr_item}", 2)

    # 4) Healthy stopped fix whose classification AND PR stop publication must succeed.
    healthy_item, healthy_name = make_work(land.repo, "Healthy stopped fix")
    healthy_tree = tmp_path / healthy_name
    land.repo.git("push", "-q", "-u", "origin", f"fix/{healthy_item}", cwd=healthy_tree)
    healthy_pr_path = _write_pr(land.repo.bin, f"fix/{healthy_item}", 3)

    # 5) Unstopped fix that the runner must actually dispatch in the same scan pass.
    ready_item, _ = make_work(land.repo, "Ready fix")

    # Seed runner.json with an outdated record for BROKEN-1 (forcing _record() -> story._plan()),
    # plus manual stops for broken_pr_item and healthy_item with no runner_stops entries yet.
    stale_broken_record = {
        "branch": f"story/{broken_story}",
        "head": "0" * 40,
        "kind": "manual",
        "reason": "Existing saved stop.",
        "next_step": f"Run forge land {broken_story} when ready.",
        "retry_at": None,
        "recipient_login": None,
    }
    runner_json = land.repo.path / ".git" / "forge" / "runner.json"
    runner_json.parent.mkdir(parents=True, exist_ok=True)
    runner_json.write_text(json.dumps({
        "stopped": [broken_story, broken_pr_item, healthy_item],
        "told": {},
        "runner_stops": {broken_story: stale_broken_record},
        "shared_stops": {broken_story: stale_broken_record},
    }), "utf-8")

    # Record when the runner dispatches ready_item and parks broken_q_item with its question.
    dispatched = tmp_path / "dispatched-ready-fix"
    shim = land.repo.bin / "sitecustomize.py"
    with shim.open("a", encoding="utf-8") as out:
        out.write(f"""
if _s.argv[1:] == ['land', {broken_q_item!r}] and _o.environ.get('FORGE_RUNNER'):
    import json as _j
    _rpath, _ritem = _j.loads(_o.environ['_FORGE_LAND_RESULT'])
    _p.Path(_rpath).write_text(_j.dumps([_p.Path(_rpath).name, _ritem, 'owner', 'refusal', '', 'Need owner choice?\\nNext: forge next']), encoding='utf-8')
    print('Need owner choice?\\nNext: forge next', flush=True)
    _o._exit(1)
if _s.argv[1:] == ['land', {ready_item!r}] and _o.environ.get('FORGE_RUNNER'):
    _p.Path({dispatched.as_posix()!r}).write_text('dispatched', encoding='utf-8')
    print('Stopped: {ready_item} test dispatch complete.', flush=True)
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

    def log_text() -> str:
        return _runner_log(land)

    _wait_for(
        lambda: (
            dispatched.exists()
            and healthy_shared()
            and f"stop maintenance failed for {broken_story}:" in log_text()
            and f"stop maintenance failed for {broken_q_item}:" in log_text()
            and f"stop maintenance failed for {broken_pr_item}:" in log_text()
        ),
        timeout=60,
        detail=lambda: f"dispatched={dispatched.exists()} healthy_shared={healthy_shared()}\n{log_text()}\n{state()}",
    )

    saved = state()
    # Conflicted story's existing saved and shared stop records remain untouched.
    assert saved["runner_stops"][broken_story] == stale_broken_record
    assert saved["shared_stops"][broken_story] == stale_broken_record
    # Healthy stopped fix was classified and shared to its PR.
    assert saved["runner_stops"][healthy_item]["kind"] == "manual"
    assert saved["shared_stops"][healthy_item]["branch"] == f"fix/{healthy_item}"
    # Deliver failure on broken_q_item preserved its question record cleanly.
    assert saved["runner_stops"][broken_q_item]["question"]["id"] == "q-1"
    # PR edit failure on broken_pr_item was isolated without preventing healthy_item's share.
    assert saved["runner_stops"][broken_pr_item]["kind"] == "manual"
    assert broken_pr_item not in saved.get("shared_stops", {})
    # Runner log recorded all three isolated item errors and never aborted repo stop sharing.
    log = log_text()
    assert f"[runner] stop maintenance failed for {broken_story}:" in log
    assert f"plans/{broken_story}.md conflict" in log
    assert f"[runner] stop maintenance failed for {broken_q_item}:" in log
    assert f"[runner] stop maintenance failed for {broken_pr_item}:" in log
    assert "Forge could not share a saved stop." not in log
