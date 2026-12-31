"""GitHub rate-limit pool routing, Retry-After, backoff, shared state and unchanged PR body skip."""
import hashlib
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


def _advance_wall_clock(env):
    """Keep time.time() moving with fake_clock's offset so cooldown timestamps advance across processes."""
    clock = env.tmp / "clock" / "sitecustomize.py"
    clock.write_text(
        clock.read_text("utf-8")
        + '\nreal_time = time.time\n'
        + 'time.time = lambda: real_time() + float(offset.read_text("utf-8"))\n',
        encoding="utf-8",
    )


def _install_rate_limit_gh(env, *, failures=1, error="HTTP 429: secondary rate limit",
                           core_remaining=5000, graphql_remaining=100,
                           core_reset_offset=3600, graphql_reset_offset=600,
                           retry_after=None, token_log=False):
    stub = env.repo.bin / "gh"
    first, rest = stub.read_text("utf-8").split("\n", 1)
    code = f'''import json, os, pathlib, sys, time
here = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
attempts_log = here / "pr-view-times.jsonl"
rate_log = here / "rate-limit-calls.jsonl"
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
        if ra == "http-date":
            from datetime import datetime, timedelta, timezone
            from email.utils import format_datetime
            err += "\\nRetry-After: " + format_datetime(
                datetime.fromtimestamp(time.time() + 185, timezone.utc), usegmt=True)
        elif ra is not None:
            err += "\\nRetry-After: " + str(ra)
        print(err, file=sys.stderr)
        sys.exit(1)
if args[:2] == ["api", "rate_limit"]:
    with rate_log.open("a", encoding="utf-8") as log:
        log.write(json.dumps({{"mono": time.monotonic(), "wall": time.time()}}) + "\\n")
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
    _advance_wall_clock(env)
    item = _ready_pr(env)
    _install_rate_limit_gh(
        env,
        failures=3,
        error="HTTP 429: You have exceeded a secondary rate limit.",
        core_remaining=100,
        graphql_remaining=100,
    )
    done = env.repo.forge("merge", item, cwd=env.repo.path)
    assert done.returncode == 0, done.stdout + done.stderr
    attempts = _times(env)
    assert len(attempts) >= 4
    gaps = [attempts[i + 1]["mono"] - attempts[i]["mono"] for i in range(3)]
    assert 59 <= gaps[0] < 65, gaps
    assert 119 <= gaps[1] < 128, gaps
    assert 239 <= gaps[2] < 254, gaps


def test_4_shared_state_across_repos_and_user_isolation(env, fake_clock, monkeypatch):
    _advance_wall_clock(env)
    item, where = env.start_fix()
    _install_rate_limit_gh(
        env,
        failures=0,
        core_remaining=5000,
        graphql_remaining=5000,
        token_log=True,
    )
    token_a = "tok-alpha"
    token_b = "tok-beta"
    digest_a = hashlib.sha256(f"github.com\0{token_a}".encode("utf-8")).hexdigest()[:16]
    config_root = Path(os.environ["APPDATA" if os.name == "nt" else "XDG_CONFIG_HOME"])
    shared_a = config_root / "forge" / "github" / f"token-{digest_a}"

    # Verify check-wait locks and quota cache live under the shared per-user directory, not .git/forge.
    monkeypatch.setenv("GH_TOKEN", token_a)
    closed = env.repo.forge("close", item, cwd=where)
    assert closed.returncode == 0, closed.stdout + closed.stderr
    assert not (env.repo.path / ".git" / "forge" / "github-quota.json").exists()
    assert not list((env.repo.path / ".git" / "forge").glob("github-check-wait-*.lock"))
    assert (shared_a / "github-quota.json").exists()
    assert list(shared_a.glob("github-check-wait-*.lock"))

    # Second repo sharing XDG_CONFIG_HOME and GH_TOKEN=tok-alpha must reuse the cached quota lookup.
    repo_b = env.tmp / "repo-b"
    repo_b.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo_b)], check=True)
    probe = (
        "from forge.git import github; from pathlib import Path; import sys; "
        "github._quota(Path(sys.argv[1]))"
    )
    before_rate_calls = len(_times(env, "rate-limit-calls.jsonl"))
    res = subprocess.run(
        [sys.executable, "-c", probe, str(repo_b)],
        env={**os.environ, "GH_TOKEN": token_a},
        capture_output=True, text=True, timeout=30,
    )
    assert res.returncode == 0, res.stderr
    after_rate_calls = len(_times(env, "rate-limit-calls.jsonl"))
    assert after_rate_calls == before_rate_calls, "second repo should reuse shared per-user quota cache"

    # Active cooldown written for token_a pauses another repo on token_a, but not token_b.
    future = time.time() + 140
    (shared_a / "github-cooldown.json").write_text(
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
    probe_env_b = {**os.environ, "GH_TOKEN": token_b, "PYTHONPATH": clock_dir + os.pathsep + os.environ.get("PYTHONPATH", "")}
    res_b = subprocess.run([sys.executable, "-c", run_probe, str(repo_b)],
                           env=probe_env_b, capture_output=True, text=True, timeout=30)
    assert res_b.returncode == 0, res_b.stderr
    assert json.loads(res_b.stdout)["waited"] < 5, res_b.stdout

    probe_env_a = {**os.environ, "GH_TOKEN": token_a, "PYTHONPATH": clock_dir + os.pathsep + os.environ.get("PYTHONPATH", "")}
    res_a = subprocess.run([sys.executable, "-c", run_probe, str(repo_b)],
                           env=probe_env_a, capture_output=True, text=True, timeout=30)
    assert res_a.returncode == 0, res_a.stderr
    assert json.loads(res_a.stdout)["waited"] >= 135, res_a.stdout


def test_5_queued_merge_skips_pr_edit_when_body_unchanged(tmp_path, monkeypatch):
    from forge.workflows import merge

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls_log = tmp_path / "gh-calls.jsonl"
    gh_stub = bin_dir / "gh"
    gh_stub.write_text(
        f"""#!{sys.executable}
import json, pathlib, sys
args = sys.argv[1:]
with pathlib.Path({calls_log.as_posix()!r}).open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
if args[:2] == ["pr", "edit"]:
    sys.exit(0)
if args[:2] == ["api", "graphql"]:
    print(json.dumps({{"data": {{"enqueuePullRequest": {{"mergeQueueEntry": {{"id": "QE_1"}}}}}}}}))
    sys.exit(0)
sys.exit(1)
""",
        encoding="utf-8",
    )
    gh_stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])

    import argparse
    body = "Summary\n\nForge-merged: same-body\n\n<!-- forge-queue-head: abc123 R1 -->"
    pr = {"number": 7, "body": body.replace("\n", "\r\n")}
    queued_pr = {"id": "PR_7", "last_removal": "R1", "url": "https://github.com/acme/shop/pull/7"}
    receipt_path = repo / ".git" / "forge" / "ready.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)

    result = merge._submit_and_verify_merge(
        repo, "same-body", "fix/same-body", "main", pr, queued_pr,
        "abc123", body, {}, receipt_path, None, False, argparse.Namespace(), False,
    )
    assert result == 0
    calls = [json.loads(line) for line in calls_log.read_text("utf-8").splitlines()]
    assert not [c for c in calls if c[:2] == ["pr", "edit"]], calls
    assert any(c[:2] == ["api", "graphql"] for c in calls), calls

    # When the body actually differs, gh pr edit must still run before enqueuing.
    calls_log.unlink()
    changed_result = merge._submit_and_verify_merge(
        repo, "same-body", "fix/same-body", "main", {**pr, "body": "old body"}, queued_pr,
        "abc123", body, {}, receipt_path, None, False, argparse.Namespace(), False,
    )
    assert changed_result == 0
    calls = [json.loads(line) for line in calls_log.read_text("utf-8").splitlines()]
    assert [c[:2] for c in calls[:2]] == [["pr", "edit"], ["api", "graphql"]], calls
