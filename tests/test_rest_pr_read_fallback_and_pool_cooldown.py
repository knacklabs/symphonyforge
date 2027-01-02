"""Pool-scoped GitHub cooldowns and REST fallbacks for pr view, pr list, watched_request and pull_batch."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_close import env  # noqa: F401 -- pytest fixture
from test_github_rate_limit_backoff import _advance_wall_clock

pytestmark = pytest.mark.platform
STORY = "FIX-REST-PR-READ-FALLBACK"


def _run_probe(env, code: str, *, extra_env: dict[str, str] | None = None) -> dict:
    clock_dir = str(env.tmp / "clock")
    base_py = clock_dir + os.pathsep + os.environ.get("PYTHONPATH", "")
    run_env = {**os.environ, "PYTHONPATH": base_py, **(extra_env or {})}
    res = subprocess.run(
        [sys.executable, "-c", code, str(env.repo.path)],
        env=run_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    return json.loads(res.stdout)


def _install_gh_stub(env, body: str) -> None:
    stub = env.repo.bin / "gh"
    first, rest = stub.read_text("utf-8").split("\n", 1)
    stub.write_text(first + "\n" + body + "\n" + rest, "utf-8")


def _read_events(env, name: str = "events.jsonl") -> list[dict]:
    path = env.repo.bin / name
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


def test_1_graphql_cooldown_does_not_block_rest_core_calls(env, fake_clock, monkeypatch):
    _advance_wall_clock(env)
    monkeypatch.setenv("GH_TOKEN", "tok-pool-test")
    _install_gh_stub(
        env,
        """import json, sys
args = sys.argv[1:]
if args[:2] == ["api", "user"]:
    print(json.dumps({"id": 4242, "login": "pool-tester"}))
    sys.exit(0)
""",
    )
    data = _run_probe(
        env,
        """import json, subprocess, sys, time
from pathlib import Path
from forge.git import github
cwd = Path(sys.argv[1])
github.wait_for_reset = True

# Record a graphql cooldown (both nested and verify core is unblocked).
due_gql = github._record_cooldown(time.time(), cwd=cwd, pool="graphql", retry_after=300.0)
assert github._active_cooldown_until(cwd, pool="graphql") is not None
assert github._active_cooldown_until(cwd, pool="core") is None

t0 = time.monotonic()
done = github.run(
    ("gh", "api", "repos/{owner}/{repo}/commits/abc123/check-runs"),
    lambda: subprocess.CompletedProcess(("gh",), 0, '{"check_runs": []}', ""),
    cwd,
)
core_waited = time.monotonic() - t0
assert done.returncode == 0
assert github._active_cooldown_until(cwd, pool="graphql") is not None

# Legacy top-level cooldown format must block graphql only, never core.
path = github._cooldown_path(cwd)
path.write_text(json.dumps({"until": time.time() + 240, "attempts": 1, "updated_at": time.time()}), encoding="utf-8")
legacy_gql = github._active_cooldown_until(cwd, pool="graphql")
legacy_core = github._active_cooldown_until(cwd, pool="core")
assert legacy_gql is not None and legacy_core is None

# Record a core cooldown and verify graphql is not blocked by it.
path.unlink(missing_ok=True)
github._record_cooldown(time.time(), cwd=cwd, pool="core", retry_after=240.0)
assert github._active_cooldown_until(cwd, pool="core") is not None
assert github._active_cooldown_until(cwd, pool="graphql") is None

t1 = time.monotonic()
done_gql = github.run(
    ("gh", "api", "graphql", "-f", "query={ viewer { login } }"),
    lambda: subprocess.CompletedProcess(("gh",), 0, '{"data": {"viewer": {"login": "ok"}}}', ""),
    cwd,
)
gql_waited = time.monotonic() - t1
assert done_gql.returncode == 0
assert github._active_cooldown_until(cwd, pool="core") is not None

print(json.dumps({
    "core_waited": core_waited,
    "gql_waited": gql_waited,
    "due_gql_set": due_gql > time.time(),
}))
""",
    )
    assert data["core_waited"] < 5, data
    assert data["gql_waited"] < 5, data
    assert data["due_gql_set"] is True


def test_2_pr_view_and_pr_list_fall_back_to_rest_on_graphql_rate_limit_and_cooldown(env, fake_clock, monkeypatch):
    _advance_wall_clock(env)
    monkeypatch.setenv("GH_TOKEN", "tok-read-fallback")
    rest_pr_7 = {
        "number": 7,
        "state": "closed",
        "html_url": "https://github.com/acme/shop/pull/7",
        "url": "https://api.github.com/repos/acme/shop/pulls/7",
        "title": "Add checkout",
        "body": "Checkout body",
        "draft": False,
        "head": {"ref": "feat/checkout", "sha": "head7", "repo": {"full_name": "acme/shop"}},
        "base": {"ref": "main", "sha": "base7", "repo": {"full_name": "acme/shop"}},
        "merged_at": "2026-12-01T10:00:00Z",
        "closed_at": "2026-12-01T10:00:00Z",
        "created_at": "2026-12-01T09:00:00Z",
        "updated_at": "2026-12-01T10:00:00Z",
        "merge_commit_sha": "merge7",
        "merged_by": {"login": "alice"},
        "user": {"login": "bob"},
        "mergeable": True,
        "mergeable_state": "clean",
    }
    rest_pr_8_unmerged = {
        "number": 8,
        "state": "closed",
        "html_url": "https://github.com/acme/shop/pull/8",
        "title": "Abandoned attempt",
        "body": "",
        "draft": False,
        "head": {"ref": "feat/old", "sha": "head8", "repo": {"full_name": "fork/shop"}},
        "base": {"ref": "main", "sha": "base8", "repo": {"full_name": "acme/shop"}},
        "merged_at": None,
        "closed_at": "2026-12-02T10:00:00Z",
        "created_at": "2026-12-02T09:00:00Z",
        "updated_at": "2026-12-02T10:00:00Z",
        "merge_commit_sha": None,
        "user": {"login": "carol"},
    }
    rest_pr_7_summary = {
        k: v for k, v in rest_pr_7.items() if k not in ("mergeable", "mergeable_state", "merged_by")
    }
    _install_gh_stub(
        env,
        f"""import json, pathlib, sys
here = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
log = here / "events.jsonl"
def record(kind, **extra):
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"kind": kind, "args": args, **extra}}) + "\\n")
if args[:2] == ["api", "user"]:
    print(json.dumps({{"id": 5151, "login": "reader"}}))
    sys.exit(0)
if args[:2] == ["pr", "view"] or args[:2] == ["pr", "list"]:
    record("graphql", cmd=args[:2])
    print("HTTP 429: You have exceeded a secondary rate limit.", file=sys.stderr)
    sys.exit(1)
if args[:2] == ["api", "repos/{{owner}}/{{repo}}/pulls/7"]:
    record("rest-single-7")
    print(json.dumps({rest_pr_7!r}))
    sys.exit(0)
if args[0] == "api" and "repos/{{owner}}/{{repo}}/pulls" in args:
    record("rest-list")
    joined = " ".join(args)
    if "head={{owner}}:missing-branch" in joined:
        print("[]")
        sys.exit(0)
    if "state=open" in joined and "head={{owner}}:feat/checkout" in joined:
        print("[]")
        sys.exit(0)
    if "state=all" in joined and "head={{owner}}:feat/checkout" in joined:
        print(json.dumps([{rest_pr_7_summary!r}]))
        sys.exit(0)
    if "state=closed" in joined:
        print(json.dumps([{rest_pr_7_summary!r}, {rest_pr_8_unmerged!r}]))
        sys.exit(0)
    print(json.dumps([{rest_pr_7_summary!r}, {rest_pr_8_unmerged!r}]))
    sys.exit(0)
""",
    )
    data = _run_probe(
        env,
        """import json, subprocess, sys
from pathlib import Path
from forge.git import github
cwd = Path(sys.argv[1])
github.wait_for_reset = True

def exec_rate_limited(args):
    return lambda: subprocess.run(list(args), cwd=cwd, capture_output=True, text=True)

def call(args):
    return github.run(args, exec_rate_limited(args), cwd)

# 1. Numeric pr view hits GraphQL 429 -> falls back to REST and records graphql cooldown.
v_num = call(("gh", "pr", "view", "7", "--json",
              "number,state,url,headRefName,headRefOid,baseRefName,baseRefOid,mergeCommit,mergedBy,author,isCrossRepository,mergeable,mergeStateStatus"))
assert v_num.returncode == 0, v_num.stderr
assert github._active_cooldown_until(cwd, pool="graphql") is not None
assert github._active_cooldown_until(cwd, pool="core") is None

# 2. Subsequent --jq .state routes straight to REST (skipping GraphQL).
v_jq = call(("gh", "pr", "view", "7", "--json", "state", "--jq", ".state"))
assert v_jq.returncode == 0, v_jq.stderr

# 3. Branch selector finds merged PR via state=all fallback and hydrates single-PR detail fields.
v_branch = call(("gh", "pr", "view", "feat/checkout", "--json", "number,state,mergeable,mergeStateStatus,mergedBy"))
assert v_branch.returncode == 0, v_branch.stderr

# 4. Missing branch returns exit 1 with "no pull requests found for branch".
v_missing = call(("gh", "pr", "view", "missing-branch", "--json", "number,state"))
assert v_missing.returncode == 1
assert "no pull requests found for branch" in v_missing.stderr

# 5. pr list --head --state all hydrates detail fields cleanly.
l_head = call(("gh", "pr", "list", "--head", "feat/checkout", "--state", "all",
               "--json", "number,state,mergeable,mergeStateStatus,mergedBy"))
assert l_head.returncode == 0, l_head.stderr

# 6. pr list --state merged filters out unmerged closed PR #8.
l_merged = call(("gh", "pr", "list", "--state", "merged", "--json", "number,state,isCrossRepository"))
assert l_merged.returncode == 0, l_merged.stderr

print(json.dumps({
    "v_num": json.loads(v_num.stdout),
    "v_jq": v_jq.stdout,
    "v_branch": json.loads(v_branch.stdout),
    "l_head": json.loads(l_head.stdout),
    "l_merged": json.loads(l_merged.stdout),
}))
""",
    )
    assert data["v_num"]["number"] == 7
    assert data["v_num"]["state"] == "MERGED"
    assert data["v_num"]["mergeCommit"] == {"oid": "merge7"}
    assert data["v_num"]["mergedBy"] == {"login": "alice"}
    assert data["v_num"]["author"] == {"login": "bob"}
    assert data["v_num"]["isCrossRepository"] is False
    assert data["v_num"]["mergeable"] == "MERGEABLE"
    assert data["v_num"]["mergeStateStatus"] == "CLEAN"
    assert data["v_jq"] == "MERGED\n"
    assert data["v_branch"] == {
        "number": 7,
        "state": "MERGED",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "mergedBy": {"login": "alice"},
    }
    assert data["l_head"] == [data["v_branch"]]
    assert data["l_merged"] == [{"number": 7, "state": "MERGED", "isCrossRepository": False}]

    events = _read_events(env)
    graphql_calls = [e for e in events if e["kind"] == "graphql"]
    assert len(graphql_calls) == 1, f"expected only first call to hit GraphQL while cooling down: {events}"


def test_3_watched_request_and_pull_batch_fall_back_to_rest_on_graphql_rate_limit(env, fake_clock, monkeypatch):
    _advance_wall_clock(env)
    monkeypatch.setenv("GH_TOKEN", "tok-watch-fallback")
    pr10 = {
        "number": 10,
        "state": "open",
        "html_url": "https://github.com/acme/shop/pull/10",
        "title": "PR ten",
        "body": "Body ten",
        "draft": False,
        "head": {"ref": "fix/ten", "sha": "sha10", "repo": {"full_name": "acme/shop"}},
        "base": {"ref": "main", "sha": "base10", "repo": {"full_name": "acme/shop"}},
        "merged_at": None,
        "merge_commit_sha": None,
        "mergeable": True,
        "mergeable_state": "clean",
    }
    pr11 = {
        "number": 11,
        "state": "closed",
        "html_url": "https://github.com/acme/shop/pull/11",
        "title": "PR eleven",
        "body": "Body eleven",
        "draft": False,
        "head": {"ref": "fix/eleven", "sha": "sha11", "repo": {"full_name": "acme/shop"}},
        "base": {"ref": "main", "sha": "base11", "repo": {"full_name": "acme/shop"}},
        "merged_at": "2026-12-03T00:00:00Z",
        "merge_commit_sha": "merge11",
        "mergeable": False,
        "mergeable_state": "dirty",
    }
    _install_gh_stub(
        env,
        f"""import json, pathlib, sys
here = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
log = here / "watch-events.jsonl"
def record(kind, **extra):
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"kind": kind, "args": args, **extra}}) + "\\n")
if args[:2] == ["api", "user"]:
    print(json.dumps({{"id": 6161, "login": "watcher"}}))
    sys.exit(0)
if args[:2] == ["api", "rate_limit"]:
    print(json.dumps({{"resources": {{
        "core": {{"limit": 5000, "remaining": 4990, "reset": 9999999999}},
        "graphql": {{"limit": 5000, "remaining": 0, "reset": 9999999999}},
    }}}}))
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    record("graphql-pr-view")
    print("HTTP 429: You have exceeded a secondary rate limit.", file=sys.stderr)
    sys.exit(1)
if args[:2] == ["api", "graphql"]:
    record("graphql-batch")
    sys.stdout.write("HTTP/2 429\\nRetry-After: 120\\n\\n{{\\"message\\":\\"secondary rate limit\\"}}\\n")
    sys.exit(1)
if args[:2] == ["api", "repos/{{owner}}/{{repo}}/pulls/10"]:
    record("rest-10")
    print(json.dumps({pr10!r}))
    sys.exit(0)
if args[:2] == ["api", "repos/{{owner}}/{{repo}}/pulls/11"]:
    record("rest-11")
    print(json.dumps({pr11!r}))
    sys.exit(0)
""",
    )
    data = _run_probe(
        env,
        """import json, sys
from pathlib import Path
from forge.git import github, github_rest
cwd = Path(sys.argv[1])

# Unsupported fields must decline REST fallback.
assert github_rest.parse_read_command(("gh", "pr", "view", "10", "--json", "number,statusCheckRollup")) is None
assert github_rest.parse_read_command(("gh", "pr", "view", "10", "--json", "number,mergeQueueEntry")) is None
assert github_rest.parse_read_command(("gh", "pr", "list", "--state", "open", "--json", "number,mergeable")) is None
assert github_rest.parse_read_command(("gh", "pr", "list", "--search", "is:open", "--json", "number")) is None
assert github_rest.parse_read_command(("gh", "pr", "view", "10", "--json", "number", "--jq", ".number | tostring")) is None

# watched_request pr view falls back to REST with status=200, retry=None and sets graphql cooldown.
done_v, status_v, body_v, etag_v, retry_v, more_v = github.watched_request(
    cwd, "pr", "view", "10", "--json", "number,state,headRefName,headRefOid,mergeable"
)
assert done_v.returncode == 0
assert status_v == 200
assert retry_v is None
assert etag_v is None
assert more_v is False
assert github._active_cooldown_until(cwd, pool="graphql") is not None
assert github._active_cooldown_until(cwd, pool="core") is None

# pull_batch sees active graphql cooldown and routes straight to REST without calling GraphQL.
done_b, status_b, body_b, etag_b, retry_b, more_b = github.pull_batch(cwd, [10, 11])
assert done_b.returncode == 0
assert status_b == 200
assert retry_b is None
assert more_b is False

# Clear cooldown and verify pull_batch ALSO falls back when GraphQL hits 429 directly.
github._cooldown_path(cwd).unlink(missing_ok=True)
done_b2, status_b2, body_b2, _, retry_b2, _ = github.pull_batch(cwd, [10, 11])
assert done_b2.returncode == 0
assert status_b2 == 200
assert retry_b2 is None
assert github._active_cooldown_until(cwd, pool="graphql") is not None

print(json.dumps({
    "view": json.loads(body_v),
    "batch_cooldown": json.loads(body_b),
    "batch_rate_limit": json.loads(body_b2),
}))
""",
    )
    assert data["view"] == {
        "number": 10,
        "state": "OPEN",
        "headRefName": "fix/ten",
        "headRefOid": "sha10",
        "mergeable": "MERGEABLE",
    }
    expected_batch = {
        "data": {
            "repository": {
                "p10": {
                    "number": 10,
                    "headRefName": "fix/ten",
                    "headRefOid": "sha10",
                    "baseRefName": "main",
                    "mergeable": "MERGEABLE",
                    "state": "OPEN",
                    "mergeCommit": None,
                },
                "p11": {
                    "number": 11,
                    "headRefName": "fix/eleven",
                    "headRefOid": "sha11",
                    "baseRefName": "main",
                    "mergeable": "CONFLICTING",
                    "state": "MERGED",
                    "mergeCommit": {"oid": "merge11"},
                },
            }
        }
    }
    assert data["batch_cooldown"] == expected_batch
    assert data["batch_rate_limit"] == expected_batch

    events = _read_events(env, "watch-events.jsonl")
    assert len([e for e in events if e["kind"] == "graphql-pr-view"]) == 1
    assert len([e for e in events if e["kind"] == "graphql-batch"]) == 1
