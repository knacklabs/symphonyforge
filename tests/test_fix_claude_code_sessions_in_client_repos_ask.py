"""forge sync never injects blanket Claude tool allows into .claude/settings.json (even under
access = "full", which applies at worker launch only), cleans up legacy Forge-installed allows on
upgrade, preserves client-owned permissions across edits, and keeps the deny hook in front."""
from __future__ import annotations

import json
import subprocess

from test_setup import _on_a_branch_with_forge_toml

STORY = "claude-code-sessions-in-client-repos-ask"
TOOLS = ["Bash", "Edit", "Write", "WebFetch", "WebSearch"]


def test_1_sync_merges_the_allow_list_keeps_the_client_s_own_and_blocks_first(repo, claude_payload):
    _on_a_branch_with_forge_toml(repo)
    repo.write("forge.toml", (repo.path / "forge.toml").read_text(encoding="utf-8") + 'access = "full"\n')
    repo.write(".claude/settings.json", json.dumps({
        "model": "opus",
        "permissions": {"allow": ["Bash(ls)", "Edit"], "deny": ["Read(./.env)"],
                        "defaultMode": "acceptEdits"}}))

    first = repo.forge("sync")
    assert first.returncode == 0, first.stderr
    path = repo.path / ".claude/settings.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    # Client permissions and settings stay intact; sync never injects blanket Bash/Write/WebFetch/WebSearch.
    assert settings["model"] == "opus"
    assert settings["permissions"] == {
        "allow": ["Bash(ls)", "Edit"],
        "deny": ["Read(./.env)"], "defaultMode": "acceptEdits"}

    synced = path.read_text(encoding="utf-8")
    second = repo.forge("sync")
    assert second.returncode == 0, second.stderr
    assert path.read_text(encoding="utf-8") == synced
    assert "Wrote .claude/settings.json" not in second.stdout

    # Client adds another permission while full access is enabled, then switches back to auto:
    # client rules stay intact and no blanket Forge permissions exist.
    settings["permissions"]["allow"].append("Bash(npm test)")
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    repo.write("forge.toml", (repo.path / "forge.toml").read_text(encoding="utf-8").replace('access = "full"\n', ""))
    reverted = repo.forge("sync")
    assert reverted.returncode == 0, reverted.stderr
    auto_settings = json.loads(path.read_text(encoding="utf-8"))
    assert auto_settings["permissions"] == {
        "allow": ["Bash(ls)", "Edit", "Bash(npm test)"],
        "deny": ["Read(./.env)"], "defaultMode": "acceptEdits"}

    # The deny hook still guards every Bash command, so a destructive one is blocked before
    # the allow list is consulted.
    [guard] = [hook["command"] for group in auto_settings["hooks"]["PreToolUse"]
               if group.get("matcher") == "Bash" for hook in group["hooks"]]
    payload = claude_payload("PreToolUse", "Bash", {"command": "rm -rf build"})
    blocked = subprocess.run(["sh", "-c", guard], cwd=repo.path, input=json.dumps(payload),
                             capture_output=True, text=True, timeout=60)
    assert blocked.returncode == 2 and blocked.stderr.startswith('Forge blocks "')


def test_2_sync_allows_the_tools_in_a_repo_with_no_settings(repo):
    _on_a_branch_with_forge_toml(repo)
    assert repo.forge("sync").returncode == 0
    path = repo.path / ".claude/settings.json"
    auto_settings = json.loads(path.read_text(encoding="utf-8"))
    assert "permissions" not in auto_settings
    # Enabling access = "full" still leaves .claude/settings.json free of blanket tool allows.
    repo.write("forge.toml", (repo.path / "forge.toml").read_text(encoding="utf-8") + 'access = "full"\n')
    assert repo.forge("sync").returncode == 0
    assert "permissions" not in json.loads(path.read_text(encoding="utf-8"))
    # Upgrading from an older Forge repo that had Forge hooks + Forge's 5-tool allow list strips it cleanly.
    upgraded = json.loads(path.read_text(encoding="utf-8"))
    upgraded["permissions"] = {"allow": list(TOOLS)}
    path.write_text(json.dumps(upgraded, indent=2) + "\n", encoding="utf-8")
    assert repo.forge("sync").returncode == 0
    assert "permissions" not in json.loads(path.read_text(encoding="utf-8"))
