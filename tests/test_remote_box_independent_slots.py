"""Prove idle SSH box rounds escape laptop-blocked waiters across work, plan, and read turns.

Test audit:
1. Protects that when laptop load is high and another repo holds a load-paused laptop-only
   waiter (`waiting=True`, `machine load is high`) ahead in the machine queue, a repo with
   `boxes = "ssh"` still admits a momentarily-busy SSH box's plan turn, cold read, and work
   turn onto the SSH box as soon as the box frees, without crashing on `free=True` cold reads
   or starving behind the laptop waiter, and keeping laptop-only waiters cleanly separated.
2. Credible regressions: calling `candidate(..., allow_busy=False)` without `remote_wait` in
   `plan_turn` or `read_candidate` (trapping plan/read turns on the overloaded laptop after the
   SSH box becomes idle), crashing `CapacityWatch.try_admit` on `lane.index(mine)` for `read`
   entries (`free=True`), or letting laptop-only waiters ahead in `lane` count against a
   remote host's free slots.
3. Closest existing test: `tests/test_dispatch.py::test_3_free_machine_starts_and_queue_names_wait`
   and `tests/test_ssh_capacity.py::test_3_remote_slot_and_round_wake_waiters`.
   New test (`new`): existing tests never queue a plan turn or cold read behind a momentarily
   busy SSH host while another repo holds a load-paused laptop-only waiter under high load.
4. No production seam is needed; tests run real `forge work`, `forge read`, `forge.planrun`,
   `forge lanes --json`, and `forge stop` subprocesses against `tests/ssh_host.py`.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import ROOT
from ssh_host import setup_machine
from test_close import env  # noqa: F401 -- pytest fixture used by land
from test_codex_worker import sdk_data  # noqa: F401 -- pytest fixture
from test_land import _agent, land  # noqa: F401 -- pytest fixture
from test_runner_plans_a_story_to_approval import _plan_stub
from test_ssh_build_round import _task
from test_story import approved_constitution

STORY = "fix-remote-box-independent-slots"

pytestmark = [
    pytest.mark.platform,
    pytest.mark.skipif(os.name == "nt", reason="the stand-in SSH host runs shell scripts"),
]


def _wait_until(predicate, timeout: float = 45.0, message: str = "condition timed out") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    assert predicate(), message() if callable(message) else message


def _shim_laptop_pressure(repo, pressure: Path) -> None:
    shim = repo.bin / "forge"
    shim.write_text(shim.read_text(encoding="utf-8").replace(
        "from forge.cli import main",
        "from pathlib import Path\n"
        f"_p = Path({json.dumps(pressure.as_posix())})\n"
        "os.cpu_count = os.process_cpu_count = lambda: 2\n"
        "os.getloadavg = lambda: ((8.0 if (_p / 'load').exists() else 0.0), 0.0, 0.0)\n"
        "from forge.cli import main",
    ), encoding="utf-8")


def _entries(repo) -> list[dict]:
    return json.loads(repo.forge("lanes", "--json").stdout)["agents"]["entries"]


def _start_laptop_waiter(repo, other_repo: Path, item: str, pressure: Path,
                         log: Path) -> subprocess.Popen[str]:
    code = (
        f"import os, sys; sys.path.insert(0, {str(ROOT / 'src')!r}); "
        "os.cpu_count = os.process_cpu_count = lambda: 2; "
        f"os.getloadavg = lambda: ((8.0 if __import__('pathlib').Path({json.dumps((pressure / 'load').as_posix())}).exists() else 0.0), 0.0, 0.0); "
        "from forge.cli import main; raise SystemExit(main())"
    )
    with log.open("w", encoding="utf-8") as out:
        proc = subprocess.Popen(
            [sys.executable, "-c", code, "work", item],
            cwd=other_repo, stdout=out, stderr=subprocess.STDOUT, text=True,
        )
    _wait_until(
        lambda: any(
            e["item"] == item and e["repo_name"] == other_repo.name
            and e["waiting"] and e.get("wait_reason") == "machine load is high"
            and not e.get("host")
            for e in _entries(repo)
        ),
        message=lambda: log.read_text("utf-8"),
    )
    return proc


def _make_other_repo(repo, tmp_path: Path, slug: str) -> Path:
    remote = tmp_path / "other-origin.git"
    other = tmp_path / "other-repo"
    repo.git("init", "-q", "--bare", str(remote))
    repo.git("init", "-q", "-b", "main", str(other))
    repo.git("config", "user.name", "Test", cwd=other)
    repo.git("config", "user.email", "test@example.com", cwd=other)
    repo.git("remote", "add", "origin", str(remote), cwd=other)
    (other / "README.md").write_text("# Other\n", encoding="utf-8")
    repo.git("add", "-A", cwd=other)
    repo.git("commit", "-qm", "init", cwd=other)
    repo.git("push", "-q", "-u", "origin", "main", cwd=other)
    import re
    base_cfg = (repo.path / "forge.toml").read_text(encoding="utf-8")
    base_cfg = re.sub(r'^boxes\s*=.*$', 'boxes = "off"', base_cfg, flags=re.M)
    if not re.search(r'^boxes\s*=', base_cfg, flags=re.M):
        base_cfg += '\nboxes = "off"\n'
    (other / "forge.toml").write_text(base_cfg, encoding="utf-8")
    if codex_home := os.environ.get("CODEX_HOME"):
        cfg_file = Path(codex_home) / "config.toml"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        existing = cfg_file.read_text(encoding="utf-8") if cfg_file.exists() else ""
        cfg_file.write_text(
            existing + f'\n[projects.{json.dumps(str(other))}]\ntrust_level = "trusted"\n',
            encoding="utf-8",
        )
    repo.git("add", "-A", cwd=other)
    repo.git("commit", "-qm", "configure forge", cwd=other)
    repo.git("push", "-q", "origin", "main", cwd=other)
    started = repo.forge("fix", "start", slug.replace("-", " ").title(), "--done", f"Finish {slug}", cwd=other)
    assert started.returncode == 0, started.stdout + started.stderr
    tree = Path(started.stdout.splitlines()[0].rsplit(" in ", 1)[1])
    record = tree / f".factory/fixes/{slug}.json"
    record.write_text(json.dumps({**json.loads(record.read_text("utf-8")), "scope": [f"{slug}.txt"]}), "utf-8")
    repo.git("commit", "-qam", "Record scope", cwd=tree)
    return other


def test_1_busy_ssh_box_plan_and_read_escape_laptop_load_waiter(
    land, tmp_path, monkeypatch, sdk_data,
):
    repo = land.repo
    approved_constitution(repo)
    _agent(land, 'tools = "claude"\nboxes = "ssh"\n')
    host, _ = setup_machine(repo, monkeypatch, sdk_data, claude=True)
    local_bin = _plan_stub(land)
    remote_bin = _plan_stub(land, bin_dir=host.home / ".local/bin")
    sdk = remote_bin / "claude_agent_sdk/__init__.py"
    sdk.write_text(sdk.read_text("utf-8").replace(
        "    yield ResultMessage(session_id=session, result=result)",
        """    if options.permission_mode == "plan":
        result = "No findings."
    yield ResultMessage(session_id=session, result=result)""",
    ), "utf-8")
    host.forge(cores=2)
    pressure = tmp_path / "pressure"
    pressure.mkdir()
    (pressure / "load").touch()
    _shim_laptop_pressure(repo, pressure)
    monkeypatch.setenv("FORGE_NO_RUNNER", "1")
    monkeypatch.setenv("FORGE_RUNNER", "1")

    other = _make_other_repo(repo, tmp_path, "other-laptop-task")
    waiter_log = tmp_path / "waiter.log"
    waiter = _start_laptop_waiter(repo, other, "other-laptop-task", pressure, waiter_log)
    procs: list[subprocess.Popen[str]] = [waiter]
    try:
        made = repo.forge("story", "new", "PLAN", "Change small basket screen spacing")
        assert made.returncode == 0, made.stdout + made.stderr
        folder = tmp_path / "repo-story-PLAN"
        doc, notes = folder / "plans/PLAN.md", folder / "plans/PLAN.read.md"

        # 1. Plan turn: SSH host is momentarily busy (high remote load) while laptop is load-paused
        #    with another repo's waiting job ahead in the queue.
        host.forge(load=8.0, cores=2)
        plan_log = tmp_path / "plan.log"
        plan_code = (
            f"import os, sys; sys.path.insert(0, {str(ROOT / 'src')!r}); "
            "os.cpu_count = os.process_cpu_count = lambda: 2; "
            "os.getloadavg = lambda: (8.0, 0.0, 0.0); "
            "from forge.planrun import main; raise SystemExit(main())"
        )
        with plan_log.open("w", encoding="utf-8") as out:
            plan_proc = subprocess.Popen(
                [sys.executable, "-c", plan_code, "PLAN"],
                cwd=repo.path, stdout=out, stderr=subprocess.STDOUT, text=True,
            )
        procs.append(plan_proc)
        _wait_until(
            lambda: any(
                e["item"] == "PLAN" and e["waiting"]
                and e.get("wait_destination") == "this laptop and devbox"
                for e in _entries(repo)
            ) or plan_proc.poll() is not None,
            message=lambda: plan_log.read_text("utf-8"),
        )
        assert plan_proc.poll() is None, plan_log.read_text("utf-8")

        # Free ONLY the SSH box while laptop stays load-paused with other-laptop-task waiting.
        host.forge(load=0.0, cores=2)
        plan_proc.wait(timeout=30)
        assert plan_proc.returncode == 0, plan_log.read_text("utf-8")
        assert not (local_bin / "plan-turns.jsonl").exists()
        assert (remote_bin / "plan-turns.jsonl").exists()
        assert any(
            e["item"] == "other-laptop-task" and e["waiting"] and not e.get("host")
            for e in _entries(repo)
        )

        # 2. Cold read: SSH host is momentarily busy again while laptop stays load-paused.
        #    When SSH frees, the read must run on devbox (not crash on free=True or starve locally).
        host.forge(load=8.0, cores=2)
        read_log = tmp_path / "read.log"
        with read_log.open("w", encoding="utf-8") as out:
            read_proc = subprocess.Popen(
                [sys.executable, str(repo.bin / "forge"), "read", "PLAN"],
                cwd=folder, env={**os.environ, "FORGE_RUNNER": "1", "FORGE_RUNNER_AS": "claude"},
                stdout=out, stderr=subprocess.STDOUT, text=True,
            )
        procs.append(read_proc)
        _wait_until(
            lambda: any(
                e["item"] == "PLAN" and e["kind"] == "read" and e["waiting"]
                and e.get("wait_destination") == "this laptop and devbox"
                for e in _entries(repo)
            ) or read_proc.poll() is not None,
            message=lambda: read_log.read_text("utf-8"),
        )
        assert read_proc.poll() is None, read_log.read_text("utf-8")

        host.forge(load=0.0, cores=2)
        read_proc.wait(timeout=30)
        assert read_proc.returncode == 0, read_log.read_text("utf-8")
        assert "No findings." in notes.read_text("utf-8")
        assert "Forge will run this cold read on this laptop" not in read_log.read_text("utf-8")
        assert any(
            e["item"] == "other-laptop-task" and e["waiting"] and not e.get("host")
            for e in _entries(repo)
        )
        assert doc.is_file()
    finally:
        (pressure / "load").unlink(missing_ok=True)
        host.forge(load=0.0, cores=2)
        repo.forge("stop", "--repo", str(other), "other-laptop-task")
        for proc in procs:
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


def test_2_busy_ssh_work_escapes_other_repo_laptop_load_waiter(
    repo, gh, monkeypatch, sdk_data, tmp_path,
):
    host, _, _, local_log = _task(repo, monkeypatch, sdk_data, codex_fast="off")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("STUB_CODEX_TEST_COMMAND", "true")
    monkeypatch.setenv("STUB_CODEX_COMMIT", "1")
    host.forge(load=8.0, cores=2)
    pressure = tmp_path / "pressure"
    pressure.mkdir()
    (pressure / "load").touch()
    _shim_laptop_pressure(repo, pressure)

    other = _make_other_repo(repo, tmp_path, "other-laptop-work")
    waiter_log = tmp_path / "other-work.log"
    waiter = _start_laptop_waiter(repo, other, "other-laptop-work", pressure, waiter_log)
    gates: list[Path] = []
    procs: list[subprocess.Popen[str]] = [waiter]
    try:
        gate = host.home / "gate-remote-work"
        gates.append(gate)
        work_log = tmp_path / "remote-work.log"
        with work_log.open("w", encoding="utf-8") as out:
            work_proc = subprocess.Popen(
                [sys.executable, str(repo.bin / "forge"), "work", "BOARD/PAGE"],
                cwd=repo.path, env={**os.environ, "STUB_CODEX_WAIT_FOR": str(gate)},
                stdout=out, stderr=subprocess.STDOUT, text=True,
            )
        procs.append(work_proc)
        _wait_until(
            lambda: any(
                e["item"] == "BOARD/PAGE" and e["waiting"]
                and e.get("wait_destination") == "this laptop and devbox"
                for e in _entries(repo)
            ) or work_proc.poll() is not None,
            message=lambda: work_log.read_text("utf-8"),
        )
        assert work_proc.poll() is None, work_log.read_text("utf-8")

        # Free ONLY devbox: BOARD/PAGE must leapfrog the other repo's laptop-only waiter.
        host.forge(load=0.0, cores=2)
        _wait_until(
            lambda: "$ true (completed)" in work_log.read_text("utf-8") or work_proc.poll() is not None,
            message=lambda: work_log.read_text("utf-8"),
        )
        assert work_proc.poll() is None, work_log.read_text("utf-8")
        cur = _entries(repo)
        ssh_row, = [e for e in cur if e["item"] == "BOARD/PAGE"]
        other_row, = [e for e in cur if e["item"] == "other-laptop-work"]
        assert ssh_row["host"] == "devbox" and ssh_row["free"] and not ssh_row["waiting"]
        assert other_row["waiting"] and not other_row.get("host")
        assert other_row["wait_reason"] == "machine load is high"
        assert not local_log.exists() or not local_log.read_text("utf-8").strip()

        gate.touch()
        work_proc.wait(timeout=30)
        assert work_proc.returncode == 0, work_log.read_text("utf-8")
    finally:
        for gate in gates:
            gate.touch()
        (pressure / "load").unlink(missing_ok=True)
        host.forge(load=0.0, cores=2)
        repo.forge("stop", "--repo", str(other), "other-laptop-work")
        for proc in procs:
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
