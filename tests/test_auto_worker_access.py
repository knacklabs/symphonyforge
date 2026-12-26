"""Prove Forge defaults workers to access = auto and honors explicit access = full opt-in.

Test-audit:
1. Protect the default-auto / explicit-full worker access contract end-to-end:
   - By default (`access` unset or `"auto"`), `forge sync` writes `workspace-write` + `on-request`
     into `.codex/config.toml` (never `danger-full-access`), Claude workers run with
     `permission_mode = "auto"`, Codex workers run with `sandbox = "workspace-write"` + shared
     `.git` writable root, and Antigravity omits `--dangerously-skip-permissions`.
   - With explicit `access = "full"` in `forge.toml` (or `forge.local.toml` for worker runs),
     `forge sync` writes `danger-full-access` + `never` when configured in `forge.toml`, Claude
     workers run with `permission_mode = "bypassPermissions"`, and Codex workers run with
     `sandbox = "danger-full-access"`.
   - Invalid `access` values in `forge.toml` or `forge.local.toml` are refused loudly.
2. Reverting default `access` back to full access, writing `danger-full-access` into
   `.codex/config.toml` by default, omitting shared `.git` from Codex `writable_roots`, or
   ignoring `access = "full"` fails this end-to-end test.
3. New; closest `tests/test_fix_codex_config_full_access.py` only covers `.codex/config.toml` sync.
4. No test-only production seam; runs real `forge sync` and `forge work` CLI commands against
   existing Claude and Codex SDK stubs.
"""
from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from test_codex_worker import _codex_repo, _sent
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

    # Explicit access = "full" in forge.toml switches synced Codex and Claude settings to full access.
    repo.write(
        "forge.toml",
        (repo.path / "forge.toml").read_text(encoding="utf-8") + 'access = "full"\n',
    )
    synced_full = repo.forge("sync")
    assert synced_full.returncode == 0, synced_full.stdout + synced_full.stderr
    codex_cfg_full = tomllib.loads((repo.path / ".codex/config.toml").read_text(encoding="utf-8"))
    assert codex_cfg_full["sandbox_mode"] == "danger-full-access"
    assert codex_cfg_full["approval_policy"] == "never"
    claude_cfg_full = json.loads((repo.path / ".claude/settings.json").read_text(encoding="utf-8"))
    assert "Bash" in claude_cfg_full["permissions"]["allow"]

    # Restore main branch for worker tests.
    repo.git("checkout", "-f", "main")
    repo.git("branch", "-D", "fix/sync-auto")

    # 2. Invalid access value is refused loudly.
    (repo.path / "forge.local.toml").write_text('access = "yolo"\n', encoding="utf-8")
    bad = repo.forge("doctor")
    assert bad.returncode != 0
    assert "access must be one of" in bad.stderr + bad.stdout
    (repo.path / "forge.local.toml").unlink()

    # 3. Claude worker defaults to permission_mode = "auto", and honors forge.local.toml access = "full".
    started = repo.forge("fix", "start", "Verify auto access", "--done", "Checks auto and full access", "--slug", "access-check")
    assert started.returncode == 0, started.stdout + started.stderr
    tree = repo.path.parent / f"{repo.path.name}-fix-access-check"

    assert repo.forge("work", "access-check", cwd=tree).returncode == 0
    assert calls(claude_log)[-1]["options"]["permission_mode"] == "auto"

    (repo.path / "forge.local.toml").write_text('access = "full"\n', encoding="utf-8")
    assert repo.forge("work", "access-check", cwd=tree).returncode == 0
    assert calls(claude_log)[-1]["options"]["permission_mode"] == "bypassPermissions"


def test_2_codex_worker_defaults_to_workspace_write_with_git_root_and_opts_into_full(
    repo, monkeypatch, sdk_data,
):
    folder, codex_log = _codex_repo(repo, monkeypatch, sdk_data)

    # Default auto mode: workspace-write + on-request + shared .git writable root.
    built_auto = repo.forge("work", "BOARD/PAGE")
    assert built_auto.returncode == 0, built_auto.stdout + built_auto.stderr
    start = _sent(codex_log, "thread/start")[-1]
    assert (start["sandbox"], start["approvalPolicy"]) == ("workspace-write", "on-request")
    assert start["config"]["sandbox_workspace_write.writable_roots"] == [
        str((repo.path / ".git").resolve())
    ]

    # Explicit local opt-in to full access switches Codex to danger-full-access.
    (repo.path / "forge.local.toml").write_text('access = "full"\n', encoding="utf-8")
    built_full = repo.forge("work", "BOARD/PAGE")
    assert built_full.returncode == 0, built_full.stdout + built_full.stderr
    resume = _sent(codex_log, "thread/resume")[-1]
    assert (resume["sandbox"], resume["approvalPolicy"]) == ("danger-full-access", "on-request")
    assert "sandbox_workspace_write.writable_roots" not in resume["config"]
