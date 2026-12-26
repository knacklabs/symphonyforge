"""Prove Forge workers receive an allowlisted shell environment and never inherit host secrets.

Test-audit:
1. Protect the worker environment boundary: launching a real Forge Claude worker (`forge work`)
   must strip host cloud, publishing, Slack, GitHub, and custom secret tokens from the worker's
   environment while keeping required OS/toolchain/Forge variables and explicitly allowed
   non-secret variables listed in `FORGE_WORKER_ENV_ALLOW`.
2. Reverting `lane_state.worker_env()` back to `{**os.environ, ...}` or failing to block
   `UV_PUBLISH_TOKEN` / `FORGE_SLACK_BOT_TOKEN` fails this end-to-end test.
3. New; closest `tests/test_run_records.py` only asserts `FORGE_WORKER=1`, not secret stripping.
4. No test-only production seam; exercises the real `forge work` CLI against the existing
   Claude SDK stub boundary with an env capture hook in the stub file.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from test_worker import install_claude

pytestmark = pytest.mark.platform

STORY = "harden-slack-trust-and-worker-env"


def test_1_worker_receives_allowlisted_env_without_host_secrets(repo, gh, monkeypatch, tmp_path):
    install_claude(repo)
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
    repo.git("commit", "-q", "-m", "Configure claude worker")
    repo.git("push", "-q", "origin", "main")

    # Record the exact environment seen inside the launched Claude SDK worker process.
    captured = tmp_path / "worker-env.json"
    sdk_init = repo.bin / "claude_agent_sdk" / "__init__.py"
    source = sdk_init.read_text(encoding="utf-8")
    sdk_init.write_text(
        f"import json as _j, os as _o\n"
        f"open({json.dumps(str(captured))}, 'w', encoding='utf-8').write(_j.dumps(dict(_o.environ)))\n"
        + source,
        encoding="utf-8",
    )

    started = repo.forge(
        "fix", "start", "Verify worker env allowlist",
        "--done", "Worker receives only allowlisted env vars",
        "--slug", "env-check",
    )
    assert started.returncode == 0, started.stdout + started.stderr
    tree = repo.path.parent / f"{repo.path.name}-fix-env-check"

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA_FAKE_KEY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "super-secret-aws-value")
    monkeypatch.setenv("UV_PUBLISH_TOKEN", "pypi-secret-token")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_token")
    monkeypatch.setenv("GH_TOKEN", "gho_secret_token")
    monkeypatch.setenv("FORGE_SLACK_BOT_TOKEN", "xoxb-secret-slack")
    monkeypatch.setenv("FORGE_SLACK_APP_TOKEN", "xapp-secret-slack")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_secret")
    monkeypatch.setenv("CUSTOM_BUILD_FLAG", "enabled-by-allowlist")
    monkeypatch.setenv("FORGE_WORKER_ENV_ALLOW", "CUSTOM_BUILD_FLAG,STUB_*")

    worked = repo.forge("work", "env-check", cwd=tree)
    assert worked.returncode == 0, worked.stdout + worked.stderr
    assert captured.is_file(), "Worker process did not record its environment"
    seen = json.loads(captured.read_text(encoding="utf-8"))

    for secret in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "UV_PUBLISH_TOKEN",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "FORGE_SLACK_BOT_TOKEN",
        "FORGE_SLACK_APP_TOKEN",
        "STRIPE_SECRET_KEY",
        "FORGE_WORKER_ENV_ALLOW",
    ):
        assert secret not in seen, f"Sensitive host variable leaked to worker: {secret}"

    assert seen.get("FORGE_WORKER") == "1"
    assert seen.get("FORGE_TEST_CPUS")
    assert seen.get("PATH")
    assert seen.get("CUSTOM_BUILD_FLAG") == "enabled-by-allowlist"
