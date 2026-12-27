"""Real background runner handles plan stops and queued PRs through typed land_outcome results."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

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
from test_split_commands import _copy_forge
from test_terminal_approval import ready, setup

STORY = "use-typed-runner-outcomes-for-plan-stops"
ROOT = Path(__file__).resolve().parents[1]


def test_1_runner_uses_typed_outcomes_when_printed_banners_change(land, tmp_path, monkeypatch, runner_cleanup):
    """Real runner records plan approval stops and polls queued PRs without matching English stdout."""
    repo = land.repo
    _install_batch_gh(land, tmp_path)
    _install_process_tracker(land, tmp_path)
    _install_notifier(land)

    # 1. Story waiting for owner approval: set up before _agent(land) so merge = "agent" stays active.
    setup(repo)
    _agent(land, 'merge = "agent"\ntest_place = "ci"\nchecks = ["forge-pr-check"]\n')
    ready(repo, "SHOP")

    # 2. Queued PR: runner must extract the PR number from typed outcome.detail, not stdout text.
    (repo.bin / "merge-queue-enabled").touch()
    _start_runner_fix(land, "queued-item", "queued.txt")
    closed = land.close("queued-item")
    assert closed.returncode == 0 and "Ready: queued-item " in closed.stdout, closed.stdout + closed.stderr

    # Reword both printed banners in an isolated copy of Forge so stdout matching cannot work.
    package = _copy_forge(repo, tmp_path)
    for src_rel, dst_rel in (
        (".codex/skills/app-baseline/SKILL.md", "templates/skills/app-baseline/SKILL.md"),
        (".codex/skills/test-audit/SKILL.md", "templates/skills/test-audit/SKILL.md"),
        (".codex/skills/test-audit/NOTICE.md", "templates/skills/test-audit/NOTICE.md"),
        (".codex/skills/forge/fde.md", "templates/fde.md"),
        (".claude/skills/remote-approval/SKILL.md", "templates/skills/remote-approval/SKILL.md"),
    ):
        dest = package / dst_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / src_rel, dest)
    sitecustom = repo.bin / "sitecustomize.py"
    if sitecustom.is_file():
        sitecustom.write_text(
            sitecustom.read_text(encoding="utf-8").replace(
                (ROOT / "src").as_posix(), package.parent.as_posix()
            ),
            encoding="utf-8",
        )
    planrun_path = package / "workflows" / "planrun.py"
    planrun_text = planrun_path.read_text(encoding="utf-8")
    assert 'print(f"The plan for {key} needs you.\\n{question}")' in planrun_text
    planrun_path.write_text(
        planrun_text.replace(
            'print(f"The plan for {key} needs you.\\n{question}")',
            'print(f"Reworded plan pause for {key}.\\n{question}")',
        ),
        encoding="utf-8",
    )
    merge_path = package / "workflows" / "merge.py"
    merge_text = merge_path.read_text(encoding="utf-8")
    assert 'print(f"{item} is queued on GitHub: {pr[\'url\']}", flush=True)' in merge_text
    merge_path.write_text(
        merge_text.replace(
            'print(f"{item} is queued on GitHub: {pr[\'url\']}", flush=True)',
            'print(f"Reworded queue notice for {item}", flush=True)',
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("FORGE_RUNNER_TICK", "0.05")
    monkeypatch.setenv("FORGE_RUNNER_PASS", "0.5")
    monkeypatch.setenv("FORGE_NETWORK_RETRY_WAIT", "0.05")
    monkeypatch.delenv("FORGE_NO_RUNNER", raising=False)
    assert repo.forge("lanes").returncode == 0

    # Wait for the runner to record SHOP's approval stop and enqueue queued-item.
    runner_state = repo.path / ".git" / "forge" / "runner.json"
    _wait_for(
        lambda: (
            runner_state.is_file()
            and "SHOP" in json.loads(runner_state.read_text(encoding="utf-8")).get("stop_messages", {})
            and "Reworded queue notice for queued-item" in _runner_log(land)
        ),
        timeout=60,
        detail=lambda: _runner_log(land),
    )
    # Wait for the runner to poll the queued PR by its numeric PR ID (proving outcome.detail worked).
    _wait_for(
        lambda: any(
            call[:2] == ["pr", "view"] and len(call) >= 3 and call[2].isdigit()
            for call in land.gh_calls()
        ),
        timeout=30,
        detail=lambda: str(land.gh_calls()[-15:]),
    )
    saved = json.loads(runner_state.read_text(encoding="utf-8"))
    _, stop_text = saved["stop_messages"]["SHOP"]
    assert "The plan is ready for your approval." in stop_text, stop_text
    assert "Next: forge next" in stop_text, stop_text
    # Confirm planrun ran only once (no crash-retry loop).
    log = _runner_log(land)
    assert log.count("Reworded plan pause for SHOP.") == 1, log
    assert "The plan for SHOP needs you." not in log
    assert "queued-item is queued on GitHub:" not in log
