"""The deny hook allows safe chained rm -rf on temp paths while blocking parent substitution."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest

STORY = "FIX-DENY-CHAINED-TMP-RM"
DESTROY = "because it can destroy work that cannot be recovered."


def _outside_all_roots(path: Path, roots: list[str]) -> bool:
    real = os.path.realpath(path)
    for root in roots:
        try:
            if os.path.commonpath([real, root]) == root:
                return False
        except ValueError:  # on Windows, a path on another drive
            continue
    return True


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


@pytest.mark.platform
def test_1_chained_rm_rf_allows_safe_temp_paths_and_blocks_escapes(
    repo, claude_payload, codex_payload, tmp_path, monkeypatch
):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    allowed_roots = [os.path.realpath(r) for r in (str(scratch), "/tmp", "/private/tmp")]
    outside = next(
        (path for path in (Path("/usr"), Path("/etc"), Path.home())
         if path.is_dir() and _outside_all_roots(path, allowed_roots)),
        None,
    )
    assert outside is not None, f"no directory outside {allowed_roots}"
    assert _outside_all_roots(outside, allowed_roots), f"{outside} must sit outside {allowed_roots}"
    (scratch / "outside-link").symlink_to(outside)
    (scratch / "pg-test-target").mkdir()
    link_to_tmp = tmp_path / "current"
    link_to_tmp.symlink_to("/tmp")
    assert os.path.realpath(link_to_tmp) == os.path.realpath("/tmp")
    link_base = next(
        (path for path in (tmp_path, Path("/var/tmp"), Path("/dev/shm"))
         if path.is_dir() and _outside_all_roots(path, allowed_roots) and os.access(path, os.W_OK)),
        None,
    )
    assert link_base is not None, f"no writable directory outside {allowed_roots}"
    monkeypatch.setenv("TMPDIR", str(scratch))
    tmpdir = scratch.as_posix()
    outside_posix = outside.as_posix()
    current_posix = link_to_tmp.as_posix()

    allowed = (
        "rm -rf /tmp/worker-42/pgdata && echo done",
        "rm -rf /tmp/worker-42/pgdata/ && echo done",
        "rm -rf /tmp/worker-42/pgdata/ && git status | head",
        "rm -rf /tmp/worker-42/pgdata/ ; git status | head",
        "rm -rf /tmp/worker-42/pgdata/ || git status | head",
        "(rm -rf /tmp/worker-42/pgdata/) && git status | head",
        "rm -rf /tmp/worker-42/pgdata/ >/dev/null 2>&1 && git status | head",
        "rm -rf /tmp/worker-42/pgdata/ >| /dev/null && echo done",
        "rm -rf /tmp/worker-42/pgdata/ &>/dev/null && echo done",
        "rm -rf /tmp/worker-42/pgdata/ && echo done; echo a & echo b",
        "bash -c 'rm -rf /tmp/worker-42/pgdata/ && git status | head'",
        "bash -c 'rm -rf /tmp/worker-42/pgdata/ && echo \"$(git status | head)\"'",
        "sh -c 'rm -rf /tmp/worker-42/pgdata/ && echo \"$(git status | head)\"'",
        "rm -rf /tmp/worker-42/pgdata/ && echo \"$(git status | head)\"",
        "rm -rf /tmp/worker-42/pgdata; echo done",
        "rm -rf /tmp/worker-42/pgdata || true",
        "(rm -rf /tmp/worker-42/pgdata) && echo done",
        "rm -rf /tmp/worker-42/pgdata >/dev/null 2>&1 && echo done",
        f"rm -rf {tmpdir}/worker-42/pgdata && echo done",
        f"rm -rf {tmpdir}/worker-42/pgdata/ && echo done",
        f"rm -rf {tmpdir}/pg-test-123 && echo done",
        f"rm -fr -- {tmpdir}/pg-test-123 /tmp/pg-test-456 && echo done",
        "pg_ctl -D /tmp/pg-test-123 stop && rm -rf /tmp/pg-test-123",
        "cmd; rm -rf /tmp/pg-test-123",
        "cmd || rm -rf /tmp/pg-test-123",
        "git status && rm -rf /tmp/a",
        "(rm -rf /tmp/a)",
        "pg_ctl -D /private/tmp/pg-test-123 stop && rm -rf /private/tmp/pg-test-123",
        "pg_ctl stop && /bin/rm -rf /tmp/pg-test-123 >/dev/null 2>&1",
    )
    with tempfile.TemporaryDirectory(dir=link_base) as td:
        cache_link = Path(td) / "cache"
        cache_link.symlink_to(scratch / "pg-test-target")
        assert not _outside_all_roots(cache_link, allowed_roots)
        literal_link = os.path.normpath(cache_link)
        for root in (os.path.normpath(str(scratch)), "/tmp", "/private/tmp"):
            try:
                assert os.path.commonpath([literal_link, root]) != root
            except ValueError:  # on Windows, a path on another drive
                continue
        cache_posix = cache_link.as_posix()
        work_link = scratch / "work"
        work_link.symlink_to(td)
        work_cache = work_link / "cache"
        assert os.path.commonpath([os.path.normpath(work_cache), os.path.normpath(str(scratch))]) == os.path.normpath(str(scratch))
        assert _outside_all_roots(work_link, allowed_roots)
        assert not _outside_all_roots(work_cache, allowed_roots)
        work_cache_posix = work_cache.as_posix()
        blocked = (
            f"rm -rf {cache_posix} && echo done",
            f"rm -rf {cache_posix}/ && echo done",
            f"rm -rf {work_cache_posix} && echo done",
            f"rm -rf {work_cache_posix}/ && echo done",
            f"ln -sfn {outside_posix} {current_posix} && rm -rf {current_posix}/data",
            f"echo ok && rm -rf {current_posix}/data",
            f"pg_ctl stop && rm -rf {tmpdir}/pg-test-123",
            f"pg_ctl stop && rm -fr -- {tmpdir}/pg-test-123 /tmp/pg-test-456",
            "ln -s /repo /tmp/link && rm -rf /tmp/link/sub",
            "ln -s /repo /tmp/link && rm -rf /tmp/link/",
            "ln -s /repo /tmp/link && rm -rf /tmp/link/.",
            "echo ok && rm -rf /tmp/a/b",
            "echo ok && rm -rf /tmp/pg-test-123/",
            "rm -rf /tmp/pg-test >/dev/null ./build && echo done",
            "rm -rf /tmp/pg-test 2>/dev/null ./build && echo done",
            "rm -rf /tmp/pg-test >/dev/null 2>&1 ./build && echo done",
            "rm -rf /tmp/pg-test &>/dev/null ./build && echo done",
            "rm -rf /tmp/pg-test > >(tee /tmp/pg.log) ./build && echo done",
            "rm -rf /tmp/pg-test >$(mktemp) ./build && echo done",
            "rm -rf /tmp/pg-test >`mktemp` ./build && echo done",
            "rm -rf /tmp/pg-test > /dev/null$(echo) ./build && echo done",
            "rm -rf /tmp/pg-test > $(echo /tmp/ok) ./build && echo done",
            "rm -rf /tmp/pg-test 2> >(tee /tmp/err) ./build && echo done",
            "rm -rf /tmp/pg-test >|>(tee /tmp/pg.log) ./build && echo done",
            "rm -rf /tmp/pg-test <(true) ./build && echo done",
            "echo ok && rm -rf /tmp/pg-test > >(tee /tmp/pg.log) ./build",
            "echo ok && rm -rf /tmp/pg-test >$(mktemp) ./build",
            "rm -rf /tmp/pg-test > >(rm -rf ./build) && echo done",
            "rm -rf /tmp/pg-test 2>${LOG//;/_} ./build && echo done",
            "rm -rf /tmp/pg-test 2>${LOG//{/_} ./build && echo done}",
            'rm -rf /tmp/pg-test 2>"${LOG//;/_}" ./build && echo done',
            "echo ${X:-$(rm -rf ./build)}",
            "echo \"${X:-'$(rm -rf ./build)'}\"",
            'name="${name//\'"\'/}" && output=$(rm -rf ./build 2>&1)',
            "echo $(echo $(echo $(echo \"${X:-'$(rm -rf ./build)'}\")))",
            "echo $(echo $(echo $(echo $(cat <(rm -rf ./build)))))",
            "echo ok >$(echo $(echo $(echo $(echo $(rm -rf ./build)))))",
            "rm -rf /tmp/pg-test 2 >/dev/null && echo done",
            "rm -rf /tmp/pg-test '2'>/dev/null && echo done",
            "rm -rf -$flags /tmp/pg-test && echo done",
            "rm -rf -${flags} /tmp/pg-test && echo done",
            "rm -rf -* /tmp/pg-test && echo done",
            "rm -rf /tmp/worker-42/pgdata <(ln -s /repo /tmp/worker-42)",
            "rm -rf /tmp/worker-42/pgdata > >(cat) && echo done",
            "rm -rf /tmp/worker-42/pgdata/ >/dev/null \"$(ln -s /repo /tmp/worker-42)\"",
            "rm -rf /tmp/worker-42/pgdata $(ln -s /repo /tmp/worker-42)",
            'rm -rf /tmp/worker-42/pgdata "$(ln -s /repo /tmp/worker-42)"',
            "rm -rf /tmp/worker-42/pgdata | ln -s /repo /tmp/worker-42",
            "rm -rf /tmp/worker-42/pgdata/ |& ln -s /repo /tmp/worker-42",
            "rm -rf /tmp/worker-42/pgdata & ln -s /repo /tmp/worker-42",
            "rm -rf /tmp/worker-42/pgdata && echo ok & ln -s /repo /tmp/worker-42",
            "(rm -rf /tmp/worker-42/pgdata/) | ln -s /repo /tmp/worker-42",
            "(rm -rf /tmp/worker-42/pgdata; echo ok) & ln -s /repo /tmp/worker-42",
            "(rm -rf /tmp/worker-42/pgdata; echo ok) | ln -s /repo /tmp/worker-42",
            "bash -c 'rm -rf /tmp/worker-42/pgdata/ | ln -s /repo /tmp/worker-42'",
            "bash -c 'rm -rf /tmp/worker-42/pgdata/' | ln -s /repo /tmp/worker-42",
            "bash -c \"rm -rf /tmp/worker-42/pgdata/ && echo \\\"$(ln -s /repo /tmp/worker-42)\\\"\"",
            "bash -c 'rm -rf /tmp/worker-42/pgdata/ \"$(ln -s /repo /tmp/worker-42)\"'",
            "bash -c 'rm -rf /tmp/worker-42/pgdata/' \"$(ln -s /repo /tmp/worker-42)\"",
            "bash -c 'rm -rf /tmp/worker-42/pgdata/ '\"$(ln -s /repo /tmp/worker-42)\"",
            "bash -c 'rm -rf /tmp/worker-42/pgdata/ && echo \"$(rm -rf ./build)\"'",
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
            f"rm -rf {tmpdir}/outside-link && echo done",
            "ln -s /repo /tmp/link && bash -c 'rm -rf /tmp/link/sub'",
            "pg_ctl stop && rm -rf /tmp/pg-test-123 && rm -rf /Users/foo",
            "rm -rf /tmp/worker-42/pgdata && rm -rf /Users/foo",
        )
        for command in allowed:
            _check_all(repo, claude_payload, codex_payload, command, outside, allow=True)
        for command in blocked:
            _check_all(repo, claude_payload, codex_payload, command, outside, allow=False)


@pytest.mark.platform
def test_2_chained_rm_rf_blocks_root_replaceable_parents(
    repo, claude_payload, codex_payload, tmp_path, monkeypatch
):
    root_owned_dir = Path("/usr")
    assert root_owned_dir.is_dir()
    monkeypatch.setenv("TMPDIR", str(root_owned_dir))

    shim = tmp_path / "uid_shim"
    shim.mkdir()
    (shim / "sitecustomize.py").write_text(
        "import os\n"
        "if 'TEST_FAKE_EUID' in os.environ:\n"
        "    _euid = int(os.environ['TEST_FAKE_EUID'])\n"
        "    os.geteuid = lambda: _euid\n"
        "if 'TEST_FAKE_UID' in os.environ:\n"
        "    _uid = int(os.environ['TEST_FAKE_UID'])\n"
        "    os.getuid = lambda: _uid\n",
        encoding="utf-8",
    )
    existing = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(shim), existing]) if existing else str(shim))

    chained = (
        f"pg_ctl stop && rm -rf {root_owned_dir.as_posix()}/data",
        "pg_ctl stop && rm -rf /tmp/pg-test-123",
    )
    # Non-root cannot replace root-owned non-writable parents.
    monkeypatch.setenv("TEST_FAKE_EUID", "1000")
    monkeypatch.setenv("TEST_FAKE_UID", "1000")
    for command in chained:
        _check_all(repo, claude_payload, codex_payload, command, root_owned_dir, allow=True)

    # Root (effective or real uid 0) can replace even root-owned parents before rm runs.
    for euid, uid in ((0, 0), (0, 1000), (1000, 0)):
        monkeypatch.setenv("TEST_FAKE_EUID", str(euid))
        monkeypatch.setenv("TEST_FAKE_UID", str(uid))
        for command in chained:
            _check_all(repo, claude_payload, codex_payload, command, root_owned_dir, allow=False)
        _check_all(
            repo, claude_payload, codex_payload,
            "rm -rf /tmp/worker-42/pgdata/ && git status | head",
            root_owned_dir, allow=True,
        )
