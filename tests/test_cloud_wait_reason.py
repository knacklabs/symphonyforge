"""Forge records why a run waited in line, which repo a PR opened in, and shares origin parsing.

Wait reasons and pull request repository slugs are local history only. A wait gets a fixed reason
code, never the sentence, because with a build host that sentence names the host.
"""
import json
import os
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
first = lane_state.join("work", Path.cwd(), "first-fix", None, None)
threading.Timer(0.5, lane_state.leave, [first]).start()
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


ORIGIN_MATCH = """
import json, subprocess, sys
sys.path.insert(0, {src!r})
from pathlib import Path
from forge.git import origin
from forge.workflows import ask_tool, lane_state

root = Path({root!r})
repos = []
for name in ("repo-a", "repo-b"):
    path = root / name
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/Acme/Shop.git"], cwd=path, check=True)
    (path / "forge.toml").write_text('version = "v1.2.74"\\n', encoding="utf-8")
    lane_state.remember(path)
    repos.append(path)

repo_a, repo_b = repos
cases = [
    ("https://github.com/Acme/Shop.git", "git@github.com:acme/shop.git", True),
    ("https://github.com/Acme/Shop.git", "ssh://git@ssh.github.com:443/acme/shop.git", True),
    ("https://github.com/Acme/Shop.git", "ssh://git@github.com:22/acme/shop.git", True),
    ("https://github.com/Acme/Shop.git", "git@github.com:acme/other.git", False),
    ("ssh://git@server.example/shop.git", "git@server.example:/shop.git", True),
    ("ssh://git@server.example/shop.git", "git@server.example:shop.git", False),
    ("alice@server.example:shop.git", "bob@server.example:shop.git", False),
]
results = []
for remote_a, remote_b, _expected in cases:
    subprocess.run(["git", "remote", "set-url", "origin", remote_a], cwd=repo_a, check=True)
    subprocess.run(["git", "remote", "set-url", "origin", remote_b], cwd=repo_b, check=True)
    sibling_matched = repo_b.resolve() in {{p.resolve() for p in ask_tool._sibling_checkouts(repo_a)}}
    key_a = origin._normalize_origin(remote_a, base=repo_a)
    key_b = origin._normalize_origin(remote_b, base=repo_b)
    results.append([sibling_matched, key_a == key_b, ask_tool._origin_key(repo_a) == key_a])
print(json.dumps(results))
"""


def test_4_sibling_checkouts_share_the_origin_remote_parser(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "APPDATA": str(home / "AppData" / "Roaming"),
    }
    done = subprocess.run(
        [sys.executable, "-c", ORIGIN_MATCH.format(src=str(ROOT / "src"), root=str(tmp_path))],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [
        [True, True, True],    # HTTPS vs SCP SSH for the same hosted repo
        [True, True, True],    # HTTPS vs alt SSH port 443
        [True, True, True],    # HTTPS vs explicit SSH port 22
        [False, False, True],  # different hosted repo slug
        [True, True, True],    # equivalent generic SSH absolute paths
        [False, False, True],  # absolute vs home-relative generic SSH paths
        [False, False, True],  # distinct SSH users
    ]
