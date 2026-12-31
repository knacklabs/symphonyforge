"""Prove idle SSH box rounds escape laptop-blocked waiters across work, plan, read, and land.

Test audit:
1. Protects that when laptop load is high and another repo holds a load-paused laptop-only
   waiter (`waiting=True`, `machine load is high`) ahead in the machine queue, a repo with
   `boxes = "ssh"` still admits a momentarily-busy SSH box's plan turn, cold read, and work
   turn onto the SSH box as soon as the box frees, without crashing on `free=True` cold reads
   or starving behind the laptop waiter, and keeping laptop-only waiters cleanly separated.
   Also protects that `forge lanes` tracks active SSH rounds separately from laptop capacity
   while the round is held, and that `forge land --all` tracks laptop and SSH remote box
   capacity separately so laptop-bound closes cannot exhaust the remote slot allowance (and
   vice versa), including when an SSH-assigned close falls back to the laptop.
2. Credible regressions: calling `candidate(..., allow_busy=False)` without `remote_wait` in
   `plan_turn` or `read_candidate` (trapping plan/read turns on the overloaded laptop after the
   SSH box becomes idle), crashing `CapacityWatch.try_admit` on `lane.index(mine)` for `read`
   entries (`free=True`), letting laptop-only waiters ahead in `lane` count against a remote
   host's free slots, charging active SSH workers to laptop capacity in `forge lanes`, summing
   `machine.half_cores() + remote_limit` in `land._queue` so two laptop-bound closes exhaust
   both permits and starve an SSH-capable close, or letting an SSH-assigned close fall back to
   the laptop without acquiring a free local permit through the wait/resume protocol.
3. Closest existing test: `tests/test_dispatch.py::test_3_free_machine_starts_and_queue_names_wait`,
   `tests/test_ssh_capacity.py::test_3_remote_slot_and_round_wake_waiters`, and
   `tests/test_land_releases_check_wait_slots.py::test_1_a_check_wait_admits_independent_close_but_keeps_order_and_backpressure`.
   New tests (`new`): existing tests never queue a plan turn or cold read behind a momentarily
   busy SSH host while another repo holds a load-paused laptop-only waiter under high load, nor
   run `forge land --all` with separate laptop and SSH capacities.
4. No production seam is needed; tests run real `forge work`, `forge read`, `forge.planrun`,
   `forge lanes --json`, `forge land --all`, and `forge stop` subprocesses against `tests/ssh_host.py`.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import ROOT, _end_left, machine_cores
from ssh_host import setup_machine
from test_close import CLEAN, PIN, env  # noqa: F401 -- pytest fixture used by land
from test_codex_worker import sdk_data  # noqa: F401 -- pytest fixture
from test_land import _agent, land  # noqa: F401 -- pytest fixture
from test_queue_land_all import _fix, _settings, client  # noqa: F401 -- pytest fixture
from test_runner_moves_approved_work_to_merge import _idle_macos_memory
from test_runner_plans_a_story_to_approval import _plan_stub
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
    work_started = host.home / "remote-work-started.json"
    work_gate = host.home / "remote-work-go"
    local_work_started = local_bin / "local-work-started.json"
    local_sdk = local_bin / "claude_agent_sdk/__init__.py"
    local_sdk.write_text(local_sdk.read_text("utf-8").replace(
        "    yield ResultMessage(session_id=session, result=result)",
        f"""    if options.permission_mode != "plan" and not prompt.startswith(("Write the plan for ", "Answer the cold read for ")):
        Path({local_work_started.as_posix()!r}).write_text(json.dumps({{"cwd": os.getcwd(), "pid": os.getpid()}}), "utf-8")
    yield ResultMessage(session_id=session, result=result)""",
    ), "utf-8")
    sdk = remote_bin / "claude_agent_sdk/__init__.py"
    sdk.write_text(sdk.read_text("utf-8").replace(
        "    yield ResultMessage(session_id=session, result=result)",
        f"""    if options.permission_mode == "plan":
        result = "No findings."
    elif not prompt.startswith(("Write the plan for ", "Answer the cold read for ")):
        Path({work_started.as_posix()!r}).write_text(json.dumps({{"cwd": os.getcwd(), "pid": os.getpid()}}), "utf-8")
        _deadline = __import__("time").monotonic() + 60
        while not Path({work_gate.as_posix()!r}).exists() and __import__("time").monotonic() < _deadline:
            await asyncio.sleep(0.05)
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

        # 3. Work round: SSH box is momentarily busy while laptop stays load-paused with
        #    other-laptop-task waiting ahead. Once SSH frees, the remote worker executes it
        #    before laptop pressure is released, and forge lanes tracks remote and laptop
        #    capacity separately while the remote round is actively held on devbox.
        started_fix = repo.forge("fix", "start", "Remote work under load", "--done", "Finish remote work")
        assert started_fix.returncode == 0, started_fix.stdout + started_fix.stderr
        fix_tree = Path(started_fix.stdout.splitlines()[0].rsplit(" in ", 1)[1])
        fix_record = fix_tree / ".factory/fixes/remote-work-under-load.json"
        fix_record.write_text(json.dumps({
            **json.loads(fix_record.read_text("utf-8")),
            "scope": ["remote-work-under-load.txt"],
        }), "utf-8")
        repo.git("commit", "-qam", "Record scope", cwd=fix_tree)

        host.forge(load=8.0, cores=2)
        work_log = tmp_path / "work.log"
        with work_log.open("w", encoding="utf-8") as out:
            work_proc = subprocess.Popen(
                [sys.executable, str(repo.bin / "forge"), "work", "remote-work-under-load"],
                cwd=repo.path, env={**os.environ, "FORGE_RUNNER": "1"},
                stdout=out, stderr=subprocess.STDOUT, text=True,
            )
        procs.append(work_proc)
        _wait_until(
            lambda: any(
                e["item"] == "remote-work-under-load" and e["waiting"]
                and e.get("wait_destination") == "this laptop and devbox"
                for e in _entries(repo)
            ) or work_started.exists() or work_proc.poll() is not None,
            message=lambda: work_log.read_text("utf-8"),
        )
        assert work_proc.poll() is None, work_log.read_text("utf-8")

        host.forge(load=0.0, cores=2)
        _wait_until(
            lambda: work_started.exists() or work_proc.poll() is not None,
            timeout=45.0,
            message=lambda: work_log.read_text("utf-8"),
        )
        assert work_started.exists(), work_log.read_text("utf-8")
        assert (pressure / "load").exists()
        assert not local_work_started.exists()

        lanes_json = json.loads(repo.forge("lanes", "--json").stdout)["agents"]
        assert lanes_json["size"] == 1, lanes_json
        active_ssh, = [e for e in lanes_json["entries"] if e["item"] == "remote-work-under-load"]
        assert active_ssh["host"] == "devbox", active_ssh
        assert active_ssh["free"] is True and active_ssh["waiting"] is False, active_ssh
        wait_entry, = [e for e in lanes_json["entries"] if e["item"] == "other-laptop-task"]
        assert wait_entry["waiting"] is True, wait_entry
        assert wait_entry.get("wait_reason") == "machine load is high", wait_entry
        assert not wait_entry.get("host"), wait_entry
        lanes_text = repo.forge("lanes").stdout
        assert "remote-work-under-load (work, running) on devbox" in lanes_text, lanes_text

        work_gate.touch()
        work_proc.wait(timeout=30)
        assert work_proc.returncode == 0, work_log.read_text("utf-8")
        assert not local_work_started.exists()
        assert any(
            e["item"] == "other-laptop-task" and e["waiting"]
            and e.get("wait_reason") == "machine load is high" and not e.get("host")
            for e in _entries(repo)
        )
    finally:
        work_gate.touch()
        (pressure / "load").unlink(missing_ok=True)
        host.forge(load=0.0, cores=2)
        repo.forge("stop", "--repo", str(other), "other-laptop-task")
        for proc in procs:
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


@pytest.mark.timeout(180)
def test_2_land_all_tracks_remote_and_laptop_slots_independently(
    client, monkeypatch, sdk_data,
):
    """forge land --all keeps laptop capacity (1) and SSH remote capacity (1) separate."""
    env = client
    _idle_macos_memory(env.repo)
    machine_cores(env.repo, 2)  # 1 laptop place
    _settings(env, boxes="ssh", tools="both")
    host, _ = setup_machine(env.repo, monkeypatch, sdk_data)
    host.forge(cores=2)  # 1 remote SSH place
    host.program("codex", '''if [ "$1 $2" = "login status" ]; then exit 0; fi
printf '%s\n' '{"type":"thread.started","thread_id":"host-land-review"}' \\
    '{"type":"turn.completed","usage":{"input_tokens":11,"output_tokens":3}}'
''')
    skill = host.home / ".codex/skills/autoreview"
    helper = skill / "scripts/autoreview"
    helper.parent.mkdir(parents=True, exist_ok=True)
    remote_starts = host.home / "remote-review-starts.jsonl"
    remote_stub = (ROOT / "tests/stubs/autoreview").read_text("utf-8")
    gate_hook = f'''home = Path.home()
_diff = subprocess.run(["git", "diff", args[args.index("--base") + 1] + "...HEAD"],
                       capture_output=True, text=True).stdout if "--base" in args else ""
_slug = next((name for name in ("local-a", "local-b", "ssh-c", "ssh-d") if f"{{name}}.py" in _diff), "")
if _slug:
    with (home / "remote-review-starts.jsonl").open("a", encoding="utf-8") as _out:
        _out.write(json.dumps({{"fix": _slug, "at": __import__("time").time()}}) + "\\n")
    _gate = home / f"go-{{_slug}}"
    _deadline = __import__("time").monotonic() + 90
    while not _gate.exists() and __import__("time").monotonic() < _deadline:
        __import__("time").sleep(0.05)
'''
    helper.write_text(
        remote_stub.replace('Path(os.environ["AUTOREVIEW_STUB"])', 'Path.home() / "reviews.json"')
                   .replace('head = subprocess.run', gate_hook + 'head = subprocess.run', 1),
        encoding="utf-8",
    )
    (skill / ".upstream-sha").write_text(PIN, encoding="utf-8")
    (host.home / "reviews.json").write_text(json.dumps([CLEAN]), encoding="utf-8")

    # local-a and local-b use claude review (absent on devbox -> laptop-bound).
    # ssh-c and ssh-d use codex review (installed + pinned on devbox -> remote).
    _fix(env, monkeypatch, "local-a", 1, {"local-a.py": "LOCAL_A = True\n"}, worker="codex", reviewer="claude")
    _fix(env, monkeypatch, "local-b", 2, {"local-b.py": "LOCAL_B = True\n"}, worker="codex", reviewer="claude")
    _fix(env, monkeypatch, "ssh-c", 3, {"ssh-c.py": "SSH_C = True\n"}, worker="claude", reviewer="codex")
    _fix(env, monkeypatch, "ssh-d", 4, {"ssh-d.py": "SSH_D = True\n"}, worker="claude", reviewer="codex")

    local_gates = {slug: env.tmp / f"go-{slug}" for slug in ("local-a", "local-b")}
    remote_gates = {slug: host.home / f"go-{slug}" for slug in ("ssh-c", "ssh-d")}
    for slug, gate in local_gates.items():
        (env.tmp / f"wait-{slug}").write_text(gate.as_posix(), encoding="utf-8")

    local_starts_file = env.tmp / "review-starts.jsonl"

    def _started(path: Path) -> set[str]:
        if not path.exists():
            return set()
        return {json.loads(line)["fix"] for line in path.read_text("utf-8").splitlines() if line.strip()}

    output_file = env.tmp / "land-ssh-independent.out"
    with output_file.open("w", encoding="utf-8") as sink:
        proc = subprocess.Popen(
            [sys.executable, str(env.repo.bin / "forge"), "land", "--all"],
            cwd=env.repo.path, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT,
        )
    try:
        # 1. local-a fills the 1 laptop slot and ssh-c starts on the idle SSH box in parallel;
        #    neither local-b nor ssh-d may cross-consume the other pool's permit.
        _until_args = lambda: (
            ("local-a" in _started(local_starts_file) and "ssh-c" in _started(remote_starts))
            or proc.poll() is not None
        )
        _wait_until(_until_args, timeout=60.0, message=lambda: output_file.read_text("utf-8"))
        assert proc.poll() is None, output_file.read_text("utf-8")
        out_1 = output_file.read_text("utf-8")
        assert "Starting local-b." not in out_1, out_1
        assert "Starting ssh-d." not in out_1, out_1
        assert "local-b" not in _started(local_starts_file)
        assert "ssh-d" not in _started(remote_starts)

        # 2. Release only ssh-c while local-a stays held: remote slot frees for ssh-d,
        #    and laptop-bound local-b must remain waiting.
        remote_gates["ssh-c"].touch()
        _wait_until(
            lambda: ("ssh-c merged." in output_file.read_text("utf-8")
                     and "ssh-d" in _started(remote_starts))
            or proc.poll() is not None,
            timeout=60.0,
            message=lambda: output_file.read_text("utf-8"),
        )
        assert proc.poll() is None, output_file.read_text("utf-8")
        out_2 = output_file.read_text("utf-8")
        assert "Starting local-b." not in out_2, out_2
        assert "local-b" not in _started(local_starts_file)

        # 3. Release only local-a while ssh-d stays held on devbox: laptop slot frees for local-b.
        local_gates["local-a"].touch()
        _wait_until(
            lambda: ("local-a merged." in output_file.read_text("utf-8")
                     and "local-b" in _started(local_starts_file))
            or proc.poll() is not None,
            timeout=60.0,
            message=lambda: output_file.read_text("utf-8"),
        )
        assert proc.poll() is None, output_file.read_text("utf-8")
        assert not remote_gates["ssh-d"].exists()

        # 4. Release the remaining two items and verify all four merged cleanly on their own hosts.
        local_gates["local-b"].touch()
        remote_gates["ssh-d"].touch()
        assert proc.wait(timeout=90) == 0, output_file.read_text("utf-8")
        final_out = output_file.read_text("utf-8")
        assert "Merged (4):" in final_out, final_out
        assert _started(local_starts_file) == {"local-a", "local-b"}
        assert _started(remote_starts) == {"ssh-c", "ssh-d"}
    finally:
        for gate in (*local_gates.values(), *remote_gates.values()):
            gate.touch()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=20)
        _end_left(env.tmp)


@pytest.mark.timeout(180)
def test_3_land_all_remote_fallback_waits_for_laptop_slot(
    client, monkeypatch, sdk_data,
):
    """An SSH-assigned close that falls back locally waits for a free laptop permit and frees its remote slot."""
    env = client
    _idle_macos_memory(env.repo)
    machine_cores(env.repo, 2)  # 1 laptop place
    _settings(env, boxes="ssh", tools="both")
    host, _ = setup_machine(env.repo, monkeypatch, sdk_data)
    host.forge(cores=2)  # 1 remote SSH place
    host.program("codex", '''if [ "$1 $2" = "login status" ]; then exit 0; fi
printf '%s\n' '{"type":"thread.started","thread_id":"host-land-fallback"}' \\
    '{"type":"turn.completed","usage":{"input_tokens":11,"output_tokens":3}}'
''')
    skill = host.home / ".codex/skills/autoreview"
    helper = skill / "scripts/autoreview"
    helper.parent.mkdir(parents=True, exist_ok=True)
    remote_starts = host.home / "remote-review-starts.jsonl"
    remote_stub = (ROOT / "tests/stubs/autoreview").read_text("utf-8")
    gate_hook = '''home = Path.home()
_diff = subprocess.run(["git", "diff", args[args.index("--base") + 1] + "...HEAD"],
                       capture_output=True, text=True).stdout if "--base" in args else ""
_slug = next((name for name in ("local-a", "ssh-b", "ssh-c") if f"{name}.py" in _diff), "")
if _slug:
    with (home / "remote-review-starts.jsonl").open("a", encoding="utf-8") as _out:
        _out.write(json.dumps({"fix": _slug, "at": __import__("time").time()}) + "\\n")
    _gate = home / f"go-{_slug}"
    _deadline = __import__("time").monotonic() + 90
    while not _gate.exists() and __import__("time").monotonic() < _deadline:
        __import__("time").sleep(0.05)
'''
    helper.write_text(
        remote_stub.replace('Path(os.environ["AUTOREVIEW_STUB"])', 'Path.home() / "reviews.json"')
                   .replace('head = subprocess.run', gate_hook + 'head = subprocess.run', 1),
        encoding="utf-8",
    )
    (skill / ".upstream-sha").write_text(PIN, encoding="utf-8")
    (host.home / "reviews.json").write_text(json.dumps([CLEAN]), encoding="utf-8")

    # local-a fills the 1 laptop slot (claude review, absent on devbox).
    # ssh-b and ssh-c are classified remote (codex review, installed + pinned on devbox).
    _fix(env, monkeypatch, "local-a", 1, {"local-a.py": "LOCAL_A = True\n"}, worker="codex", reviewer="claude")
    _fix(env, monkeypatch, "ssh-b", 2, {"ssh-b.py": "SSH_B = True\n"}, worker="claude", reviewer="codex")
    _fix(env, monkeypatch, "ssh-c", 3, {"ssh-c.py": "SSH_C = True\n"}, worker="claude", reviewer="codex")

    local_gates = {slug: env.tmp / f"go-{slug}" for slug in ("local-a", "ssh-b")}
    remote_gates = {"ssh-c": host.home / "go-ssh-c"}
    for slug, gate in local_gates.items():
        (env.tmp / f"wait-{slug}").write_text(gate.as_posix(), encoding="utf-8")

    # Only inside the ssh-b child, simulate devbox turning busy when review placement runs.
    fallback_hit = env.tmp / "ssh-b-fallback-hit"
    site = env.tmp / "fallback-site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(
        "import os, pathlib, sys\n"
        "if os.environ.get('FORGE_LAND_QUEUED') == '1' and sys.argv[1:] == ['land', 'ssh-b']:\n"
        "    from forge.adapters import box\n"
        "    from forge.workflows import box_ssh_rounds\n"
        "    _orig_ready = box_ssh_rounds.ready\n"
        "    def _busy_ready(saved, version, family, operation):\n"
        "        if operation == 'review':\n"
        f"            pathlib.Path({fallback_hit.as_posix()!r}).touch()\n"
        "            raise box.ProviderError('busy', 'devbox is busy')\n"
        "        return _orig_ready(saved, version, family, operation)\n"
        "    box_ssh_rounds.ready = _busy_ready\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(site) + os.pathsep + os.environ.get("PYTHONPATH", ""))

    local_starts_file = env.tmp / "review-starts.jsonl"

    def _started(path: Path) -> set[str]:
        if not path.exists():
            return set()
        return {json.loads(line)["fix"] for line in path.read_text("utf-8").splitlines() if line.strip()}

    output_file = env.tmp / "land-ssh-fallback.out"
    with output_file.open("w", encoding="utf-8") as sink:
        proc = subprocess.Popen(
            [sys.executable, str(env.repo.bin / "forge"), "land", "--all"],
            cwd=env.repo.path, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT,
        )
    try:
        # local-a holds the 1 laptop slot; ssh-b falls back and pauses for a laptop permit,
        # releasing its remote slot so ssh-c runs on devbox immediately.
        _wait_until(
            lambda: (
                "local-a" in _started(local_starts_file)
                and fallback_hit.exists()
                and "ssh-c" in _started(remote_starts)
            ) or proc.poll() is not None,
            timeout=60.0,
            message=lambda: output_file.read_text("utf-8"),
        )
        assert proc.poll() is None, output_file.read_text("utf-8")
        # Give a moment to catch any premature local execution by ssh-b.
        time.sleep(0.5)
        assert "ssh-b" not in _started(local_starts_file), output_file.read_text("utf-8")

        # Release local-a: ssh-b now acquires the freed laptop permit and runs locally.
        local_gates["local-a"].touch()
        _wait_until(
            lambda: ("local-a merged." in output_file.read_text("utf-8")
                     and "ssh-b" in _started(local_starts_file))
            or proc.poll() is not None,
            timeout=60.0,
            message=lambda: output_file.read_text("utf-8"),
        )
        assert proc.poll() is None, output_file.read_text("utf-8")

        local_gates["ssh-b"].touch()
        remote_gates["ssh-c"].touch()
        assert proc.wait(timeout=90) == 0, output_file.read_text("utf-8")
        final_out = output_file.read_text("utf-8")
        assert "Forge will run this review on this laptop because devbox is busy." in final_out, final_out
        assert "Merged (3):" in final_out, final_out
        assert _started(local_starts_file) == {"local-a", "ssh-b"}
        assert _started(remote_starts) == {"ssh-c"}
    finally:
        for gate in (*local_gates.values(), *remote_gates.values()):
            gate.touch()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=20)
        _end_left(env.tmp)
