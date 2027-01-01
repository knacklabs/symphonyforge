"""The deny hook allows chained rm -rf on direct temp children while blocking unsafe targets."""
from __future__ import annotations

import json
from pathlib import Path

STORY = "FIX-DENY-CHAINED-TMP-RM"
DESTROY = "because it can destroy work that cannot be recovered."


def _check_all(repo, claude_payload, codex_payload, command: str, cwd: Path, *, allow: bool):
    for build in (claude_payload, codex_payload):
        payload = build("PreToolUse", "Bash", {"command": command}, cwd=cwd)
        result = repo.forge("hook", "deny", input=json.dumps(payload))
        if allow:
            assert (result.returncode, result.stderr) == (0, ""), command
        else:
            assert result.returncode == 2 and DESTROY in result.stderr, command
    agy_payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
    agy = repo.forge("hook", "deny", input=json.dumps(agy_payload))
    assert agy.returncode == 0, command
    data = json.loads(agy.stdout)
    if allow:
        assert data == {"decision": "allow"}, command
    else:
        assert data["decision"] == "deny" and DESTROY in data["reason"], command


def test_1_chained_rm_rf_allows_direct_temp_children_and_blocks_escapes(
    repo, claude_payload, codex_payload, tmp_path, monkeypatch
):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (scratch / "outside-link").symlink_to(outside_dir)
    monkeypatch.setenv("TMPDIR", str(scratch))
    tmpdir = scratch.as_posix()
    outside = Path(__file__).resolve().parent

    allowed = (
        "pg_ctl -D /tmp/pg-test-123 stop && rm -rf /tmp/pg-test-123",
        "cmd; rm -rf /tmp/pg-test-123",
        "cmd || rm -rf /tmp/pg-test-123",
        "git status && rm -rf /tmp/a",
        "(rm -rf /tmp/a)",
        "pg_ctl -D /private/tmp/pg-test-123 stop && rm -rf /private/tmp/pg-test-123",
        f"pg_ctl stop && rm -rf {tmpdir}/pg-test-123",
        f"pg_ctl stop && rm -fr -- {tmpdir}/pg-test-123 /tmp/pg-test-456",
        "pg_ctl stop && /bin/rm -rf /tmp/pg-test-123 >/dev/null 2>&1",
    )
    blocked = (
        "ln -s /repo /tmp/link && rm -rf /tmp/link/sub",
        "ln -s /repo /tmp/link && rm -rf /tmp/link/",
        "ln -s /repo /tmp/link && rm -rf /tmp/link/.",
        "echo ok && rm -rf /tmp/a/b",
        "echo ok && rm -rf \"$PGDATA\"",
        "echo ok && rm -rf /tmp/$PGDATA",
        "echo ok && rm -rf /tmp/*",
        "echo ok && rm -rf /tmp/../etc",
        "echo ok && rm -rf /tmp",
        "echo ok && rm -rf /tmp/",
        "echo ok && rm -rf /Users/foo",
        "echo ok && rm -rf build",
        "echo ok && sudo rm -rf /tmp/pg-test-123",
        "echo build | xargs rm -rf /tmp/pg-test-123",
        f"echo ok && rm -rf {tmpdir}/outside-link",
        "ln -s /repo /tmp/link && bash -c 'rm -rf /tmp/link/sub'",
        "pg_ctl stop && rm -rf /tmp/pg-test-123 && rm -rf /Users/foo",
    )
    for command in allowed:
        _check_all(repo, claude_payload, codex_payload, command, outside, allow=True)
    for command in blocked:
        _check_all(repo, claude_payload, codex_payload, command, outside, allow=False)
