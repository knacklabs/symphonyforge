"""Prove Forge workers receive an allowlisted shell environment and never inherit host secrets.

Test-audit:
1. Protect the worker environment boundary across both Claude `forge work` and Codex non-work
   (`forge ask`, exercising `codex.py:554`):
   - host cloud, publishing, Slack, GitHub, registry-URL, Git-config, and unlisted variables
     are stripped from the worker process;
   - provider API keys are isolated per family (Claude gets only `ANTHROPIC_API_KEY`, Codex gets
     only `OPENAI_API_KEY`, never `GOOGLE_API_KEY` or cross-provider keys);
   - mandatory secret/prefix exclusions cannot be bypassed via `FORGE_WORKER_ENV_ALLOW`, while
     explicit non-secret variables listed there do pass through.
2. Reverting `lane_state.worker_env()`, sharing provider API keys across families, admitting broad
   `UV_`/`GIT_` prefixes, letting `FORGE_WORKER_ENV_ALLOW` bypass secret exclusions, or reverting
   `codex.py:554` back to `{**os.environ, ...}` fails this end-to-end test.
3. New; closest `tests/test_run_records.py` only asserts `FORGE_WORKER=1`, not secret stripping.
4. No test-only production seam; exercises real `forge work` and `forge ask` against the existing
   Claude SDK and Codex app-server stubs with env capture hooks in the stub scripts.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from test_codex_worker import _codex_repo
from test_worker import install_claude

pytestmark = pytest.mark.platform

STORY = "harden-slack-trust-and-worker-env"


def _seed_host_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA_FAKE_KEY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "super-secret-aws-value")
    monkeypatch.setenv("UV_PUBLISH_TOKEN", "pypi-secret-token")
    monkeypatch.setenv("UV_DEFAULT_INDEX", "https://aws:secret-token@codeartifact.example/simple/")
    monkeypatch.setenv("UV_INDEX_URL", "https://user:secret@pypi.internal.example/simple/")
    monkeypatch.setenv("UV_FIND_LINKS", "https://user:secret@wheels.internal.example/links/")
    monkeypatch.setenv("PIP_INDEX_URL", "https://aws:codeartifact-token@pypi.internal.example/simple/")
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", "https://aws:codeartifact-token@extra.internal.example/simple/")
    monkeypatch.setenv("PIP_FIND_LINKS", "https://user:secret@pip-links.internal.example/")
    monkeypatch.setenv("AZURE_STORAGE_KEY", "azure-storage-secret-key")
    monkeypatch.setenv("AZURE_STORAGE_CONNECTION_STRING", "DefaultEndpointsProtocol=https;AccountKey=secret;")
    monkeypatch.setenv("DOCKER_AUTH_CONFIG", '{"auths":{"registry.example":{"auth":"dXNlcjpwYXNz"}}}')
    monkeypatch.setenv("HTTP_PROXY", "http://alice:proxy-secret@proxy.internal:8080")
    monkeypatch.setenv("PIP_PROXY", "http://alice:pip-secret@proxy.internal:8080")
    monkeypatch.setenv("ALL_PROXY", "//alice:scheme-rel-secret@proxy.internal:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:8080")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,[::1]")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "AUTHORIZATION: basic c2VjcmV0")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_token")
    monkeypatch.setenv("GH_TOKEN", "gho_secret_token")
    monkeypatch.setenv("FORGE_SLACK_BOT_TOKEN", "xoxb-secret-slack")
    monkeypatch.setenv("FORGE_SLACK_APP_TOKEN", "xapp-secret-slack")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_secret")
    monkeypatch.setenv("UNLISTED_RANDOM_VAR", "should-not-leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-claude-only")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "gateway-claude-auth-token")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-claude-headless-token")
    monkeypatch.setenv("CLAUDE_CODE_CLIENT_KEY", "/tmp/client.key")
    monkeypatch.setenv("CLAUDE_CODE_CLIENT_KEY_PASSPHRASE", "super-secret-passphrase")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-codex-only")
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza-gcp-cloud-key")
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-gemini-only")
    monkeypatch.setenv("CUSTOM_BUILD_FLAG", "enabled-by-allowlist")
    # Attempt to override mandatory exclusions (exact and wildcard) alongside a legitimate non-secret variable.
    monkeypatch.setenv(
        "FORGE_WORKER_ENV_ALLOW",
        "UV_PUBLISH_TOKEN,AWS_SECRET_ACCESS_KEY,FORGE_SLACK_BOT_TOKEN,GOOGLE_API_KEY,"
        "UV_DEFAULT_INDEX,UV_INDEX_URL,UV_FIND_LINKS,PIP_INDEX_URL,PIP_EXTRA_INDEX_URL,"
        "AZURE_STORAGE_KEY,AZURE_STORAGE_CONNECTION_STRING,DOCKER_AUTH_CONFIG,ALL_PROXY,"
        "GIT_CONFIG_VALUE_0,UV_*,PIP_*,AZURE_*,DOCKER_*,GIT_*,CUSTOM_BUILD_FLAG,STUB_*",
    )


def _assert_common_secrets_stripped(seen: dict[str, str]) -> None:
    for secret in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "UV_PUBLISH_TOKEN",
        "UV_DEFAULT_INDEX",
        "UV_INDEX_URL",
        "UV_FIND_LINKS",
        "PIP_INDEX_URL",
        "PIP_EXTRA_INDEX_URL",
        "PIP_FIND_LINKS",
        "AZURE_STORAGE_KEY",
        "AZURE_STORAGE_CONNECTION_STRING",
        "DOCKER_AUTH_CONFIG",
        "HTTP_PROXY",
        "PIP_PROXY",
        "ALL_PROXY",
        "GIT_CONFIG_VALUE_0",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "FORGE_SLACK_BOT_TOKEN",
        "FORGE_SLACK_APP_TOKEN",
        "STRIPE_SECRET_KEY",
        "UNLISTED_RANDOM_VAR",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "FORGE_WORKER_ENV_ALLOW",
    ):
        assert secret not in seen, f"Sensitive or unlisted host variable leaked to worker: {secret}"
    assert seen.get("HTTPS_PROXY") == "http://proxy.internal:8080"
    assert seen.get("NO_PROXY") == "localhost,127.0.0.1,[::1]"
    assert seen.get("FORGE_WORKER") == "1"
    assert seen.get("FORGE_TEST_CPUS")
    assert seen.get("PATH")
    assert seen.get("CUSTOM_BUILD_FLAG") == "enabled-by-allowlist"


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

    captured = tmp_path / "claude-worker-env.json"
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

    _seed_host_env(monkeypatch)
    worked = repo.forge("work", "env-check", cwd=tree)
    assert worked.returncode == 0, worked.stdout + worked.stderr
    assert captured.is_file(), "Claude worker did not record its environment"
    seen = json.loads(captured.read_text(encoding="utf-8"))

    _assert_common_secrets_stripped(seen)
    assert seen.get("ANTHROPIC_API_KEY") == "sk-ant-claude-only"
    assert seen.get("ANTHROPIC_AUTH_TOKEN") == "gateway-claude-auth-token"
    assert seen.get("CLAUDE_CODE_OAUTH_TOKEN") == "oauth-claude-headless-token"
    assert seen.get("CLAUDE_CODE_CLIENT_KEY") == "/tmp/client.key"
    assert seen.get("CLAUDE_CODE_CLIENT_KEY_PASSPHRASE") == "super-secret-passphrase"
    assert "OPENAI_API_KEY" not in seen


def test_2_codex_non_work_turn_uses_allowlisted_env_and_isolates_provider_keys(
    repo, monkeypatch, sdk_data, tmp_path,
):
    _codex_repo(repo, monkeypatch, sdk_data, start_task=False)
    captured = tmp_path / "codex-ask-env.json"
    stub = repo.bin / "codex-app-server"
    lines = stub.read_text(encoding="utf-8").splitlines(keepends=True)
    lines.insert(
        1,
        f"import json as _j, os as _o\n"
        f"open({json.dumps(str(captured))}, 'w', encoding='utf-8').write(_j.dumps(dict(_o.environ)))\n",
    )
    stub.write_text("".join(lines), encoding="utf-8")

    _seed_host_env(monkeypatch)
    asked = repo.forge("ask", "Check the non-work Codex env", "--model", "gpt-6-sol", "--new")
    assert asked.returncode == 0, asked.stdout + asked.stderr
    assert captured.is_file(), "Codex ask process did not record its environment"
    seen = json.loads(captured.read_text(encoding="utf-8"))

    _assert_common_secrets_stripped(seen)
    assert seen.get("OPENAI_API_KEY") == "sk-openai-codex-only"
    for claude_secret in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_CLIENT_KEY",
        "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE",
    ):
        assert claude_secret not in seen, f"Claude credential leaked to Codex worker: {claude_secret}"
