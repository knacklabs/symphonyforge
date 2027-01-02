"""Pool-scoped GitHub cooldowns and REST fallbacks for pr view, pr list, watched_request and pull_batch."""
import json
import os
import subprocess
import sys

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
        """import json, pathlib, sys
here = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
if args[:2] == ["api", "user"]:
    print(json.dumps({"id": 4242, "login": "pool-tester"}))
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    with (here / "gql-calls.log").open("a", encoding="utf-8") as fh:
        fh.write("view\\n")
    print("HTTP 429: secondary rate limit", file=sys.stderr)
    sys.exit(1)
if args[:2] == ["api", "repos/{owner}/{repo}/pulls/7"]:
    with (here / "rest-calls.log").open("a", encoding="utf-8") as fh:
        fh.write("7\\n")
    print(json.dumps({"number": 7, "state": "open", "merged_at": None, "head": {"ref": "fix/x", "sha": "abc"}, "base": {"ref": "main", "sha": "def"}}))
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

# Record a graphql cooldown and verify core is unblocked.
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
assert github._active_cooldown_until(cwd, pool="graphql") is not None
assert github._active_cooldown_until(cwd, pool="core") is None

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

# When BOTH graphql and core are cooling down:
# - watched_request & pull_batch must NOT hammer REST (return retry delay immediately)
# - github.run() must wait for core cooldown before issuing REST fallback
github._record_cooldown(time.time(), cwd=cwd, pool="graphql", retry_after=300.0)
_, w_status, _, _, w_retry, _ = github.watched_request(cwd, "pr", "view", "7", "--json", "number,state")
assert w_status == 429 and w_retry is not None and w_retry > 100
_, b_status, _, _, b_retry, _ = github.pull_batch(cwd, [7])
assert b_status == 429 and b_retry is not None and b_retry > 100
rest_log = cwd.parent / "nonexistent"
t2 = time.monotonic()
done_fb = github.run(
    ("gh", "pr", "view", "7", "--json", "number,state"),
    lambda: subprocess.CompletedProcess(("gh",), 1, "", "HTTP 429: secondary rate limit"),
    cwd,
)
fb_waited = time.monotonic() - t2
assert done_fb.returncode == 0 and json.loads(done_fb.stdout)["number"] == 7

print(json.dumps({
    "core_waited": core_waited,
    "gql_waited": gql_waited,
    "fb_waited": fb_waited,
    "due_gql_set": due_gql > time.time(),
}))
""",
    )
    assert data["core_waited"] < 5, data
    assert data["gql_waited"] < 5, data
    assert data["fb_waited"] >= 235, data
    assert data["due_gql_set"] is True
    # Only the github.run() fallback (after waiting for core cooldown) hit REST; watched_request & pull_batch did not.
    assert len((env.repo.bin / "rest-calls.log").read_text("utf-8").splitlines()) == 1


def test_2_pr_view_and_pr_list_fall_back_to_rest_on_graphql_rate_limit_and_cooldown(env, fake_clock, monkeypatch):
    _advance_wall_clock(env)
    monkeypatch.setenv("GH_TOKEN", "tok-read-fallback")
    monkeypatch.setenv("GH_REPO", "acme/shop")
    env.repo.git("checkout", "-q", "-b", "feat/current")
    rest_pr_7_open = {
        "number": 7,
        "state": "open",
        "html_url": "https://github.com/acme/shop/pull/7",
        "url": "https://api.github.com/repos/acme/shop/pulls/7",
        "title": "Add checkout",
        "body": "Checkout body",
        "draft": False,
        "head": {"ref": "feat/current", "sha": "head7", "repo": {"full_name": "acme/shop"}},
        "base": {"ref": "main", "sha": "base7", "repo": {"full_name": "acme/shop"}},
        "merged_at": None,
        "closed_at": None,
        "created_at": "2026-12-01T09:00:00Z",
        "updated_at": "2026-12-01T10:00:00Z",
        "merge_commit_sha": "speculative-merge-sha",
        "merged_by": None,
        "user": {"node_id": "U_bob", "id": 12, "type": "User", "login": "bob", "name": "Bob Smith"},
        "mergeable": True,
        "mergeable_state": "clean",
    }
    rest_pr_9_older_merged = {
        "number": 9,
        "state": "closed",
        "html_url": "https://github.com/acme/shop/pull/9",
        "title": "First try",
        "body": "",
        "draft": False,
        "head": {"ref": "feat/reuse", "sha": "head9", "repo": {"full_name": "acme/shop"}},
        "base": {"ref": "main", "sha": "base9", "repo": {"full_name": "acme/shop"}},
        "merged_at": "2026-12-02T10:00:00Z",
        "closed_at": "2026-12-02T10:00:00Z",
        "created_at": "2026-12-02T09:00:00Z",
        "updated_at": "2026-12-02T10:00:00Z",
        "merge_commit_sha": "merge9",
        "merged_by": {"node_id": "BOT_dep", "id": 99, "type": "Bot", "login": "dependabot[bot]", "name": None},
        "user": {"node_id": "BOT_dep", "id": 99, "type": "Bot", "login": "dependabot[bot]", "name": None},
        "mergeable": False,
        "mergeable_state": "dirty",
    }
    rest_pr_10_newer_closed = {
        "number": 10,
        "state": "closed",
        "html_url": "https://github.com/acme/shop/pull/10",
        "title": "Second try",
        "body": "",
        "draft": False,
        "head": {"ref": "feat/reuse", "sha": "head10", "repo": {"full_name": "fork/shop"}},
        "base": {"ref": "main", "sha": "base10", "repo": {"full_name": "acme/shop"}},
        "merged_at": None,
        "closed_at": "2026-12-04T10:00:00Z",
        "created_at": "2026-12-04T09:00:00Z",
        "updated_at": "2026-12-04T10:00:00Z",
        "merge_commit_sha": None,
        "user": {"node_id": "U_carol", "id": 34, "type": "User", "login": "carol", "name": "Carol"},
    }
    page_1_closed = [rest_pr_10_newer_closed, rest_pr_9_older_merged, *([rest_pr_10_newer_closed] * 98)]
    _install_gh_stub(
        env,
        f"""import json, pathlib, sys
here = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
log = here / "events.jsonl"
def record(kind, **extra):
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"kind": kind, "args": args, **extra}}) + "\\n")
# Contract-faithful check: real gh api never expands {{owner}} inside --raw-field.
for i, a in enumerate(args):
    if a == "--raw-field" and i + 1 < len(args) and "{{owner}}" in args[i + 1]:
        print("literal {{owner}} passed in --raw-field: " + args[i + 1], file=sys.stderr)
        sys.exit(2)
if "--paginate" in args and "repos/{{owner}}/{{repo}}/pulls" in " ".join(args):
    print("unexpected --paginate on pulls list", file=sys.stderr)
    sys.exit(2)
if args[:2] == ["api", "user"]:
    print(json.dumps({{"id": 5151, "login": "reader"}}))
    sys.exit(0)
if args[:2] == ["pr", "view"] or args[:2] == ["pr", "list"]:
    record("graphql", cmd=args[:2])
    print("HTTP 429: You have exceeded a secondary rate limit.", file=sys.stderr)
    sys.exit(1)
if args[:2] == ["api", "repos/{{owner}}/{{repo}}/pulls/7"]:
    record("rest-single-7")
    print(json.dumps({rest_pr_7_open!r}))
    sys.exit(0)
if args[:2] == ["api", "repos/{{owner}}/{{repo}}/pulls/9"]:
    record("rest-single-9")
    print(json.dumps({rest_pr_9_older_merged!r}))
    sys.exit(0)
if args[0] == "api" and "repos/{{owner}}/{{repo}}/pulls" in args[1]:
    joined = " ".join(args)
    page = 2 if "page=2" in joined else 1
    record("rest-list", page=page)
    if "head=acme:missing-branch" in joined:
        print("[]")
        sys.exit(0)
    if "head=acme:main" in joined:
        if "state=open" in joined:
            print("[]")
            sys.exit(0)
        record("unexpected-default-branch-all")
        print(json.dumps([{rest_pr_9_older_merged!r}]))
        sys.exit(0)
    if "head=acme:feat/current" in joined:
        print(json.dumps([{rest_pr_7_open!r}]))
        sys.exit(0)
    if "state=open" in joined and "head=acme:feat/reuse" in joined:
        print("[]")
        sys.exit(0)
    if "state=all" in joined and "head=acme:feat/reuse" in joined:
        # Return older MERGED first so test proves ordering uses created_at, not state rank.
        print(json.dumps([{rest_pr_9_older_merged!r}, {rest_pr_10_newer_closed!r}]))
        sys.exit(0)
    if "state=closed" in joined:
        if page == 2:
            record("unexpected-page-2")
            print("[]")
            sys.exit(0)
        print(json.dumps({page_1_closed!r}))
        sys.exit(0)
    if "state=open" in joined:
        print(json.dumps([{rest_pr_7_open!r}]))
        sys.exit(0)
    print(json.dumps([{rest_pr_7_open!r}, {rest_pr_9_older_merged!r}]))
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

# 1. Numeric pr view on OPEN PR with speculative merge_commit_sha -> mergeCommit MUST be None; author has full shape.
v_num = call(("gh", "pr", "view", "7", "--json",
              "number,state,url,headRefName,headRefOid,baseRefName,baseRefOid,mergeCommit,author,isCrossRepository,mergeable,mergeStateStatus"))
assert v_num.returncode == 0, v_num.stderr
assert github._active_cooldown_until(cwd, pool="graphql") is not None
assert github._active_cooldown_until(cwd, pool="core") is None

# 2. No-selector pr view resolves current branch (feat/current).
v_self = call(("gh", "pr", "view", "--json", "number,state,headRefName"))
assert v_self.returncode == 0, v_self.stderr

# 3. URL selector pr view resolves PR #7 directly.
v_url = call(("gh", "pr", "view", "https://github.com/acme/shop/pull/7", "--json", "number,state", "--jq", ".state"))
assert v_url.returncode == 0, v_url.stderr

# 4. Branch selector chooses newer CLOSED PR #10 over older MERGED PR #9.
v_reuse = call(("gh", "pr", "view", "feat/reuse", "--json", "number,state,isCrossRepository,author"))
assert v_reuse.returncode == 0, v_reuse.stderr

# 5. Bot author/mergedBy strips [bot] and sets is_bot=True.
v_bot = call(("gh", "pr", "view", "9", "--json", "number,state,mergeCommit,author,mergedBy"))
assert v_bot.returncode == 0, v_bot.stderr

# 6. Missing branch returns exit 1 with "no pull requests found for branch".
v_missing = call(("gh", "pr", "view", "missing-branch", "--json", "number,state"))
assert v_missing.returncode == 1
assert "no pull requests found for branch" in v_missing.stderr

# 7. Default branch excludes closed/merged PRs when no open PR exists.
v_default = call(("gh", "pr", "view", "main", "--json", "number,state"))
assert v_default.returncode == 1
assert "no pull requests found for branch" in v_default.stderr

# 8. pr list --state open WITHOUT --head hydrates detail fields (default limit 30 <= 50).
l_open_detail = call(("gh", "pr", "list", "--state", "open", "--json", "number,mergeable,mergeStateStatus"))
assert l_open_detail.returncode == 0, l_open_detail.stderr

# 9. pr list --state merged --limit 1 stops after page 1 (never fetches page 2).
l_merged = call(("gh", "pr", "list", "--state", "merged", "--limit", "1", "--json", "number,state"))
assert l_merged.returncode == 0, l_merged.stderr

print(json.dumps({
    "v_num": json.loads(v_num.stdout),
    "v_self": json.loads(v_self.stdout),
    "v_url": v_url.stdout,
    "v_reuse": json.loads(v_reuse.stdout),
    "v_bot": json.loads(v_bot.stdout),
    "l_open_detail": json.loads(l_open_detail.stdout),
    "l_merged": json.loads(l_merged.stdout),
}))
""",
    )
    assert data["v_num"]["number"] == 7
    assert data["v_num"]["state"] == "OPEN"
    assert data["v_num"]["mergeCommit"] is None
    assert data["v_num"]["author"] == {"id": "U_bob", "is_bot": False, "login": "bob", "name": "Bob Smith"}
    assert data["v_num"]["isCrossRepository"] is False
    assert data["v_num"]["mergeable"] == "MERGEABLE"
    assert data["v_num"]["mergeStateStatus"] == "CLEAN"
    assert data["v_self"] == {"number": 7, "state": "OPEN", "headRefName": "feat/current"}
    assert data["v_url"] == "OPEN\n"
    assert data["v_reuse"] == {
        "number": 10,
        "state": "CLOSED",
        "isCrossRepository": True,
        "author": {"id": "U_carol", "is_bot": False, "login": "carol", "name": "Carol"},
    }
    assert data["v_bot"] == {
        "number": 9,
        "state": "MERGED",
        "mergeCommit": {"oid": "merge9"},
        "author": {"is_bot": True, "login": "app/dependabot"},
        "mergedBy": {"is_bot": True, "login": "app/dependabot"},
    }
    assert data["l_open_detail"] == [{"number": 7, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}]
    assert data["l_merged"] == [{"number": 9, "state": "MERGED"}]

    events = _read_events(env)
    assert len([e for e in events if e["kind"] == "graphql"]) == 1, events
    assert not [e for e in events if e["kind"] == "unexpected-page-2"], events
    assert not [e for e in events if e["kind"] == "unexpected-default-branch-all"], events


def test_3_watched_request_and_pull_batch_fall_back_to_rest_on_graphql_rate_limit(env, fake_clock, monkeypatch):
    _advance_wall_clock(env)
    monkeypatch.setenv("GH_TOKEN", "tok-watch-fallback")
    monkeypatch.setenv("GH_REPO", "acme/shop")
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
        "merge_commit_sha": "speculative-10",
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
if args[:2] in (["pr", "view"], ["pr", "list"]):
    record("graphql-" + args[1])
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
if args[:2] == ["api", "repos/{{owner}}/{{repo}}/pulls/404"]:
    record("rest-404")
    print("gh: Not Found (HTTP 404)", file=sys.stderr)
    sys.exit(1)
if args[:2] == ["api", "repos/{{owner}}/{{repo}}/pulls/403"]:
    record("rest-403")
    print("gh: Resource not accessible by integration (HTTP 403)", file=sys.stderr)
    sys.exit(1)
if args[:2] == ["api", "repos/{{owner}}/{{repo}}/pulls/502"]:
    record("rest-502")
    print("gh: Bad Gateway (HTTP 502)", file=sys.stderr)
    sys.exit(1)
if args[0] == "api" and "repos/{{owner}}/{{repo}}/pulls" in args[1]:
    for i, a in enumerate(args):
        if a == "--raw-field" and i + 1 < len(args) and "{{owner}}" in args[i + 1]:
            print("literal {{owner}} passed in --raw-field: " + args[i + 1], file=sys.stderr)
            sys.exit(2)
    record("rest-list")
    print(json.dumps([{pr10!r}]))
    sys.exit(0)
""",
    )
    data = _run_probe(
        env,
        """import json, sys
from pathlib import Path
from forge.git import github, github_rest
cwd = Path(sys.argv[1])

# Unsupported fields/flags/limits must decline REST fallback.
assert github_rest.parse_read_command(("gh", "pr", "view", "10", "--json", "number,statusCheckRollup")) is None
assert github_rest.parse_read_command(("gh", "pr", "view", "10", "--json", "number,mergeQueueEntry")) is None
assert github_rest.parse_read_command(("gh", "pr", "list", "--state", "open", "--limit", "100", "--json", "number,mergeable")) is None
assert github_rest.parse_read_command(("gh", "pr", "list", "--search", "is:open", "--json", "number")) is None
assert github_rest.parse_read_command(("gh", "pr", "view", "10", "--json", "number", "--jq", ".number | tostring")) is None

# watched_request pr view falls back to REST with status=200, retry=None and sets graphql cooldown.
done_v, status_v, body_v, etag_v, retry_v, more_v = github.watched_request(
    cwd, "pr", "view", "10", "--json", "number,state,headRefName,headRefOid,mergeable,mergeCommit"
)
assert done_v.returncode == 0 and status_v == 200 and retry_v is None and etag_v is None and more_v is False
assert github._active_cooldown_until(cwd, pool="graphql") is not None
assert github._active_cooldown_until(cwd, pool="core") is None

# watched_request pr list routes straight to REST while graphql cooldown is active.
done_l, status_l, body_l, _, retry_l, _ = github.watched_request(
    cwd, "pr", "list", "--head", "fix/ten", "--state", "all", "--json", "number,state,mergeable"
)
assert done_l.returncode == 0 and status_l == 200 and retry_l is None

# pull_batch maps 404 PR to None while keeping healthy PRs.
done_b, status_b, body_b, _, retry_b, _ = github.pull_batch(cwd, [10, 11, 404])
assert done_b.returncode == 0 and status_b == 200 and retry_b is None

# pull_batch preserves non-404 HTTP errors (e.g. 403, 502) instead of returning status=200 {}.
done_403, status_403, _, _, _, _ = github.pull_batch(cwd, [10, 403])
assert done_403.returncode != 0 and status_403 == 403
done_err, status_err, _, _, _, _ = github.pull_batch(cwd, [10, 502])
assert done_err.returncode != 0 and status_err == 502

# Clear cooldown and verify pull_batch ALSO falls back when GraphQL hits 429 directly.
github._cooldown_path(cwd).unlink(missing_ok=True)
done_b2, status_b2, body_b2, _, retry_b2, _ = github.pull_batch(cwd, [10, 11])
assert done_b2.returncode == 0 and status_b2 == 200 and retry_b2 is None
assert github._active_cooldown_until(cwd, pool="graphql") is not None

print(json.dumps({
    "view": json.loads(body_v),
    "list": json.loads(body_l),
    "batch_with_404": json.loads(body_b),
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
        "mergeCommit": None,
    }
    assert data["list"] == [{"number": 10, "state": "OPEN", "mergeable": "MERGEABLE"}]
    expected_p10 = {
        "number": 10,
        "headRefName": "fix/ten",
        "headRefOid": "sha10",
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "state": "OPEN",
        "mergeCommit": None,
    }
    expected_p11 = {
        "number": 11,
        "headRefName": "fix/eleven",
        "headRefOid": "sha11",
        "baseRefName": "main",
        "mergeable": "CONFLICTING",
        "state": "MERGED",
        "mergeCommit": {"oid": "merge11"},
    }
    assert data["batch_with_404"] == {"data": {"repository": {"p10": expected_p10, "p11": expected_p11, "p404": None}}}
    assert data["batch_rate_limit"] == {"data": {"repository": {"p10": expected_p10, "p11": expected_p11}}}

    events = _read_events(env, "watch-events.jsonl")
    assert len([e for e in events if e["kind"] == "graphql-view"]) == 1
    assert len([e for e in events if e["kind"] == "graphql-list"]) == 0
    assert len([e for e in events if e["kind"] == "graphql-batch"]) == 1
