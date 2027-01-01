"""Pending upgrades keep older item pins, and Antigravity resolve strips backticks in titles.

Test-audit:
1. Protects two contracts:
   - While an upgrade fix waits on the default branch, a command targeting another item whose
     worktree or branch pins an older Forge release delegates to that item's pinned release
     instead of bypassing the pin to run the installed Forge.
   - Antigravity ask_question --resolve verification strips markdown backticks when matching
     task/fix titles in both structured ("How should Forge handle ...") and free-form prompts.
2. Regressions:
   - Returning early with the installed Forge in check_pin whenever an upgrade fix waits on main,
     ignoring the targeted item's older worktree/branch pin (or delegating to main's pin instead
     of the targeted item's pin).
   - Rejecting an Antigravity ask_question resolve exchange when the model wraps a title or word
     in markdown backticks or when a task title contains backticks.
3. Closest existing tests: test_upgrade_pending.py and test_resolve_prompt_exact_title_match.py.
   Neither tests targeting an older-pinned item while an upgrade fix waits on main, nor
   matching Antigravity ask_question prompts with markdown backticks in titles.
4. Drives real forge CLI commands and the real Antigravity PreInvocation hook with no test seams.
"""
from __future__ import annotations

import json

from test_close import blocked, env, finding  # noqa: F401 -- pytest fixture
from test_close_holds_after_three_blocked_reviews import client_item
from test_resolve_prompt_exact_title_match import _record_agy_answer, _set_agy, _stop_fix
from test_upgrade_pending import OLD, _pin_old, _upgrade

STORY = "pending-upgrade-pin-scope"


def test_1_pending_upgrade_delegates_command_targeting_older_item_pin(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_PINNED_RUN", OLD)
    version = _pin_old(repo)
    _upgrade(repo, tmp_path, version)

    # Case 1: Other item checked out in a worktree pinning OLD (same as main).
    other = tmp_path / "repo-fix-other-fix"
    repo.git("worktree", "add", "-q", "-b", "fix/other-fix", str(other), "main")
    refused = repo.forge("close", "other-fix")
    assert refused.returncode == 1
    assert "waits for its merge" not in refused.stderr
    assert refused.stderr == (
        f"Forge {version} is installed, but this repo pins {OLD}.\n"
        f"Next: uv tool install symphony-forge=={OLD.removeprefix('v')}\n"
    )

    # Case 2: Branch-only item (no worktree) pinning a different older version (v0.0.2).
    other_old = "v0.0.2"
    monkeypatch.setenv("FORGE_PINNED_RUN", other_old)
    repo.git("checkout", "-q", "-b", "fix/branch-only-fix", "main")
    repo.write("forge.toml", f'version = "{other_old}"\n')
    repo.git("add", "forge.toml")
    repo.git("commit", "-q", "-m", "Pin v0.0.2 on branch-only fix")
    repo.git("checkout", "-q", "main")
    refused_branch = repo.forge("close", "branch-only-fix")
    assert refused_branch.returncode == 1
    assert "waits for its merge" not in refused_branch.stderr
    assert refused_branch.stderr == (
        f"Forge {version} is installed, but this repo pins {other_old}.\n"
        f"Next: uv tool install symphony-forge=={other_old.removeprefix('v')}\n"
    )

    # Control: Starting new work on main still runs the installed Forge while the upgrade waits.
    started = repo.forge("fix", "start", "Tidy the readme", "--done", "It reads well")
    assert started.returncode == 0, started.stderr
    assert "upgrade-forge" in started.stderr


def test_2_agy_resolve_matches_backticks_in_task_title(env, tmp_path, monkeypatch):
    client_item(env, tmp_path, False)
    item, where = env.start(
        "backtick-title",
        "fix/backtick-title",
        ".factory/fixes/backtick-title.json",
        {"kind": "fix", "why": "Fix `foo` handling in parser", "done_when": "Parser handles foo."},
        {"app.py": "print('hello')\n"},
    )
    _stop_fix(env, item, where)

    # Antigravity wraps the whole title and/or code word in markdown backticks.
    home = tmp_path / "agy-home"
    _set_agy(monkeypatch, "conv-backtick-title-1")
    _record_agy_answer(
        env.repo,
        monkeypatch,
        home,
        where,
        "conv-backtick-title-1",
        "How should Forge handle `Fix `foo` handling in parser`?",
        ["One more round", "Split", "Accept"],
        "Accept",
        idx=0,
    )
    accepted = env.close(item, "--resolve", "accept", "--reason", "Owner accepted", verify=False)
    assert accepted.returncode == 0, accepted.stderr
    state = json.loads((where / ".factory/fixes" / f"{item}.json").read_text(encoding="utf-8"))
    assert state["stop"]["choice"] == "accept"
