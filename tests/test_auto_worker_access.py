"""Prove Forge defaults workers to access = auto and enforces every auto/full security boundary.

Test-audit:
1. Protect the default-auto / explicit-full worker access contract end-to-end:
   - `forge sync` always keeps `.codex/config.toml` at `workspace-write` + `on-request` (never
     writing `danger-full-access` or `approval_policy = "never"`, even when `access = "full"` is
     set in `forge.toml`), and omits blanket Claude tool pre-allows under default `access = "auto"`.
   - Worker edits to `forge.toml` inside a worktree cannot escalate access to `full`; only the
     landed default branch or the operator's `forge.local.toml` opts workers into `access = "full"`.
   - Codex auto mode configures `sandbox = "workspace-write"`, `approvalPolicy = "on-request"`,
     `approvalsReviewer = "auto_review"` on both thread and turn requests, and grants both the
     common `.git` dir and the linked worktree's per-worktree gitdir in `writable_roots`.
   - Antigravity `auto` mode rejects escalated `delete`, out-of-checkout `execute`, and
     out-of-checkout or locationless `edit` permission requests while allowing in-checkout
     `edit`/`write`, `read`, and worktree `execute` commands.
   - Invalid `access` values in `forge.toml` or `forge.local.toml` are refused loudly.
2. Reverting any of these guardrails (writing `danger-full-access` to `.codex/config.toml`,
   reading `access` from the worker's checkout, dropping `approvalsReviewer = "auto_review"`,
   omitting the per-worktree gitdir, or rubber-stamping Antigravity delete/execute/outside-edit
   prompts) fails these tests.
3. New; closest `tests/test_fix_codex_config_full_access.py` only covers `.codex/config.toml` sync.
4. No test-only production seam; exercises real `forge sync` and `forge work` CLI commands against
   existing Claude, Codex, and Antigravity ACP stubs.
"""
from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from test_antigravity_build import setup as agy_setup
from test_codex_worker import _codex_repo, _sent
from test_story import worktree
from test_worker import calls, install_claude

pytestmark = pytest.mark.platform

STORY = "default-auto-worker-access"


def test_1_workers_default_to_auto_and_opt_in_to_full(repo, gh, monkeypatch, sdk_data):
    claude_log = install_claude(repo)
    version = repo.forge("--version").stdout.split()[-1]
    repo.write(
        "forge.toml",
        f'version = "{version}"\n'
        'workers = "claude"\n'
        'test = "pytest -q"\n'
        'models.build = { model = "sonnet", effort = "medium" }\n'
        'models.lite = { model = "sonnet", effort = "medium" }\n',
    )
    repo.git("add", "forge.toml")
    repo.git("commit", "-q", "-m", "Configure default auto access")
    repo.git("push", "-q", "origin", "main")

    # 1. Default sync writes workspace-write + on-request (never danger-full-access)
    #    and omits blanket Claude tool pre-allows.
    repo.git("checkout", "-qb", "fix/sync-auto")
    synced = repo.forge("sync")
    assert synced.returncode == 0, synced.stdout + synced.stderr
    codex_cfg = tomllib.loads((repo.path / ".codex/config.toml").read_text(encoding="utf-8"))
    assert codex_cfg["sandbox_mode"] == "workspace-write"
    assert codex_cfg["approval_policy"] == "on-request"
    claude_cfg = json.loads((repo.path / ".claude/settings.json").read_text(encoding="utf-8"))
    assert "permissions" not in claude_cfg

    # Even with explicit access = "full" in forge.toml, neither .codex/config.toml nor
    # .claude/settings.json gets blanket full-access settings committed (full access applies
    # at worker launch only).
    repo.write(
        "forge.toml",
        (repo.path / "forge.toml").read_text(encoding="utf-8") + 'access = "full"\n',
    )
    synced_full = repo.forge("sync")
    assert synced_full.returncode == 0, synced_full.stdout + synced_full.stderr
    codex_cfg_full = tomllib.loads((repo.path / ".codex/config.toml").read_text(encoding="utf-8"))
    assert codex_cfg_full["sandbox_mode"] == "workspace-write"
    assert codex_cfg_full["approval_policy"] == "on-request"
    claude_cfg_full = json.loads((repo.path / ".claude/settings.json").read_text(encoding="utf-8"))
    assert "permissions" not in claude_cfg_full

    # Restore main branch for worker tests.
    repo.git("checkout", "-f", "main")
    repo.git("branch", "-D", "fix/sync-auto")

    # 2. Invalid access value is refused loudly.
    (repo.path / "forge.local.toml").write_text('access = "yolo"\n', encoding="utf-8")
    bad = repo.forge("doctor")
    assert bad.returncode != 0
    assert "access must be one of" in bad.stderr + bad.stdout
    (repo.path / "forge.local.toml").unlink()

    # 3. Claude worker defaults to permission_mode = "auto"; editing forge.toml inside the
    #    worker's own worktree must NOT grant full access on the next round.
    started = repo.forge("fix", "start", "Verify auto access", "--done", "Checks auto and full access", "--slug", "access-check")
    assert started.returncode == 0, started.stdout + started.stderr
    tree = repo.path.parent / f"{repo.path.name}-fix-access-check"

    assert repo.forge("work", "access-check", cwd=tree).returncode == 0
    assert calls(claude_log)[-1]["options"]["permission_mode"] == "auto"

    (tree / "forge.toml").write_text('access = "full"\n' + (tree / "forge.toml").read_text("utf-8"), encoding="utf-8")
    assert repo.forge("work", "access-check", cwd=tree).returncode == 0
    assert calls(claude_log)[-1]["options"]["permission_mode"] == "auto"

    # Only the operator's forge.local.toml (or merged default branch) elevates worker launch access.
    (repo.path / "forge.local.toml").write_text('access = "full"\n', encoding="utf-8")
    assert repo.forge("work", "access-check", cwd=tree).returncode == 0
    assert calls(claude_log)[-1]["options"]["permission_mode"] == "bypassPermissions"


def test_2_codex_worker_defaults_to_workspace_write_with_git_root_and_opts_into_full(
    repo, monkeypatch, sdk_data,
):
    folder, codex_log = _codex_repo(repo, monkeypatch, sdk_data)
    worktree_gitdir = Path(repo.git("rev-parse", "--path-format=absolute", "--git-dir", cwd=folder)).resolve()
    common_gitdir = (repo.path / ".git").resolve()
    assert worktree_gitdir != common_gitdir

    # Default auto mode: workspace-write + on-request + auto_review reviewer + both common and
    # per-worktree gitdirs in writable_roots (so git add / index.lock works in linked worktrees).
    built_auto = repo.forge("work", "BOARD/PAGE")
    assert built_auto.returncode == 0, built_auto.stdout + built_auto.stderr
    start = _sent(codex_log, "thread/start")[-1]
    turn = _sent(codex_log, "turn/start")[-1]
    assert (start["sandbox"], start["approvalPolicy"], start["approvalsReviewer"]) == (
        "workspace-write", "on-request", "auto_review",
    )
    assert (turn["approvalPolicy"], turn["approvalsReviewer"]) == ("on-request", "auto_review")
    assert start["config"]["sandbox_workspace_write.writable_roots"] == [
        str(common_gitdir),
        str(worktree_gitdir),
    ]

    # Explicit local opt-in to full access switches Codex to danger-full-access + user reviewer.
    (repo.path / "forge.local.toml").write_text('access = "full"\n', encoding="utf-8")
    built_full = repo.forge("work", "BOARD/PAGE")
    assert built_full.returncode == 0, built_full.stdout + built_full.stderr
    resume = _sent(codex_log, "thread/resume")[-1]
    turn_full = _sent(codex_log, "turn/start")[-1]
    assert (resume["sandbox"], resume["approvalPolicy"], resume["approvalsReviewer"]) == (
        "danger-full-access", "on-request", "user",
    )
    assert (turn_full["approvalPolicy"], turn_full["approvalsReviewer"]) == ("on-request", "user")
    assert "sandbox_workspace_write.writable_roots" not in resume["config"]


def test_3_antigravity_auto_permission_rejects_destructive_and_outside_requests(
    repo, gh, tmp_path, monkeypatch,
):
    log = agy_setup(repo, gh, monkeypatch)
    folder = worktree(repo, "task/BOARD-HELP")
    outside = tmp_path / "outside.txt"
    probes = [
        {"id": "read", "toolCall": {"toolCallId": "r1", "kind": "read"}},
        {"id": "edit_inside", "toolCall": {"toolCallId": "e1", "kind": "edit",
                                           "locations": [{"path": str(folder / "src/app.py")}]}},
        {"id": "edit_raw_inside", "toolCall": {"toolCallId": "e5", "kind": "edit",
                                               "rawInput": {"Path": str(folder / "src/raw.py")}}},
        {"id": "edit_outside", "toolCall": {"toolCallId": "e2", "kind": "edit",
                                            "locations": [{"path": str(outside)}]}},
        {"id": "edit_no_loc", "toolCall": {"toolCallId": "e3", "kind": "edit"}},
        {"id": "delete_inside", "toolCall": {"toolCallId": "d1", "kind": "delete",
                                             "locations": [{"path": str(folder / "src/app.py")}]}},
        {"id": "execute", "toolCall": {"toolCallId": "x1", "kind": "execute"}},
        {"id": "execute_inside", "toolCall": {"toolCallId": "x3", "kind": "execute",
                                              "rawInput": {"CommandLine": "git status"},
                                              "locations": [{"path": str(folder / "src")}]}},
        {"id": "execute_outside", "toolCall": {"toolCallId": "x2", "kind": "execute",
                                               "locations": [{"path": str(outside)}]}},
        {"id": "execute_outside_cwd", "toolCall": {"toolCallId": "x4", "kind": "execute",
                                                   "rawInput": {"CommandLine": "ls", "Cwd": str(tmp_path)}}},
        {"id": "execute_bypass", "toolCall": {"toolCallId": "x5", "kind": "execute",
                                              "rawInput": {"CommandLine": "git status", "BypassSandbox": True}}},
        {"id": "execute_cached_bypass",
         "update": {"toolCallId": "x6", "kind": "execute", "rawInput": {"BypassSandbox": True}},
         "toolCall": {"toolCallId": "x6"}},
        {"id": "cached_outside",
         "update": {"toolCallId": "e4", "kind": "edit", "locations": [{"path": str(outside)}]},
         "toolCall": {"toolCallId": "e4"}},
    ]
    monkeypatch.setenv("STUB_AGY_COMMIT", "1")
    monkeypatch.setenv("STUB_AGY_PERMISSION_PROBES", json.dumps(probes))

    built = repo.forge("work", "BOARD/HELP")
    assert built.returncode == 0, built.stdout + built.stderr
    decisions = {entry["probe"]: entry["outcome"] for entry in calls(log) if "probe" in entry}
    assert decisions == {
        "read": {"outcome": "selected", "optionId": "yes"},
        "edit_inside": {"outcome": "selected", "optionId": "yes"},
        "edit_raw_inside": {"outcome": "selected", "optionId": "yes"},
        "edit_outside": {"outcome": "selected", "optionId": "no"},
        "edit_no_loc": {"outcome": "selected", "optionId": "no"},
        "delete_inside": {"outcome": "selected", "optionId": "no"},
        "execute": {"outcome": "selected", "optionId": "yes"},
        "execute_inside": {"outcome": "selected", "optionId": "yes"},
        "execute_outside": {"outcome": "selected", "optionId": "no"},
        "execute_outside_cwd": {"outcome": "selected", "optionId": "no"},
        "execute_bypass": {"outcome": "selected", "optionId": "no"},
        "execute_cached_bypass": {"outcome": "selected", "optionId": "no"},
        "cached_outside": {"outcome": "selected", "optionId": "no"},
    }
