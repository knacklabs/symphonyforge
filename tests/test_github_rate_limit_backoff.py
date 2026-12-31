"""GitHub rate-limit pool routing, Retry-After, backoff, shared state and unchanged PR body skip."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from test_close import env  # noqa: F401 -- pytest fixture
from test_merge_command import _merge_at_github, _ready

STORY = "github-rate-limit-backoff"


def _advance_wall_clock(env, *, seed_random=None):
    """Keep time.time() moving with fake_clock's offset so cooldown timestamps advance across processes."""
    clock = env.tmp / "clock" / "sitecustomize.py"
    extra = (
        '\nreal_time = time.time\n'
        'time.time = lambda: real_time() + float(offset.read_text("utf-8"))\n'
    )
    if seed_random is not None:
        extra += f'import random\nrandom.seed({seed_random!r})\n'
    clock.write_text(clock.read_text("utf-8") + extra, encoding="utf-8")


def _install_rate_limit_gh(env, *, failures=1, error="HTTP 429: secondary rate limit",
                           core_remaining=5000, graphql_remaining=100,
                           core_reset_offset=3600, graphql_reset_offset=600,
                           retry_after=None, token_log=False, rate_limit_fail=False,
                           users=None):
    stub = env.repo.bin / "gh"
    first, rest = stub.read_text("utf-8").split("\n", 1)
    users_map = users or {}
    code = f'''import json, os, pathlib, sys, time
here = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
attempts_log = here / "pr-view-times.jsonl"
rate_log = here / "rate-limit-calls.jsonl"
if args[:2] == ["api", "user"]:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    users_map = {users_map!r}
    uid = users_map.get(token)
    if uid is None:
        print("HTTP 401: Bad credentials", file=sys.stderr)
        sys.exit(1)
    print(json.dumps({{"id": uid, "login": "user-" + str(uid)}}))
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    count = len(attempts_log.read_text("utf-8").splitlines()) if attempts_log.exists() else 0
    entry = {{"mono": time.monotonic(), "wall": time.time()}}
    if {token_log!r}:
        entry["token"] = os.environ.get("GH_TOKEN", "")
    with attempts_log.open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\\n")
    if count < {failures!r}:
        err = {error!r}
        ra = {retry_after!r}
        # Real gh omits response headers from its formatted error unless GH_DEBUG=api is set.
        if ra is not None and os.environ.get("GH_DEBUG") == "api":
            if ra == "http-date":
                from datetime import datetime, timezone
                from email.utils import format_datetime
                ra_val = format_datetime(
                    datetime.fromtimestamp(time.time() + 185, timezone.utc), usegmt=True)
            else:
                ra_val = str(ra)
            sys.stderr.write(
                "* Request at 2026-12-31 12:00:00 +0000 UTC\\n"
                "* Request to https://api.github.com/graphql\\n"
                "< HTTP/1.1 429 Too Many Requests\\n"
                "< Content-Type: application/json\\n"
                f"< Retry-After: {{ra_val}}\\n\\n"
                '{{"message": "You have exceeded a secondary rate limit."}}\\n\\n'
                "* Request took 2ms\\n"
            )
        print(err, file=sys.stderr)
        sys.exit(1)
if args[:2] == ["api", "rate_limit"]:
    with rate_log.open("a", encoding="utf-8") as log:
        log.write(json.dumps({{"mono": time.monotonic(), "wall": time.time()}}) + "\\n")
    if {rate_limit_fail!r}:
        print("HTTP 500: Internal Server Error", file=sys.stderr)
        sys.exit(1)
    count = len(attempts_log.read_text("utf-8").splitlines()) if attempts_log.exists() else 0
    recovered = count > {failures!r}
    now = int(time.time())
    print(json.dumps({{"resources": {{
        "core": {{"limit": 5000, "remaining": 5000 if recovered else {core_remaining!r},
                  "reset": now + {core_reset_offset!r}}},
        "graphql": {{"limit": 5000, "remaining": 5000 if recovered else {graphql_remaining!r},
                     "reset": now + {graphql_reset_offset!r}}},
    }}}}))
    sys.exit(0)
'''
    stub.write_text(first + "\n" + code + rest, "utf-8")


def _ready_pr(env):
    item, where = _ready(env)
    head = env.repo.git("rev-parse", "HEAD", cwd=where)
    env.gh.respond("pr", "view", stdout=json.dumps({
        "number": 7, "state": "OPEN", "baseRefName": "main", "headRefOid": head,
        "headRefName": "fix/tidy-readme", "title": "Tidy readme", "isDraft": False}))
    _merge_at_github(env)
    return item


def _times(env, name="pr-view-times.jsonl"):
    path = env.repo.bin / name
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


@pytest.mark.platform
def test_1_gh_pr_maps_to_graphql_quota_pool(env, fake_clock):
    _advance_wall_clock(env)
    item = _ready_pr(env)
    # Expire the failed quota cache entry left by _ready()'s close command.
    (env.tmp / "clock" / "elapsed").write_text("61", encoding="utf-8")
    _install_rate_limit_gh(
        env,
        failures=1,
        error="API rate limit exceeded for user (HTTP 403)",
        core_remaining=5000,
        graphql_remaining=0,
        core_reset_offset=3600,
        graphql_reset_offset=600,
    )
    done = env.repo.forge("merge", item, cwd=env.repo.path)
    assert done.returncode == 0, done.stdout + done.stderr
    attempts = _times(env)
    assert len(attempts) >= 2
    waited = attempts[1]["mono"] - attempts[0]["mono"]
    # Mapping gh pr view to graphql waits for graphql's 600s reset (+3s margin), not a 60s core fallback.
    assert 600 <= waited < 610, f"expected graphql reset wait (~603s), got {waited:.1f}s"


@pytest.mark.parametrize("retry_after", [185, "http-date"])
def test_2_retry_after_header_is_honored(env, fake_clock, retry_after):
    _advance_wall_clock(env)
    item = _ready_pr(env)
    _install_rate_limit_gh(
        env,
        failures=1,
        error="HTTP 429: You have exceeded a secondary rate limit.",
        retry_after=retry_after,
    )
    done = env.repo.forge("merge", item, cwd=env.repo.path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "* Request at " not in done.stderr
    attempts = _times(env)
    assert len(attempts) >= 2
    waited = attempts[1]["mono"] - attempts[0]["mono"]
    assert 183 <= waited < 192, f"expected Retry-After wait (~185s), got {waited:.1f}s"
    during_wait = [
        call for call in _times(env, "rate-limit-calls.jsonl")
        if attempts[0]["mono"] <= call["mono"] <= attempts[1]["mono"]
    ]
    assert not during_wait, f"Retry-After should not poll rate_limit: {during_wait}"


def test_3_secondary_rate_limits_use_exponential_backoff_with_bounded_jitter(env, fake_clock):
    # random.seed(0) yields first three uniforms (0.844, 0.758, 0.421), adding >1s jitter each step.
    _advance_wall_clock(env, seed_random=0)
    item = _ready_pr(env)
    _install_rate_limit_gh(
        env,
        failures=3,
        error="HTTP 429: You have exceeded a secondary rate limit.",
        rate_limit_fail=True,
    )
    done = env.repo.forge("merge", item, cwd=env.repo.path)
    assert done.returncode == 0, done.stdout + done.stderr
    attempts = _times(env)
    assert len(attempts) >= 4
    gaps = [attempts[i + 1]["mono"] - attempts[i]["mono"] for i in range(3)]
    for gap, base in zip(gaps, (60, 120, 240)):
        # Distinguish jittered exponential backoff from plain 60/120/240 doubling when quota lookup fails.
        assert base + 1.0 < gap < base + base * 0.05 + 2.0, gaps


@pytest.mark.platform
def test_4_shared_state_across_repos_and_user_isolation(env, fake_clock, monkeypatch):
    _advance_wall_clock(env)
    item, where = env.start_fix()
    token_a1 = "tok-alpha-1"
    token_a2 = "tok-alpha-2"
    token_b = "tok-beta"
    _install_rate_limit_gh(
        env,
        failures=0,
        core_remaining=5000,
        graphql_remaining=5000,
        token_log=True,
        users={token_a1: 1001, token_a2: 1001, "": 1001, token_b: 2002},
    )
    config_root = Path(os.environ["APPDATA" if os.name == "nt" else "XDG_CONFIG_HOME"])
    gh_config = env.tmp / "gh-config"
    gh_config.mkdir()
    (gh_config / "hosts.yml").write_text("github.com:\n  user: alice\n", encoding="utf-8")
    monkeypatch.setenv("GH_CONFIG_DIR", str(gh_config))
    shared_alice = config_root / "forge" / "github" / "id-1001"

    # Verify check-wait locks and quota cache live under the account-ID directory, not .git/forge.
    monkeypatch.setenv("GH_TOKEN", token_a1)
    closed = env.repo.forge("close", item, cwd=where)
    assert closed.returncode == 0, closed.stdout + closed.stderr
    assert not (env.repo.path / ".git" / "forge" / "github-quota.json").exists()
    assert not list((env.repo.path / ".git" / "forge").glob("github-check-wait-*.lock"))
    assert (shared_alice / "github-quota.json").exists()
    assert list(shared_alice.glob("github-check-wait-*.lock"))

    repo_b = env.tmp / "repo-b"
    repo_b.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo_b)], check=True)
    probe = (
        "from forge.git import github; from pathlib import Path; import sys; "
        "github._quota(Path(sys.argv[1]))"
    )
    before_rate_calls = len(_times(env, "rate-limit-calls.jsonl"))
    # Different PAT belonging to the same GitHub account reuses the cached quota lookup.
    res_a2 = subprocess.run(
        [sys.executable, "-c", probe, str(repo_b)],
        env={**os.environ, "GH_TOKEN": token_a2},
        capture_output=True, text=True, timeout=30,
    )
    assert res_a2.returncode == 0, res_a2.stderr
    # gh login (no GH_TOKEN) belonging to the same GitHub account also reuses the cached quota lookup.
    login_env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    res_login = subprocess.run(
        [sys.executable, "-c", probe, str(repo_b)],
        env=login_env,
        capture_output=True, text=True, timeout=30,
    )
    assert res_login.returncode == 0, res_login.stderr
    assert len(_times(env, "rate-limit-calls.jsonl")) == before_rate_calls

    # Active cooldown for account 1001 pauses another PAT and gh login on 1001, but not account 2002.
    future = time.time() + 140
    (shared_alice / "github-cooldown.json").write_text(
        json.dumps({"until": future, "attempts": 1, "updated_at": time.time()}),
        encoding="utf-8",
    )
    run_probe = (
        "import json, subprocess, sys, time; from pathlib import Path; "
        "from forge.git import github; github.wait_for_reset = True; "
        "t0 = time.monotonic(); "
        "github.run(('gh', 'pr', 'view', '1'), "
        "lambda: subprocess.CompletedProcess(('gh',), 0, '{}', ''), Path(sys.argv[1])); "
        "print(json.dumps({'waited': time.monotonic() - t0}))"
    )
    clock_dir = str(env.tmp / "clock")
    base_py = clock_dir + os.pathsep + os.environ.get("PYTHONPATH", "")
    res_b = subprocess.run(
        [sys.executable, "-c", run_probe, str(repo_b)],
        env={**os.environ, "GH_TOKEN": token_b, "PYTHONPATH": base_py},
        capture_output=True, text=True, timeout=30,
    )
    assert res_b.returncode == 0, res_b.stderr
    assert json.loads(res_b.stdout)["waited"] < 5, res_b.stdout

    res_a2_wait = subprocess.run(
        [sys.executable, "-c", run_probe, str(repo_b)],
        env={**os.environ, "GH_TOKEN": token_a2, "PYTHONPATH": base_py},
        capture_output=True, text=True, timeout=30,
    )
    assert res_a2_wait.returncode == 0, res_a2_wait.stderr
    assert json.loads(res_a2_wait.stdout)["waited"] >= 135, res_a2_wait.stdout

    # Write a fresh cooldown after res_a2_wait cleared the previous one on success.
    future = time.time() + float((env.tmp / "clock" / "elapsed").read_text("utf-8")) + 140
    (shared_alice / "github-cooldown.json").write_text(
        json.dumps({"until": future, "attempts": 1, "updated_at": future - 140}),
        encoding="utf-8",
    )
    res_login_wait = subprocess.run(
        [sys.executable, "-c", run_probe, str(repo_b)],
        env={**login_env, "PYTHONPATH": base_py},
        capture_output=True, text=True, timeout=30,
    )
    assert res_login_wait.returncode == 0, res_login_wait.stderr
    assert json.loads(res_login_wait.stdout)["waited"] >= 135, res_login_wait.stdout


@pytest.mark.platform
def test_5_queued_merge_skips_pr_edit_when_body_unchanged(env):
    item, where = _ready(env)
    head = env.repo.git("rev-parse", "HEAD", cwd=where)
    state_file = env.repo.bin / "queued-pr.json"
    state_file.write_text(
        json.dumps({
            "number": 7,
            "id": "PR_7",
            "state": "OPEN",
            "baseRefName": "main",
            "headRefName": "fix/tidy-readme",
            "headRefOid": head,
            "title": "Tidy readme",
            "isDraft": False,
            "url": "https://github.com/acme/shop/pull/7",
            "body": "old body",
            "queued": False,
        }),
        encoding="utf-8",
    )
    calls_log = env.repo.bin / "queue-gh-calls.jsonl"
    stub = env.repo.bin / "gh"
    first, rest = stub.read_text("utf-8").split("\n", 1)
    code = f'''import json, pathlib, sys
args = sys.argv[1:]
state_path = pathlib.Path({state_file.as_posix()!r})
calls_path = pathlib.Path({calls_log.as_posix()!r})
def log_call():
    with calls_path.open("a", encoding="utf-8") as log:
        log.write(json.dumps(args) + "\\n")
if args[:2] == ["pr", "view"]:
    log_call()
    pr = json.loads(state_path.read_text("utf-8"))
    if "--jq" in args:
        print(pr["state"])
        sys.exit(0)
    if "--json" in args:
        fields = [f.strip() for f in args[args.index("--json") + 1].split(",") if f.strip()]
        print(json.dumps({{k: pr[k] for k in fields if k in pr}}))
        sys.exit(0)
if args[:2] == ["pr", "edit"]:
    log_call()
    pr = json.loads(state_path.read_text("utf-8"))
    pr["body"] = pathlib.Path(args[args.index("--body-file") + 1]).read_text("utf-8")
    state_path.write_text(json.dumps(pr), encoding="utf-8")
    sys.exit(0)
if args[:2] == ["api", "graphql"]:
    log_call()
    pr = json.loads(state_path.read_text("utf-8"))
    query = " ".join(args)
    if "enqueuePullRequest" in query:
        pr["queued"] = True
        state_path.write_text(json.dumps(pr), encoding="utf-8")
        print(json.dumps({{"data": {{"enqueuePullRequest": {{"mergeQueueEntry": {{"id": "QE_1"}}}}}}}}))
        sys.exit(0)
    if "mergeQueue" in query:
        print(json.dumps({{"data": {{"repository": {{
            "mergeQueue": {{"id": "QUEUE"}},
            "pullRequest": {{
                "id": pr["id"],
                "state": pr["state"],
                "headRefOid": pr["headRefOid"],
                "url": pr["url"],
                "body": pr["body"],
                "mergeQueueEntry": {{"id": "QE_1"}} if pr["queued"] else None,
                "timelineItems": {{"nodes": []}},
            }},
        }}}}}}))
        sys.exit(0)
'''
    stub.write_text(first + "\n" + code + rest, "utf-8")

    # First run: PR body differs ("old body"), so gh pr edit must run before enqueuePullRequest.
    first_run = env.repo.forge("merge", item, cwd=env.repo.path)
    assert first_run.returncode == 0, first_run.stdout + first_run.stderr
    calls = [json.loads(line) for line in calls_log.read_text("utf-8").splitlines()]
    edits = [i for i, c in enumerate(calls) if c[:2] == ["pr", "edit"]]
    enqueues = [i for i, c in enumerate(calls) if c[:2] == ["api", "graphql"] and "enqueuePullRequest" in " ".join(c)]
    assert edits and enqueues and edits[-1] < enqueues[0], calls

    # Second run: PR body already matches the generated body (with CRLF), so gh pr edit must be skipped.
    pr = json.loads(state_file.read_text("utf-8"))
    pr["queued"] = False
    pr["body"] = pr["body"].replace("\r\n", "\n").replace("\n", "\r\n")
    state_file.write_text(json.dumps(pr), encoding="utf-8")
    calls_log.unlink()

    second_run = env.repo.forge("merge", item, cwd=env.repo.path)
    assert second_run.returncode == 0, second_run.stdout + second_run.stderr
    calls = [json.loads(line) for line in calls_log.read_text("utf-8").splitlines()]
    assert not [c for c in calls if c[:2] == ["pr", "edit"]], calls
    assert any(c[:2] == ["api", "graphql"] and "enqueuePullRequest" in " ".join(c) for c in calls), calls
