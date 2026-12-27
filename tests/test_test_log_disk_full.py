import json
import os
import shlex
import subprocess
import sys

from test_lanes_agents import alive

STORY = "test-log-disk-full"

FULL_LOG = '''
import errno
from pathlib import Path

open_path = Path.open

class FullLog:
    def __init__(self, sink):
        self.sink = sink

    def __getattr__(self, name):
        return getattr(self.sink, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return self.sink.__exit__(*exc)

    def flush(self):
        raise OSError(errno.ENOSPC, "No space left on device")

def open_log(path, mode="r", *args, **kwargs):
    sink = open_path(path, mode, *args, **kwargs)
    if mode in {"w+b", "r+b"} and path.name.startswith("test-") and path.suffix == ".log":
        return FullLog(sink)
    return sink

Path.open = open_log
'''


def test_1_reports_a_full_test_log_and_stops_the_child(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("CI", "1")
    launcher = repo.bin / "forge"
    version = repo.forge("--version").stdout.split()[-1]
    pid_file = tmp_path / "child.pid"
    finished = tmp_path / "child.finished"
    child = repo.write("test_command.py", "import os, time\nfrom pathlib import Path\n"
                       f"Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                       "print('test started', flush=True)\n"
                       "time.sleep(60)\n"
                       f"Path({str(finished)!r}).touch()\n")
    repo.git("add", child.name)
    repo.git("commit", "-qm", "Add a synthetic test command")
    words = [sys.executable, str(child)]
    command = subprocess.list2cmdline(words) if os.name == "nt" else shlex.join(words)
    repo.write("forge.toml", f'version = "{version}"\ntest_place = "ci"\nfast_test = {json.dumps(command)}\n')
    launcher.write_text(FULL_LOG + launcher.read_text("utf-8"), encoding="utf-8")

    result = repo.forge("test", "--change", timeout=40)
    assert result.returncode == 1, result.stdout + result.stderr
    assert not alive(int(pid_file.read_text("utf-8")))
    assert not finished.exists()
    assert "The disk is full" in result.stdout, result.stdout + result.stderr
    assert "rerun" in result.stdout
    assert "Traceback" not in result.stderr
