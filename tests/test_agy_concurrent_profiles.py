"""Concurrent Antigravity runs isolate profiles while seeding from one login."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import time

import pytest

from test_antigravity_build import install_agy

STORY = "fix-agy-concurrent-profiles"
pytestmark = pytest.mark.platform


def _make_seed_profile(tmp_path: Path) -> Path:
    shared = tmp_path / "seed-agy"
    (shared / "antigravity-cli").mkdir(parents=True)
    (shared / "antigravity-cli" / "settings.json").write_text(
        json.dumps({"auth": {"method": "seed-oauth"}, "gcp": {"project": "seed-proj"}}),
        encoding="utf-8",
    )
    (shared / "antigravity-cli" / "credentials.json").write_text(
        json.dumps({"token": "seed-token"}), encoding="utf-8",
    )
    (shared / "config").mkdir()
    (shared / "config" / "skills.json").write_text(
        json.dumps({"entries": [{"path": "/stale/seed/skills"}]}), encoding="utf-8",
    )
    for skipped in ("brain", "logs", "tmp", "cache"):
        folder = shared / skipped
        folder.mkdir()
        (folder / "old.txt").write_text("do not copy\n", encoding="utf-8")
    for nested_dir in ("brain", "conversations", "log", "cache", "crashes", "implicit", "annotations", "media_cas", "builtin", "bin"):
        folder = shared / "antigravity-cli" / nested_dir
        folder.mkdir(parents=True)
        (folder / "old.txt").write_text("do not copy nested\n", encoding="utf-8")
    (shared / "antigravity-cli" / "conversation_summaries.db").write_bytes(b"sqlite-history")
    target = tmp_path / "outside-target.txt"
    target.write_text("outside\n", encoding="utf-8")
    try:
        (shared / "linked.txt").symlink_to(target)
    except OSError:
        pass
    return shared


def _run_python(repo_root: Path, code: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=repo_root, env=env, text=True, capture_output=True, timeout=60,
    )


def _install_lock_holder(shared: Path):
    handle = (shared / ".lock").open("ab")
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return handle


def test_1_concurrent_box_runs_and_probe_share_seed_profile_without_locking(
        repo, tmp_path, monkeypatch):
    log = install_agy(repo, monkeypatch)
    shared = _make_seed_profile(tmp_path)
    original_settings = (shared / "antigravity-cli" / "settings.json").read_text(encoding="utf-8")
    original_skills = (shared / "config" / "skills.json").read_text(encoding="utf-8")

    fake_home = tmp_path / "home"
    (fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (fake_home / ".gemini" / "antigravity-cli" / "settings.json").write_text(
        json.dumps({"auth": {"method": "fallback-home"}, "modelProvider": "home-provider"}),
        encoding="utf-8",
    )

    checkout_build = tmp_path / "wt-build"
    checkout_read = tmp_path / "wt-read"
    (checkout_build / ".codex" / "skills").mkdir(parents=True)
    checkout_read.mkdir(parents=True)
    run_build_profile = tmp_path / "run-build" / "agy-profile"
    run_read_profile = tmp_path / "run-read" / "agy-profile"

    base_env = {**os.environ, "HOME": str(fake_home), "USERPROFILE": str(fake_home),
                "FORGE_BOX_AGY_PROFILE": str(shared)}
    build_env = {**base_env, "FORGE_BOX_AGY_RUN_PROFILE": str(run_build_profile)}
    read_env = {**base_env, "FORGE_BOX_AGY_RUN_PROFILE": str(run_read_profile)}
    probe_env = {**base_env, "FORGE_BOX_AGY_RUN_PROFILE": str(tmp_path / "shared-box-run" / "agy-profile")}

    script_turn = """
        import json
        from pathlib import Path
        from forge.workflows import antigravity
        top = Path({top!r})
        cwd = Path({cwd!r})
        ran = {{"model_kind": {kind!r}}}
        result = antigravity.turn(
            top, {item!r}, "hello", cwd=cwd, mode={mode!r}, model="gemini-4-argon",
            effort="low", again="retry", ran=ran,
        )
        print(json.dumps({{"ok": True, "stop": result["stop"]}}))
    """
    script_probe = """
        import json
        from pathlib import Path
        from forge.workflows import antigravity
        signed, reason = antigravity.signed_in(Path({top!r}), mode="read")
        print(json.dumps({{"signed": signed, "reason": reason}}))
    """

    with _install_lock_holder(shared), ThreadPoolExecutor(max_workers=3) as pool:
        f_build = pool.submit(_run_python, repo.path, script_turn.format(
            top=str(repo.path), cwd=str(checkout_build), kind="build", item="build-item", mode="auto"), build_env)
        f_read = pool.submit(_run_python, repo.path, script_turn.format(
            top=str(repo.path), cwd=str(checkout_read), kind="read", item="read-item", mode="read"), read_env)
        f_probe = pool.submit(_run_python, repo.path, script_probe.format(top=str(repo.path)), probe_env)
        r_build, r_read, r_probe = f_build.result(), f_read.result(), f_probe.result()

    for done in (r_build, r_read, r_probe):
        assert done.returncode == 0, done.stdout + done.stderr
        assert "Antigravity's profile is busy." not in done.stdout + done.stderr
    assert json.loads(r_probe.stdout) == {"signed": True, "reason": ""}

    # Both runs used their isolated run profile seeded from the single login profile.
    for folder in (run_build_profile, run_read_profile):
        creds = json.loads((folder / "antigravity-cli" / "credentials.json").read_text(encoding="utf-8"))
        assert creds == {"token": "seed-token"}
        settings = json.loads((folder / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
        assert settings["auth"] == {"method": "seed-oauth"}
        assert settings["gcp"] == {"project": "seed-proj"}
        assert "modelProvider" not in settings
        for skipped in ("brain", "logs", "tmp", "cache", ".lock", "linked.txt"):
            assert not (folder / skipped).exists()
        for nested in ("brain", "conversations", "log", "cache", "crashes", "implicit",
                       "annotations", "media_cas", "builtin", "bin", "conversation_summaries.db"):
            assert not (folder / "antigravity-cli" / nested).exists()

    build_skills = json.loads((run_build_profile / "config" / "skills.json").read_text(encoding="utf-8"))
    assert build_skills == {"entries": [{"path": str((checkout_build / ".codex" / "skills").resolve())}]}
    build_settings = json.loads((run_build_profile / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
    assert "toolPermission" not in build_settings

    assert not (run_read_profile / "config" / "skills.json").exists()
    read_settings = json.loads((run_read_profile / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
    assert read_settings["toolPermission"] == "strict"

    # Seed profile remained untouched.
    assert (shared / "antigravity-cli" / "settings.json").read_text(encoding="utf-8") == original_settings
    assert (shared / "config" / "skills.json").read_text(encoding="utf-8") == original_skills

    # Machine-wide ~/.gemini/antigravity-cli/antigravity-oauth-token seeds runs without any per-repo login.
    (fake_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(
        "machine-wide-oauth-token", encoding="utf-8",
    )
    (fake_home / ".gemini" / "antigravity-cli" / "brain").mkdir(parents=True)
    (fake_home / ".gemini" / "antigravity-cli" / "brain" / "heavy.txt").write_text("skip", encoding="utf-8")
    run_home_profile = tmp_path / "run-home" / "agy-profile"
    home_env = {**base_env, "FORGE_BOX_AGY_PROFILE": str(tmp_path / "unconfigured-repo-profile"),
                "FORGE_BOX_AGY_RUN_PROFILE": str(run_home_profile)}
    r_home = _run_python(repo.path, script_turn.format(
        top=str(repo.path), cwd=str(checkout_build), kind="build", item="home-item", mode="auto"), home_env)
    assert r_home.returncode == 0, r_home.stdout + r_home.stderr
    assert (run_home_profile / "antigravity-cli" / "antigravity-oauth-token").read_text(encoding="utf-8") == "machine-wide-oauth-token"
    assert not (run_home_profile / "antigravity-cli" / "brain").exists()
    home_settings = json.loads((run_home_profile / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
    assert home_settings["auth"] == {"method": "fallback-home"}
    assert home_settings["modelProvider"] == "home-provider"

    # The probe used its own temporary --gemini-dir and cleaned it up.
    launches = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if '"argv"' in line]
    used_dirs = [Path(row["argv"][row["argv"].index("--gemini-dir") + 1]).resolve() for row in launches]
    assert len(used_dirs) == 4
    assert len(set(used_dirs)) == 4
    assert shared.resolve() not in used_dirs
    assert (tmp_path / "shared-box-run" / "agy-profile").resolve() not in used_dirs
    probe_dir = next(path for path in used_dirs if path not in {
        run_build_profile.resolve(), run_read_profile.resolve(), run_home_profile.resolve(),
    })
    assert not probe_dir.exists()


def _install_barrier_agy(repo, tmp_path: Path, monkeypatch):
    real_log = install_agy(repo, monkeypatch)
    real_bin = Path(os.environ["AGY_BIN"])
    ready_dir = tmp_path / "barrier-ready"
    ready_dir.mkdir()
    gate = tmp_path / "barrier-gate"
    wrapper = repo.bin / "agy-barrier.py"
    wrapper.write_text(textwrap.dedent(f"""\
        import json, os, subprocess, sys, time
        from pathlib import Path

        real_bin = {str(real_bin)!r}
        if sys.argv[1:] == ["--version"]:
            raise SystemExit(subprocess.call([real_bin, *sys.argv[1:]]))
        profile = Path(sys.argv[sys.argv.index("--gemini-dir") + 1])
        ready = Path({str(ready_dir)!r}) / f"{{os.getpid()}}.json"
        tmp = ready.with_suffix(".tmp")
        tmp.write_text(json.dumps({{
            "pid": os.getpid(),
            "gemini_dir": str(profile.resolve()),
            "cwd": str(Path.cwd().resolve()),
            "item": os.environ.get("TEST_RUN_NAME", ""),
        }}), encoding="utf-8")
        os.replace(tmp, ready)
        gate = Path({str(gate)!r})
        deadline = time.monotonic() + 15
        while not gate.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not gate.exists():
            sys.stderr.write("barrier gate timed out\\n")
            raise SystemExit(99)
        raise SystemExit(subprocess.call([real_bin, *sys.argv[1:]]))
    """), encoding="utf-8")
    wrapper.chmod(0o755)
    if os.name == "nt":
        shim = wrapper.with_suffix(".cmd")
        shim.write_text(f'@"{sys.executable}" "%~dp0agy-barrier.py" %*\n', encoding="utf-8")
        monkeypatch.setenv("AGY_BIN", str(shim))
    else:
        shim = repo.bin / "agy-barrier"
        shim.write_text(f"#!{sys.executable}\n" + wrapper.read_text(encoding="utf-8"), encoding="utf-8")
        shim.chmod(0o755)
        monkeypatch.setenv("AGY_BIN", str(shim))
    return real_log, ready_dir, gate


def _wait_for_ready(ready_dir: Path, expected: int, timeout: float = 15.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        files = sorted(ready_dir.glob("*.json"))
        if len(files) >= expected:
            return [json.loads(path.read_text(encoding="utf-8")) for path in files]
        time.sleep(0.02)
    raise AssertionError(f"Only {len(list(ready_dir.glob('*.json')))}/{expected} Antigravity runs reached the barrier")


def test_2_concurrent_local_runs_and_full_probes_isolate_and_clean_up_profiles(
        repo, tmp_path, monkeypatch):
    _install_barrier_agy(repo, tmp_path, monkeypatch)
    shared = _make_seed_profile(tmp_path)
    (repo.path / ".codex" / "skills").mkdir(parents=True, exist_ok=True)

    script_turn = """
        from pathlib import Path
        from forge.workflows import antigravity
        antigravity.turn(
            Path({top!r}), {item!r}, "hello", cwd=Path({cwd!r}), mode={mode!r},
            model="gemini-4-argon", effort="low", again="retry", ran={{"model_kind": {kind!r}}},
        )
    """
    script_probe = """
        import json
        from pathlib import Path
        from forge.workflows import antigravity
        signed, reason = antigravity.signed_in(Path({top!r}), mode="full")
        print(json.dumps({{"signed": signed, "reason": reason}}))
    """
    local_env = {k: v for k, v in os.environ.items()
                 if k not in ("FORGE_BOX_AGY_PROFILE", "FORGE_BOX_AGY_RUN_PROFILE")}
    local_env["FORGE_WORKER_ENV_ALLOW"] = "TEST_RUN_NAME"
    seed_env = {**local_env, "FORGE_BOX_AGY_PROFILE": str(shared)}

    ready_dir = tmp_path / "barrier-ready"
    gate = tmp_path / "barrier-gate"
    observed: list[dict] = []
    used_dirs: list[Path] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        try:
            futures = [
                pool.submit(_run_python, repo.path, script_probe.format(top=str(repo.path)),
                            {**local_env, "TEST_RUN_NAME": "probe-local"}),
                pool.submit(_run_python, repo.path, script_probe.format(top=str(repo.path)),
                            {**seed_env, "TEST_RUN_NAME": "probe-seeded"}),
                pool.submit(_run_python, repo.path, script_turn.format(
                    top=str(repo.path), item="worker-full", cwd=str(repo.path),
                    mode="full", kind="build",
                ), {**seed_env, "TEST_RUN_NAME": "worker-full"}),
                pool.submit(_run_python, repo.path, script_turn.format(
                    top=str(repo.path), item="reader-read", cwd=str(repo.path),
                    mode="read", kind="read",
                ), {**seed_env, "TEST_RUN_NAME": "reader-read"}),
            ]
            observed = _wait_for_ready(ready_dir, expected=4)
            by_name = {row["item"]: row for row in observed}
            assert set(by_name) == {"probe-local", "probe-seeded", "worker-full", "reader-read"}
            used_dirs = [Path(row["gemini_dir"]).resolve() for row in observed]
            assert len(set(used_dirs)) == 4
            assert shared.resolve() not in used_dirs
            for name, row in by_name.items():
                used = Path(row["gemini_dir"])
                assert used.is_dir(), f"{name} profile missing while active: {used}"
                if name == "reader-read":
                    assert used.parent.name == "read-profile"
                    assert not (used / "config" / "skills.json").exists()
                    settings = json.loads((used / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
                    assert settings["toolPermission"] == "strict"
                else:
                    assert "full" in used.parts
                    skills = json.loads((used / "config" / "skills.json").read_text(encoding="utf-8"))
                    assert skills == {"entries": [{"path": str((repo.path / ".codex" / "skills").resolve())}]}
                if name != "probe-local":
                    creds = json.loads((used / "antigravity-cli" / "credentials.json").read_text(encoding="utf-8"))
                    assert creds == {"token": "seed-token"}
                    for skipped in ("brain", "logs", "tmp", "cache", ".lock", "linked.txt"):
                        assert not (used / skipped).exists()
        finally:
            gate.touch()
        results = [future.result() for future in futures]

    for done in results:
        assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(results[0].stdout) == {"signed": True, "reason": ""}
    assert json.loads(results[1].stdout) == {"signed": True, "reason": ""}
    for used in used_dirs:
        assert not used.exists(), f"profile leaked after completion: {used}"

    # Legacy main-checkout full profiles are also removed when cleaning an item on the main checkout.
    legacy_script = """
        from pathlib import Path
        from forge.workflows import antigravity
        top = Path({top!r})
        legacy = antigravity.home(top) / "full" / antigravity._key(top)
        legacy.mkdir(parents=True, exist_ok=True)
        (legacy / "stale.txt").write_text("legacy", encoding="utf-8")
        antigravity.clean_item(top, "legacy-fix", checkout=top)
        assert not legacy.exists(), f"legacy profile remained: {{legacy}}"
    """
    cleaned = _run_python(repo.path, legacy_script.format(top=str(repo.path)), local_env)
    assert cleaned.returncode == 0, cleaned.stdout + cleaned.stderr


def test_3_box_ssh_launch_exports_run_profile_beside_seed_profile(tmp_path, monkeypatch):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    captured = tmp_path / "ssh-script.sh"
    ssh_stub = fake_bin / ("ssh.cmd" if os.name == "nt" else "ssh")
    ssh_stub.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        "import sys\n"
        f"Path({str(captured)!r}).write_text(sys.argv[-1], encoding='utf-8')\n"
        "sys.stdin.read()\n",
        encoding="utf-8",
    )
    ssh_stub.chmod(0o755)
    env = {**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", "")}
    code = """
        from forge.adapters import box, box_ssh
        from forge.workflows import box_ssh_rounds
        saved = {"host": "box.example", "clone": "/home/dev/forge-host/app-123456/clone", "round_id": "round-42"}
        request = box.Request("work", "fix-a", "antigravity", "gemini-4-argon", "low", "fix/a", "abc", {})
        box_ssh_rounds.launch(request, saved, lambda _pid: None, lambda _line: None)
        print(box_ssh.agy_profile(saved["clone"]))
    """
    done = _run_python(Path(__file__).resolve().parents[1], code, env)
    assert done.returncode == 0, done.stdout + done.stderr

    script = captured.read_text(encoding="utf-8")
    seed_profile = done.stdout.strip()
    assert f"export FORGE_BOX_AGY_PROFILE={seed_profile}" in script
    assert 'export FORGE_BOX_AGY_RUN_PROFILE="$run/agy-profile"' in script
