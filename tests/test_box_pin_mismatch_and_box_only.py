"""Remote SSH pin-mismatch execution via uv and box_only enforcement.

Test audit:
- `test_1_box_runs_pinned_version_via_uv_when_remote_differs`:
  1. Protects that a repo pinned to a Forge release different from the Linux box's installed
     Forge runs the pinned release via `uv tool run --from symphony-forge==<pin>` instead of
     rejecting the box with "wrong Forge version" and dumping the build onto the laptop; keeps
     fast direct execution when versions already match; and reports clear diagnostics when `uv`
     is missing or cannot run the pin.
  2. Credible regression: rejecting version mismatch unconditionally in `ready()`, skipping
     `uv tool run` on launch, or invoking `uv tool run` even when versions already match.
  3. Closest existing test: `tests/test_ssh_build_round.py::test_1_build_tests_logs_and_commits_follow_the_selected_tool`
     (only tests matching versions). Choice: new.
  4. No production seam needed; drives `forge work` and fakes only `ssh`, `uv`, and the model stub.
- `test_2_box_only_refuses_when_box_unusable_and_waits_when_busy`:
  1. Protects that `box_only = true` in `forge.local.toml` validates as a boolean, refuses
     loudly (without running locally) when `boxes != "ssh"`, when the box is unreachable, when
     transfer fails, or during `forge read`; and waits for a busy box without spilling onto the
     laptop until capacity returns.
  2. Credible regression: silent fallback to the laptop when `boxes` is off, the box is down,
     transfer fails, or the box is busy.
  3. Closest existing test: `tests/test_ssh_build_round.py::test_2_unavailable_host_explains_laptop_fallback`
     (tests default `box_only = false` fallback). Choice: new.
  4. No production seam needed; drives `forge work` / `forge read` with fake `ssh` and model stub.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from test_codex_worker import sdk_data  # noqa: F401 -- pytest fixture
from test_ssh_build_round import _stub, _task

pytestmark = [
    pytest.mark.platform,
    pytest.mark.skipif(os.name == "nt", reason="the stand-in SSH host runs shell scripts"),
]

STORY = "forge-box-pin-mismatch-and-box-only"


def _make_path_without_uv(tmp_path: Path) -> str:
    """Return a PATH string with every executable except `uv` available."""
    parts = []
    for idx, entry in enumerate(os.environ.get("PATH", "").split(os.pathsep)):
        if not entry:
            continue
        folder = Path(entry)
        if not folder.is_dir():
            continue
        if (folder / "uv").exists():
            mirror = tmp_path / f"no-uv-{idx}"
            mirror.mkdir(exist_ok=True)
            for item in folder.iterdir():
                if item.name == "uv":
                    continue
                link = mirror / item.name
                if not link.exists():
                    link.symlink_to(item)
            parts.append(str(mirror))
        else:
            parts.append(entry)
    return os.pathsep.join(parts)


def test_1_box_runs_pinned_version_via_uv_when_remote_differs(
    repo, monkeypatch, sdk_data, tmp_path
):
    host, _, task, local_log = _task(repo, monkeypatch, sdk_data, tools="codex")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("STUB_CODEX_TEST_COMMAND", "forge test")
    monkeypatch.setenv("STUB_CODEX_COMMIT", "1")
    pin = repo.forge("--version").stdout.split()[-1].removeprefix("v")

    # Fast direct path: remote version matches repo pin, so uv tool run is not called.
    uv_runs = host.home / "uv-runs.jsonl"
    uv_script = f'''#!{sys.executable}
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
home = Path(os.environ["HOME"])
if args == ["tool", "dir"]:
    print({str(host.tool_dir)!r})
    raise SystemExit(0)
if args[:2] == ["tool", "run"]:
    with (home / "uv-runs.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps({{"args": args, "env_pin": os.environ.get("FORGE_PINNED_RUN", "")}}) + "\\n")
    if (home / "uv-fail").exists():
        print("error: no version of symphony-forge=={pin} found", file=sys.stderr)
        raise SystemExit(1)
    idx = 2
    from_spec = ""
    while idx < len(args):
        if args[idx] in ("-q", "--quiet"):
            idx += 1
        elif args[idx] == "--from":
            from_spec = args[idx + 1]
            idx += 2
        else:
            break
    cmd = args[idx:]
    assert from_spec == f"symphony-forge=={pin}", f"unexpected --from: {{from_spec}}"
    pinned_bin = home / "pinned-env" / "bin"
    env = dict(os.environ)
    env["PATH"] = str(pinned_bin) + os.pathsep + env.get("PATH", "")
    exe = str(pinned_bin / cmd[0]) if (pinned_bin / cmd[0]).exists() else cmd[0]
    os.execvpe(exe, [exe, *cmd[1:]], env)
raise SystemExit(0)
'''
    (host.home / ".local/bin/uv").write_text(uv_script, encoding="utf-8")
    (host.home / ".local/bin/uv").chmod(0o755)

    direct = repo.forge("work", "BOARD/PAGE")
    assert direct.returncode == 0, direct.stdout + direct.stderr
    assert "on devbox" in direct.stdout
    assert not uv_runs.exists(), "matching versions should take the fast direct path without uv tool run"

    # Copy the matching tool env aside as the pinned env, then bump global remote Forge to 9.9.9.
    global_env = host.tool_dir / "symphony-forge"
    pinned_env = host.home / "pinned-env"
    shutil.copytree(global_env, pinned_env, symlinks=True)
    # Give pinned-env a working `forge` executable matching the pinned version.
    pinned_forge = pinned_env / "bin/forge"
    if not pinned_forge.exists():
        pinned_forge.write_text(
            f"#!{pinned_env / 'bin/python'}\nfrom forge.cli import main\nraise SystemExit(main())\n",
            encoding="utf-8",
        )
        pinned_forge.chmod(0o755)
    global_site = Path(subprocess.run(
        [str(global_env / "bin/python"), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        check=True, capture_output=True, text=True,
    ).stdout.strip())
    init_file = global_site / "forge/__init__.py"
    init_text = init_file.read_text(encoding="utf-8")
    assert f'__version__ = "{pin}"' in init_text
    init_file.write_text(init_text.replace(f'__version__ = "{pin}"', '__version__ = "9.9.9"'), encoding="utf-8")

    # Pinned-version remote execution succeeds on devbox without falling back to the laptop.
    pinned_run = repo.forge("work", "BOARD/PAGE")
    assert pinned_run.returncode == 0, pinned_run.stdout + pinned_run.stderr
    assert "wrong Forge version" not in pinned_run.stdout
    assert "on devbox" in pinned_run.stdout
    assert "Forge test ran in the Codex worktree" in pinned_run.stdout
    assert uv_runs.exists(), "version mismatch must invoke uv tool run"
    logged = [json.loads(line) for line in uv_runs.read_text(encoding="utf-8").splitlines()]
    assert any(f"symphony-forge=={pin}" in entry["args"] for entry in logged)
    assert any("nohup" in call and "FORGE_PINNED_RUN=" in call for call in host.calls())
    assert not any("pid" in call for call in _stub(local_log))

    # When uv cannot run the pin, Forge reports a clear diagnostic (not "wrong Forge version").
    (host.home / "uv-fail").touch()
    fail_run = repo.forge("work", "BOARD/PAGE")
    assert "wrong Forge version" not in fail_run.stdout + fail_run.stderr
    assert f"has Forge v9.9.9, this repo pins v{pin}, and uv could not run v{pin} on devbox" in fail_run.stdout
    assert f"no version of symphony-forge=={pin}" in fail_run.stdout
    (host.home / "uv-fail").unlink()

    # When uv is absent on the remote box, Forge reports uv is missing (not "wrong Forge version").
    uv_bin = host.home / ".local/bin/uv"
    uv_saved = host.home / "uv-saved"
    uv_bin.rename(uv_saved)
    no_uv_path = _make_path_without_uv(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([str(repo.bin), no_uv_path]))
    try:
        missing_uv = repo.forge("work", "BOARD/PAGE")
    finally:
        uv_saved.rename(uv_bin)
    assert "wrong Forge version" not in missing_uv.stdout + missing_uv.stderr
    assert f"this repo pins v{pin}, and uv is not installed on devbox to run v{pin}" in missing_uv.stdout


def test_2_box_only_refuses_when_box_unusable_and_waits_when_busy(
    repo, monkeypatch, sdk_data
):
    host, _, task, local_log = _task(repo, monkeypatch, sdk_data, tools="codex")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("STUB_CODEX_TEST_COMMAND", "forge test")
    monkeypatch.setenv("STUB_CODEX_COMMIT", "1")
    # Keep forge.local.toml ignored (as Forge init does) so git status stays clean.
    gitignore = repo.path / ".gitignore"
    existing_ignore = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    if "forge.local.toml" not in existing_ignore:
        gitignore.write_text(existing_ignore + "\nforge.local.toml\n", encoding="utf-8")
        repo.git("add", ".gitignore")
        repo.git("commit", "-qm", "Ignore forge.local.toml")
        repo.git("push", "-q", "origin", "main")
    local_cfg = repo.path / "forge.local.toml"

    # Non-boolean box_only is refused loudly.
    local_cfg.write_text('box_only = "yes"\n', encoding="utf-8")
    bad = repo.forge("work", "BOARD/PAGE")
    assert bad.returncode == 1
    assert "box_only must be true or false" in bad.stderr

    # box_only = true with boxes = "off" refuses loudly without running locally.
    local_cfg.write_text('boxes = "off"\nbox_only = true\n', encoding="utf-8")
    no_box = repo.forge("work", "BOARD/PAGE")
    assert no_box.returncode == 1
    assert "box_only = true" in no_box.stderr
    assert 'boxes = "ssh"' in no_box.stderr
    assert not any("pid" in call for call in _stub(local_log))

    # box_only = true with unreachable box refuses loudly (work and read) without running locally.
    local_cfg.write_text("box_only = true\n", encoding="utf-8")
    host.down()
    down = repo.forge("work", "BOARD/PAGE")
    assert down.returncode == 1
    assert "box_only = true" in down.stderr
    assert "devbox" in down.stderr
    assert not any("pid" in call for call in _stub(local_log))

    monkeypatch.setenv("CLAUDECODE", "1")
    read_down = repo.forge("read", "BOARD")
    monkeypatch.delenv("CLAUDECODE", raising=False)
    assert read_down.returncode == 1
    assert "box_only = true" in read_down.stderr
    assert "devbox" in read_down.stderr
    host.down(False)

    # box_only = true with transfer failure refuses loudly without running locally.
    host.fail("input.bundle")
    transfer = repo.forge("work", "BOARD/PAGE")
    assert transfer.returncode == 1
    assert "box_only = true" in transfer.stderr
    assert "could not send the build to devbox" in transfer.stderr
    assert not any("pid" in call for call in _stub(local_log))

    # box_only = true waits while the remote box is busy and runs on devbox once free.
    host.forge(load=8.0)
    command = [sys.executable, str(repo.bin / "forge"), "work", "BOARD/PAGE"]
    proc = subprocess.Popen(
        command, cwd=repo.path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8",
    )
    output_lines: list[str] = []
    saw_wait = False
    deadline = time.monotonic() + 30
    try:
        assert proc.stdout is not None
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            output_lines.append(line)
            if "Waiting for devbox" in line and "box_only = true" in line:
                saw_wait = True
                (host.home / ".load").write_text("0.0", encoding="utf-8")
                host.forge(load=0.0)
                break
        rest, _ = proc.communicate(timeout=60)
        output_lines.append(rest)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate(timeout=5)
        pytest.fail("forge work with box_only = true did not finish after devbox load dropped")
    combined = "".join(output_lines)
    assert saw_wait, f"expected box_only wait message, got:\n{combined}"
    assert proc.returncode == 0, combined
    assert "on devbox" in combined
    assert "Forge will build on this laptop" not in combined
    assert not any("pid" in call for call in _stub(local_log))
