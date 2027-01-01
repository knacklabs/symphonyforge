"""Forge records why a run waited in line, and which repository a pull request opened in.

Both are local history only. A wait gets a fixed reason code, never the sentence, because with a
build host that sentence names the host.
"""
import json
import subprocess
import sys

from conftest import ROOT
from test_close import env  # noqa: F401 -- pytest fixture

STORY = "CLOUD-WAIT-REASON"

# Two work rounds on a machine with one place: the second waits until the first leaves.
HELD_IN_LINE = """
import os, sys, threading
sys.path.insert(0, {src!r})
from pathlib import Path
from forge.workflows import lane_state

os.getloadavg = lambda: (0.0, 0.0, 0.0)
lane_state.memory = lambda: dict(total_bytes=16_000_000_000, available_bytes=8_000_000_000)
lane_state.busy_runners = lambda: 0
lane_state.half_cores = lambda runners=None: 1
lane_state.LANE_WAIT_NOTED = 0.3  # the five-second floor, shortened for the test
first = lane_state.join("work", Path.cwd(), "first-fix", None, None)
threading.Timer(1.5, lane_state.leave, [first]).start()
second = lane_state.join("work", Path.cwd(), "second-fix", None, None)
lane_state.leave(second)
"""
WAIT_CODES = """
import json, sys, types
sys.path.insert(0, {src!r})
from forge.workflows import lane_state

def code(kind, host=None, remote=None, **facts):
    mine = {{"remote_host": host}} if host else {{}}
    facts = {{"low_memory": False, "high_load": False, "backlog": False, **facts}}
    lane_state.update_wait_state(mine, {{}}, kind=kind, admitted=False,
                                 remote_wait=types.SimpleNamespace(wait_reason=remote), **facts)
    return mine["wait_code"]

print(json.dumps([
    code("work", low_memory=True, high_load=True), code("work", high_load=True, backlog=True),
    code("work", backlog=True), code("test"), code("work"),
    code("work", host="buildbox-7", remote="all worker places are in use"),
    code("work", host="buildbox-7", remote="memory is low"),
]))
"""


def _events(repo, name):
    history = (repo.path / ".git" / "forge" / "events.jsonl").read_text("utf-8").splitlines()
    return [event for event in map(json.loads, history) if event["event"] == name]


def test_1_a_published_pull_request_records_the_repository_gh_opened_it_in(env):
    item, _ = env.start_fix()
    closed = env.close(item)
    assert closed.returncode == 0, closed.stderr
    published = _events(env.repo, "pull request published")
    # gh answered https://github.com/acme/shop/pull/7: Forge does not choose that repository.
    assert [(event["number"], event["repo"]) for event in published] == [(7, "acme/shop")]


def test_2_a_run_held_in_line_records_why_it_waited(repo):
    done = subprocess.run([sys.executable, "-c", HELD_IN_LINE.format(src=str(ROOT / "src"))],
                          cwd=repo.path, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    waiting = [event for event in _events(repo, "lane waiting") if event["item"] == "second-fix"]
    assert [event["wait_reason"] for event in waiting] == ["worker_places_full"]
    assert waiting[0]["lane"] == "agents" and waiting[0]["kind"] == "work" and waiting[0]["lane_id"]
    admitted = {event["item"]: event for event in _events(repo, "lane admitted")}
    assert admitted["second-fix"]["wait_reason"] == "worker_places_full"
    assert admitted["second-fix"]["lane_id"] == waiting[0]["lane_id"]
    # A run that never waited has no reason, and no waiting event.
    assert "wait_reason" not in admitted["first-fix"]
    assert not [event for event in _events(repo, "lane waiting") if event["item"] == "first-fix"]


def test_3_each_wait_has_one_fixed_code_and_a_build_host_is_never_named(repo):
    done = subprocess.run([sys.executable, "-c", WAIT_CODES.format(src=str(ROOT / "src"))],
                          cwd=repo.path, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [
        "memory_low", "load_high", "test_line_full", "test_places_full", "worker_places_full",
        "worker_places_full",  # the build host waits for the same reason as this laptop
        "other",               # the reasons differ, and the sentence would name the host
    ]
