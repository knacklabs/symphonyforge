"""GitHub REST API fallback for pr merge and pr edit on GraphQL rate limits."""
import json
import os
from pathlib import Path

import pytest

from test_close import env  # noqa: F401 -- pytest fixture
from test_github_rate_limit_backoff import _advance_wall_clock
from test_merge_command import _merge_at_github, _ready
from test_stack_close import _stacked_pair, github_merge

pytestmark = pytest.mark.platform
STORY = "fall-back-to-github-rest-api-for-pr-merg"


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


def _cooldown_file(env) -> Path:
    config_root = Path(os.environ["APPDATA" if os.name == "nt" else "XDG_CONFIG_HOME"])
    return config_root / "forge" / "github" / "id-1001" / "github-cooldown.json"


def _install_rest_fallback_gh(
    env,
    *,
    merge_rate_limited=False,
    edit_rate_limited=False,
    rest_put_error="",
    rest_put_exit=0,
    rest_patch_exit=0,
    cooldown_on_queue_check=False,
    cooldown_path="",
    merge_script="",
):
    stub = env.repo.bin / "gh"
    first, rest = stub.read_text("utf-8").split("\n", 1)
    code = f'''import json, pathlib, subprocess, sys, time
here = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
events = here / "rest-fallback-events.jsonl"
def record(kind, **extra):
    entry = {{"kind": kind, "args": args, "mono": time.monotonic(), "wall": time.time(), **extra}}
    with events.open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\\n")
if args[:2] == ["api", "user"]:
    print(json.dumps({{"id": 1001, "login": "alice"}}))
    sys.exit(0)
if args[:2] == ["api", "graphql"] and {cooldown_on_queue_check!r}:
    if any("mergeQueue(branch:" in a for a in args):
        (here / "seen-queue").write_text("1", encoding="utf-8")
    elif (here / "seen-queue").exists() and any("checkSuites(" in a for a in args):
        cd = pathlib.Path({cooldown_path!r})
        cd.parent.mkdir(parents=True, exist_ok=True)
        cd.write_text(json.dumps({{"until": time.time() + 180, "attempts": 1, "updated_at": time.time()}}), encoding="utf-8")
        record("cooldown-seeded")
if args[:2] == ["pr", "merge"]:
    record("pr-merge", stdin=sys.stdin.read())
    if {merge_rate_limited!r}:
        print("API rate limit already exceeded for user ID 1.", file=sys.stderr)
        sys.exit(1)
if args[:2] == ["pr", "edit"]:
    record("pr-edit")
    if {edit_rate_limited!r}:
        print("HTTP 429: You have exceeded a secondary rate limit.", file=sys.stderr)
        sys.exit(1)
if args[:2] == ["pr", "view"] and args[-2:] == ["--jq", ".state"] and {cooldown_on_queue_check!r}:
    cd = pathlib.Path({cooldown_path!r})
    record("pr-view-state-after-merge", cooldown_present=cd.exists())
if args[:3] == ["api", "-X", "PUT"] and len(args) > 3 and args[3].endswith("/merge"):
    raw = sys.stdin.read()
    payload = json.loads(raw)
    record("rest-put-merge", payload=payload)
    if {rest_put_exit!r}:
        print({rest_put_error!r}, file=sys.stderr)
        sys.exit({rest_put_exit!r})
    merge_script = {merge_script!r}
    if merge_script:
        subprocess.run([sys.executable, "-c", merge_script], check=True)
    (here / "github-merged").write_text(payload.get("sha", ""), encoding="utf-8")
    print(json.dumps({{"sha": payload.get("sha", ""), "merged": True, "message": "Pull Request successfully merged"}}))
    sys.exit(0)
if args[:3] == ["api", "-X", "PATCH"] and len(args) > 3 and "/pulls/" in args[3]:
    raw = sys.stdin.read()
    payload = json.loads(raw)
    record("rest-patch-pull", payload=payload)
    if {rest_patch_exit!r}:
        print("gh: Validation Failed (HTTP 422)", file=sys.stderr)
        sys.exit({rest_patch_exit!r})
    if "body" in payload:
        (here / "rest-patched-body.md").write_bytes(payload["body"].encode("utf-8"))
    print(json.dumps({{"number": int(args[3].rsplit("/", 1)[1])}}))
    sys.exit(0)
if args[0] == "api" and not {cooldown_on_queue_check!r} and len(args) > 1 and "-X" not in args and any(a.startswith("repos/{{owner}}/{{repo}}/pulls") and not a.endswith("/merge") for a in args):
    merged_file = here / "github-merged"
    body_file = here / "rest-patched-body.md"
    is_merged = merged_file.exists()
    pr_body = body_file.read_bytes().decode("utf-8") if body_file.exists() else ""
    pr_obj = {{
        "number": 7,
        "state": "closed" if is_merged else "open",
        "merged_at": "2026-12-01T00:00:00Z" if is_merged else None,
        "html_url": "https://github.com/acme/shop/pull/7",
        "body": pr_body,
        "draft": False,
        "head": {{"ref": "fix/tidy-readme", "sha": merged_file.read_text("utf-8").strip() if is_merged else ""}},
        "base": {{"ref": "main", "sha": ""}},
        "mergeable": True,
        "mergeable_state": "clean",
    }}
    if any(a.endswith("/pulls/7") for a in args):
        record("rest-get-pull-7")
        print(json.dumps(pr_obj))
        sys.exit(0)
    if any(a.startswith("repos/{{owner}}/{{repo}}/pulls") and not a.endswith("/pulls/7") for a in args):
        record("rest-list-pulls")
        print(json.dumps([pr_obj]))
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
    return item, head


def _git_merge_script(env, head: str) -> str:
    remote = env.repo.git("remote", "get-url", "origin")
    writer = env.repo.path.parent / "rest-github-merge"
    return (
        "import subprocess; "
        f"subprocess.run(['git', 'clone', '-q', {remote!r}, {str(writer)!r}], check=True); "
        f"subprocess.run(['git', 'fetch', '-q', 'origin', {head!r}], cwd={str(writer)!r}, check=True); "
        f"subprocess.run(['git', '-c', 'user.name=GitHub', '-c', 'user.email=gh@example.com', "
        f"'merge', '--squash', '-q', {head!r}], cwd={str(writer)!r}, check=True); "
        f"subprocess.run(['git', '-c', 'user.name=GitHub', '-c', 'user.email=gh@example.com', "
        f"'commit', '-q', '-m', 'Tidy readme'], cwd={str(writer)!r}, check=True); "
        f"subprocess.run(['git', 'push', '-q', 'origin', 'main'], cwd={str(writer)!r}, check=True)"
    )


def test_1_pr_merge_falls_back_to_rest_put_on_graphql_rate_limit(env, fake_clock):
    _advance_wall_clock(env)
    item, head = _ready_pr(env)
    _install_rest_fallback_gh(
        env,
        merge_rate_limited=True,
        merge_script=_git_merge_script(env, head),
    )
    done = env.repo.forge("merge", item, cwd=env.repo.path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "GitHub rate limit reached" not in done.stderr
    assert "cooldown active" not in done.stderr

    events = _read_jsonl(env.repo.bin / "rest-fallback-events.jsonl")
    merge_calls = [e for e in events if e["kind"] == "pr-merge"]
    put_calls = [e for e in events if e["kind"] == "rest-put-merge"]
    assert len(merge_calls) == 1
    assert len(put_calls) == 1
    assert put_calls[0]["mono"] - merge_calls[0]["mono"] < 5
    assert put_calls[0]["args"] == [
        "api", "-X", "PUT", "repos/{owner}/{repo}/pulls/7/merge", "--input", "-"
    ]
    payload = put_calls[0]["payload"]
    assert payload["merge_method"] == "squash"
    assert payload["sha"] == head
    assert payload["commit_title"] == "Tidy readme"
    expected_body = merge_calls[0]["stdin"]
    assert expected_body and f"Forge-merged: {item}" in expected_body
    assert payload["commit_message"] == expected_body
    assert env.repo.git("show", "origin/main:app.py") == "print('hello')"


def test_2_pr_edit_body_file_falls_back_to_rest_patch_preserving_lf(env, fake_clock):
    _advance_wall_clock(env)
    item, where = env.start_fix()
    _install_rest_fallback_gh(env, edit_rate_limited=True)
    closed = env.repo.forge("close", item, cwd=where)
    assert closed.returncode == 0, closed.stdout + closed.stderr
    assert "GitHub rate limit reached" not in closed.stderr
    # pr edit records the graphql cooldown on fallback; the follow-up gh pr ready (no REST fallback)
    # waits on that cooldown, while pr edit itself fell back to REST PATCH immediately below.

    events = _read_jsonl(env.repo.bin / "rest-fallback-events.jsonl")
    edit_calls = [e for e in events if e["kind"] == "pr-edit"]
    patch_calls = [e for e in events if e["kind"] == "rest-patch-pull"]
    assert edit_calls and len(patch_calls) >= len(edit_calls)
    assert patch_calls[0]["mono"] - edit_calls[0]["mono"] < 5
    for patch_call in patch_calls:
        assert patch_call["args"] == [
            "api", "-X", "PATCH", "repos/{owner}/{repo}/pulls/7", "--input", "-"
        ]
        body = patch_call["payload"]["body"]
        assert "\n" in body and "\r\n" not in body
    expected = (env.repo.path / ".git" / "forge" / f"pr-body-{item}.md").read_bytes().decode("utf-8")
    assert patch_calls[-1]["payload"]["body"] == expected


def test_3_pr_edit_base_falls_back_to_rest_patch(env, fake_clock):
    _advance_wall_clock(env)
    repo, _ = _stacked_pair(env, False)
    env.gh.respond("pr", "list", "--base", "task/STACK-A", stdout=json.dumps([
        {"number": 8, "headRefName": "task/STACK-B"},
    ]))
    github_merge(env, "task/STACK-A")
    _install_rest_fallback_gh(env, edit_rate_limited=True)

    merged = repo.forge("merge", "STACK/A")
    assert merged.returncode == 0, merged.stdout + merged.stderr
    assert "GitHub rate limit reached" not in merged.stderr
    assert "Next: forge close STACK/B" in merged.stdout

    events = _read_jsonl(env.repo.bin / "rest-fallback-events.jsonl")
    edit_calls = [e for e in events if e["kind"] == "pr-edit" and "--base" in e["args"]]
    patch_calls = [e for e in events if e["kind"] == "rest-patch-pull" and "base" in e["payload"]]
    assert len(edit_calls) == 1
    assert len(patch_calls) == 1
    assert patch_calls[0]["mono"] - edit_calls[0]["mono"] < 5
    assert patch_calls[0]["args"] == [
        "api", "-X", "PATCH", "repos/{owner}/{repo}/pulls/8", "--input", "-"
    ]
    assert patch_calls[0]["payload"] == {"base": "main"}


def test_4_active_graphql_cooldown_bypasses_directly_to_rest_without_sleep(env, fake_clock):
    _advance_wall_clock(env)
    item, head = _ready_pr(env)
    # Expire the failed identity lookup cached while _ready_pr's default stub ran without `gh api user`.
    (env.tmp / "clock" / "elapsed").write_text("61", encoding="utf-8")
    cooldown_path = _cooldown_file(env)
    _install_rest_fallback_gh(
        env,
        merge_rate_limited=True,
        cooldown_on_queue_check=True,
        cooldown_path=str(cooldown_path),
        merge_script=_git_merge_script(env, head),
    )

    done = env.repo.forge("merge", item, cwd=env.repo.path)
    assert done.returncode == 0, done.stdout + done.stderr

    events = _read_jsonl(env.repo.bin / "rest-fallback-events.jsonl")
    seeded = [e for e in events if e["kind"] == "cooldown-seeded"]
    merge_calls = [e for e in events if e["kind"] == "pr-merge"]
    put_calls = [e for e in events if e["kind"] == "rest-put-merge"]
    after_merge = [e for e in events if e["kind"] == "pr-view-state-after-merge"]
    assert len(seeded) == 1
    assert not merge_calls, f"GraphQL gh pr merge must be bypassed while cooldown is active: {events}"
    assert len(put_calls) == 1
    assert put_calls[0]["mono"] - seeded[0]["mono"] < 5
    assert put_calls[0]["payload"]["merge_method"] == "squash"
    assert put_calls[0]["payload"]["sha"] == head
    assert after_merge and after_merge[0]["cooldown_present"] is True
    assert env.repo.git("show", "origin/main:app.py") == "print('hello')"


def test_5_rest_merge_http_error_surfaces_cleanly_without_looping(env, fake_clock):
    _advance_wall_clock(env)
    item, _ = _ready_pr(env)
    _install_rest_fallback_gh(
        env,
        merge_rate_limited=True,
        rest_put_exit=1,
        rest_put_error="gh: Head branch was modified. Review and try the merge again. (HTTP 409)",
    )

    done = env.repo.forge("merge", item, cwd=env.repo.path)
    assert done.returncode == 1, done.stdout + done.stderr
    combined = done.stdout + done.stderr
    assert "HTTP 409" in combined
    assert "Head branch was modified" in combined
    assert "GitHub rate limit reached" not in done.stderr

    events = _read_jsonl(env.repo.bin / "rest-fallback-events.jsonl")
    merge_calls = [e for e in events if e["kind"] == "pr-merge"]
    put_calls = [e for e in events if e["kind"] == "rest-put-merge"]
    assert len(merge_calls) == 1
    assert len(put_calls) == 1
    assert put_calls[0]["mono"] - merge_calls[0]["mono"] < 5
