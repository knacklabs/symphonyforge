"""Pending-upgrade pin bypass scope and Antigravity ask_question backtick stripping."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from test_agy_resolve_recommended_prefix import _send_ask
from test_close import STORY_DOC, env  # noqa: F401 -- pytest fixture
from test_fix_when_the_installed_forge_differs_from_th import _calls, _uv
from test_land import land  # noqa: F401 -- pytest fixture
from test_resolve_prompt_exact_title_match import _prompt_from, _set_agy
from test_upgrade_pending import OLD, _pin_old

pytestmark = pytest.mark.platform
STORY = "FIX-PENDING-UPGRADE-PIN-SCOPE"

BACKTICK_STORY_DOC = STORY_DOC.replace(
    "| T1 | Save a basket |",
    "| T1 | `forge-cloud` connect, disconnect and status |",
)


def test_1_pending_upgrade_only_bypasses_main_pin_for_repo_wide_or_upgrade_item(repo, tmp_path):
    log = _uv(repo)
    main_old = "v0.0.2"
    version = _pin_old(repo)
    upgrade = f"upgrade-forge-to-{version.removeprefix('v').replace('.', '-')}"

    # Another fix worktree stays pinned to the earlier Forge version (OLD).
    other_tree = tmp_path / "repo-fix-other-item"
    repo.git("worktree", "add", "-q", "-b", "fix/other-item", str(other_tree), "main")
    assert (other_tree / "forge.toml").read_text(encoding="utf-8") == f'version = "{OLD}"\n'

    # Main upgrades once to a distinct older release while other-item keeps OLD.
    repo.write("forge.toml", f'version = "{main_old}"\n')
    repo.git("commit", "-q", "-am", "Upgrade Forge on main to an older release")
    repo.git("push", "-q", "origin", "main")
    assert (repo.path / "forge.toml").read_text(encoding="utf-8") == f'version = "{main_old}"\n'

    # An upgrade fix worktree waits on main with the installed Forge version.
    upgrade_tree = tmp_path / f"repo-fix-{upgrade}"
    repo.git("worktree", "add", "-q", "-b", f"fix/{upgrade}", str(upgrade_tree), "main")
    (upgrade_tree / "forge.toml").write_text(f'version = "{version}"\n', encoding="utf-8")
    repo.git("commit", "-q", "-am", "Upgrade Forge", cwd=upgrade_tree)

    # A repo-wide command (no target item) bypasses the older main pin and runs installed Forge.
    started = repo.forge("fix", "start", "Tidy the readme", "--done", "It reads well")
    assert started.returncode == 0, started.stderr
    assert f"Forge {version} runs here while the upgrade in fix {upgrade} waits for its merge." in started.stderr
    assert "Started fix tidy-the-readme" in started.stdout
    assert _calls(log) == []

    # A command targeting the upgrade fix itself also bypasses the older main pin.
    for_upgrade = repo.forge("close", upgrade)
    assert f"Forge {version} runs here while the upgrade in fix {upgrade} waits for its merge." in for_upgrade.stderr
    assert _calls(log) == []

    # A command targeting another item pinned to OLD delegates to OLD, not main's pin.
    for_other = repo.forge("close", "other-item")
    assert for_other.returncode == 3, for_other.stderr
    assert for_other.stdout == "the pinned release ran\n"
    assert (f"Forge {version} is installed, but this repo pins {OLD}, so {OLD} runs "
            "through uv.") in for_other.stderr

    # A command targeting another item with no local worktree delegates to main's pin through uv.
    for_remote = repo.forge("close", "missing-other-item")
    assert for_remote.returncode == 3, for_remote.stderr
    assert for_remote.stdout == "the pinned release ran\n"
    assert (f"Forge {version} is installed, but this repo pins {main_old}, so {main_old} runs "
            "through uv.") in for_remote.stderr
    assert _calls(log) == [
        {
            "args": ["tool", "run", "--from", f"symphony-forge=={OLD.removeprefix('v')}",
                     "forge", "close", "other-item"],
            "cwd": str(repo.path),
        },
        {
            "args": ["tool", "run", "--from", f"symphony-forge=={main_old.removeprefix('v')}",
                     "forge", "close", "missing-other-item"],
            "cwd": str(repo.path),
        },
    ]


def test_2_agy_ask_question_matches_backtick_title_with_stripped_prompt(land, tmp_path, monkeypatch):
    item, tree = land.start_approved_task(BACKTICK_STORY_DOC)
    state_path = tree / ".factory/stories/SHOP/tasks/T1.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    # Omit state["title"] so stop discovery reads the raw backticked task name from plans/SHOP.md.
    state.pop("title", None)
    state["stop"] = {
        "round": 2,
        "at": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
        "wait_id": "stop-backtick-title",
    }
    state["review"] = {
        "status": "findings",
        "findings": [{
            "title": "Edge case",
            "priority": "P1",
            "file": "app.py",
            "line": 1,
            "body": "Gain 4, Work 1, Harm 4\nCase: normal use - Example.",
        }],
        "dismissals": [],
    }
    state_path.write_text(json.dumps(state), encoding="utf-8")
    land.repo.git("add", "--", str(state_path.relative_to(tree)), cwd=tree)
    land.repo.git("commit", "-q", "--no-verify", "-m", "Seed backtick task stop", cwd=tree)

    conv = "conv-backtick-title"
    _set_agy(monkeypatch, conv)
    home = tmp_path / f"home-{conv}"
    log = home / f".gemini/antigravity-cli/brain/{conv}/.system_generated/logs/transcript_full.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    landed = land.repo.forge("land", item, cwd=land.repo.path)
    assert landed.returncode == 3, landed.stdout + landed.stderr
    prompt = _prompt_from(landed.stderr)
    assert "`" not in prompt
    assert "forge-cloud connect, disconnect and status" in prompt

    _send_ask(land.repo, log, conv, tree, 0, prompt,
              ["One more round", "Split", "Accept"], "Accept")
    resolved = land.close(item, "--resolve", "accept", "--reason", "Owner accepted", verify=False)
    assert resolved.returncode == 0, resolved.stderr
    assert json.loads(state_path.read_text(encoding="utf-8"))["stop"]["choice"] == "accept"
