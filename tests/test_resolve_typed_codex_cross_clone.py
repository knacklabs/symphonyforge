"""Typed Codex resolve replies: null/empty agent_id, other branch, sibling clones, prerequisites.

Test-audit:
1. Protects the contract that Codex Default chat typed resolve replies record cleanly with
   null/empty agent_id or while an unrelated branch is checked out, verify and consume across
   sibling clones sharing the same origin (while keeping owner/session/replay/repo-isolation
   checks intact), and report missing hook/session/pin prerequisites when no exchange arrives.
2. Regressions: checking `"agent_id" in payload` instead of non-empty values, stamping
   `_item_here(top)` from an unrelated checked-out branch onto typed resolves, checking only
   one clone's `.git/forge/resolve-exchanges` store, or omitting missing hook/session/pin
   prerequisites from the no-match refusal message.
3. Closest existing tests: tests/test_ask_tool.py (single-clone typed resolve with no agent_id)
   and tests/test_resolve_mismatch_and_slack_thread_reply.py. Neither covers null/empty
   agent_id, recording from another checked-out branch, sibling-clone verify/consume/replay,
   or missing hook/session/pin prerequisite reporting.
4. Drives real `forge hook approval` and `forge close --resolve` subprocesses against real git
   clones with isolated HOME/XDG_CONFIG_HOME; no test-only production seams.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from conftest import Repo

STORY = "FORGE-RESOLVE-CODEX-CROSS-CLONE-1"


def _installed_version(bin_path: str) -> str:
    out = Repo(Path(bin_path).parent, bin_path).forge("--version").stdout.strip()
    return out.removeprefix("forge ").removeprefix("v")


def _init_bare_and_clone(bin_path: str, origin: Path, clone_dir: Path, *, seed: bool = False) -> Repo:
    if seed:
        seed_dir = origin.parent / f"{origin.stem}-seed"
        seed_dir.mkdir()
        r = Repo(seed_dir, bin_path)
        r.git("init", "-q", "--bare", str(origin))
        r.git("init", "-q", "-b", "main")
        r.git("config", "user.email", "owner@example.com")
        r.git("config", "user.name", "Owner")
        r.git("remote", "add", "origin", str(origin))
        version = _installed_version(bin_path)
        r.write("forge.toml", f'version = "v{version}"\ntools = "codex"\ntest = "true"\n')
        r.write("README.md", "# App\n")
        r.write(".codex/config.toml", "[features]\nhooks = true\n")
        r.write(
            ".codex/hooks.json",
            json.dumps({
                "hooks": {
                    "UserPromptSubmit": [{
                        "hooks": [{"type": "command", "command": "forge hook approval"}]
                    }]
                }
            }, indent=2) + "\n",
        )
        r.git("add", ".")
        r.git("commit", "-qm", "init")
        r.git("push", "-q", "-u", "origin", "main")
    r = Repo(clone_dir, bin_path)
    r.git("clone", "-q", str(origin), str(clone_dir), cwd=origin.parent)
    r.git("config", "user.email", "owner@example.com")
    r.git("config", "user.name", "Owner")
    return r


def _store_files(repo_path: Path) -> dict[str, dict]:
    store = repo_path / ".git" / "forge" / "resolve-exchanges"
    if not store.is_dir():
        return {}
    return {p.name: json.loads(p.read_text(encoding="utf-8")) for p in sorted(store.glob("*.json"))}


def _add_stopped_fix(repo: Repo, item: str, *, stop_at: str) -> None:
    repo.git("checkout", "-q", "-b", f"fix/{item}")
    repo.write(
        f".factory/fixes/{item}.json",
        json.dumps({
            "kind": "fix",
            "why": f"Fix {item}",
            "done_when": f"Done {item}",
            "branch": f"fix/{item}",
            "review": {"findings": [], "dismissals": [], "status": "blocked"},
            "stop": {"round": 2, "at": stop_at},
        }, indent=2) + "\n",
    )
    repo.write(f"{item}.txt", "ok\n")
    repo.git("add", ".")
    repo.git("commit", "-qm", f"Add stopped fix {item}")


def _typed_hook(repo: Repo, *, cwd: Path, session_id: str, turn_id: str, prompt: str, **extra):
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "cwd": cwd.as_posix(),
        "session_id": session_id,
        "turn_id": turn_id,
        "prompt": prompt,
        **extra,
    }
    return repo.forge("hook", "approval", input=json.dumps(payload), cwd=cwd)


def test_1_codex_typed_resolve_null_agent_id_other_branch_sibling_clones_and_prerequisites(
    tmp_path: Path, monkeypatch, repo: Repo,
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("FORGE_WORKER", raising=False)
    monkeypatch.delenv("FORGE_RUNNER", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-thr-1")

    origin = tmp_path / "origin.git"
    clone_a = _init_bare_and_clone(repo.bin, origin, tmp_path / "clone-a", seed=True)
    clone_b = _init_bare_and_clone(repo.bin, origin, tmp_path / "clone-b")
    other_origin = tmp_path / "other-origin.git"
    unrelated = _init_bare_and_clone(repo.bin, other_origin, tmp_path / "unrelated", seed=True)

    stop_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    _add_stopped_fix(clone_a, "alpha", stop_at=stop_at)
    _add_stopped_fix(clone_b, "beta", stop_at=stop_at)
    _add_stopped_fix(unrelated, "beta", stop_at=stop_at)

    # Register all three clones cleanly.
    for r in (clone_a, clone_b, unrelated):
        assert r.forge("next").returncode in (0, 1)

    # 1. Non-empty agent_id / agentId is still rejected; null/empty/whitespace records cleanly.
    before = set(_store_files(clone_a.path))
    for bad_extra in ({"agent_id": "sub-1"}, {"agentId": "sub-2"}):
        res = _typed_hook(
            clone_a, cwd=clone_a.path, session_id="codex-thr-1",
            turn_id=f"bad-{next(iter(bad_extra.values()))}",
            prompt="resolve beta accept", **bad_extra,
        )
        assert res.returncode == 0 and res.stdout == ""
    assert set(_store_files(clone_a.path)) == before

    # Record in clone_a while fix/alpha is checked out (unrelated branch) with null agent_id.
    rec_null = _typed_hook(
        clone_a, cwd=clone_a.path, session_id="codex-thr-1",
        turn_id="turn-null-agent", prompt="resolve beta accept", agent_id=None,
    )
    assert rec_null.returncode == 0 and "Recorded resolve confirmation" in rec_null.stdout, rec_null.stdout + rec_null.stderr

    # Replay of the exact same session+turn in sibling clone_b must be ignored.
    replay_b = _typed_hook(
        clone_b, cwd=clone_b.path, session_id="codex-thr-1",
        turn_id="turn-null-agent", prompt="resolve beta more", agent_id="",
    )
    assert replay_b.returncode == 0 and replay_b.stdout == "", replay_b.stdout
    assert _store_files(clone_b.path) == {}

    # Unrelated repo with a different origin cannot see or consume clone_a's exchange.
    unrel_refused = unrelated.forge("close", "beta", "--resolve", "accept", "--reason", "Wrong repo", cwd=unrelated.path)
    assert unrel_refused.returncode == 1 and "Cannot verify owner's resolve choice" in unrel_refused.stderr

    # Wrong session in clone_b is still refused.
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-thr-other")
    wrong_sess = clone_b.forge("close", "beta", "--resolve", "accept", "--reason", "Wrong session", cwd=clone_b.path)
    assert wrong_sess.returncode == 1 and "Cannot verify owner's resolve choice" in wrong_sess.stderr

    # Correct session in sibling clone_b verifies and consumes clone_a's exchange.
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-thr-1")
    ok_b = clone_b.forge("close", "beta", "--resolve", "accept", "--reason", "Typed in clone A", cwd=clone_b.path)
    assert ok_b.returncode == 0, ok_b.stdout + ok_b.stderr
    assert _store_files(clone_a.path), "expected exchange file in clone_a"
    assert all(rec.get("consumed") is True for rec in _store_files(clone_a.path).values())

    # Second close attempt in clone_b is refused (choice already recorded), and replaying
    # the consumed session+turn into clone_b for another stop is still ignored.
    second_b = clone_b.forge("close", "beta", "--resolve", "accept", "--reason", "Replay consume", cwd=clone_b.path)
    assert second_b.returncode == 1 and "already recorded" in second_b.stderr
    replay_consumed = _typed_hook(
        clone_b, cwd=clone_b.path, session_id="codex-thr-1",
        turn_id="turn-null-agent", prompt="resolve alpha accept",
    )
    assert replay_consumed.returncode == 0 and replay_consumed.stdout == ""
    assert _store_files(clone_b.path) == {}

    # Empty and whitespace agent_id also record cleanly.
    for idx, val in enumerate(("", "   ")):
        ok_empty = _typed_hook(
            clone_a, cwd=clone_a.path, session_id="codex-thr-1",
            turn_id=f"turn-empty-{idx}", prompt="resolve alpha accept", agent_id=val,
        )
        assert ok_empty.returncode == 0 and "Recorded resolve confirmation" in ok_empty.stdout, ok_empty.stdout

    # 2. Missing hook/config prerequisites are reported when no resolve exchange arrives.
    diag_clone = _init_bare_and_clone(repo.bin, other_origin, tmp_path / "diag-clone")
    _add_stopped_fix(diag_clone, "gamma", stop_at=stop_at)
    diag_clone.write(".codex/config.toml", "[features]\nhooks = false\n")
    diag_clone.write(".codex/hooks.json", json.dumps({"hooks": {}}, indent=2) + "\n")
    diag_clone.git("add", ".codex/config.toml", ".codex/hooks.json")
    diag_clone.git("commit", "-qm", "Break hook prerequisites")

    monkeypatch.setenv("CODEX_THREAD_ID", "codex-thr-diag")
    missing = diag_clone.forge("close", "gamma", "--resolve", "accept", "--reason", "No hook", cwd=diag_clone.path)
    assert missing.returncode == 1
    assert "UserPromptSubmit" in missing.stderr, missing.stderr
    assert "hooks = true" in missing.stderr, missing.stderr

    # Mismatched forge.toml pin reports the pinned vs installed version before accepting resolve.
    diag_clone.write("forge.toml", 'version = "v0.0.1"\ntools = "codex"\ntest = "true"\n')
    diag_clone.git("add", "forge.toml")
    diag_clone.git("commit", "-qm", "Mismatch pin")
    pinned = diag_clone.forge("close", "gamma", "--resolve", "accept", "--reason", "Bad pin", cwd=diag_clone.path)
    assert pinned.returncode == 1
    assert "v0.0.1" in pinned.stderr, pinned.stderr

    # Missing active session id (whitespace CODEX_THREAD_ID) is reported explicitly.
    version = _installed_version(repo.bin)
    diag_clone.write("forge.toml", f'version = "v{version}"\ntools = "codex"\ntest = "true"\n')
    diag_clone.git("add", "forge.toml")
    diag_clone.git("commit", "-qm", "Restore pin")
    monkeypatch.setenv("CODEX_THREAD_ID", "   ")
    no_session = diag_clone.forge("close", "gamma", "--resolve", "accept", "--reason", "No session", cwd=diag_clone.path)
    assert no_session.returncode == 1
    assert "CODEX_THREAD_ID" in no_session.stderr, no_session.stderr
