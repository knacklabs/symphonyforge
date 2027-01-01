"""Close publishes after review and requires both review and CI before Ready."""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from test_board_how_it_went import published as publish_to_board
from test_close import CLEAN, blocked, body, env, finding, run  # noqa: F401  # pytest discovers env here
from test_item_time_history import row

STORY = "FIX-FORGE-CLOSE-REVIEWS-FIRST-AND-ONLY-THEN"


def _history(published):
    return json.loads(published.partition("<!-- forge:time-record ")[2].partition(" -->")[0])


@pytest.mark.parametrize("review_clean", [True, False], ids=["clean", "blocked"])
def test_1_close_publishes_after_review_and_ready_needs_both(env, review_clean):
    if not review_clean:
        env.use_local_tests()
    item, where = env.start_task()
    env.reviews(CLEAN if review_clean else blocked(finding("P1", "Greeting is missing")))
    helper = Path(os.environ["AUTOREVIEW"])
    # Observe real Git and the GitHub edge at review launch; the observer does not decide
    # either outcome. The branch and pull request must wait until the review finishes.
    observer = '''
remote = subprocess.run(["git", "ls-remote", {origin!r}, "task/SHOP-T1"],
                        capture_output=True, text=True).stdout.strip()
gh_log = Path({gh_log!r})
Path({observed!r}).write_text(json.dumps({{"remote": remote,
    "github": gh_log.read_text() if gh_log.exists() else ""}}))
'''.format(origin=env.repo.git("remote", "get-url", "origin"),
           gh_log=str(env.repo.bin / "gh-calls.jsonl"), observed=str(env.tmp / "observed.json"))
    helper.write_text(helper.read_text().replace('args = sys.argv[1:]', observer + '\nargs = sys.argv[1:]'))

    # Review once, then let the same head's CI progress from pending through red to green.
    # Every close still uses the real command; no repeated repo/review setup is needed to
    # prove the check gate. The fixture sets FORGE_CHECKS_WAIT=0, so pending looks once.
    for tests in ([None, "failure", "success"] if review_clean else ["success"]):
        env.checks([run("tests", tests, "in_progress" if tests is None else "completed"),
                    run("forge-pr-check")])
        before_commit_reads = env.gh_calls("api", path="/commits/")
        closed = env.close(item)
        assert (closed.returncode == 0) == (review_clean and tests == "success"), closed.stderr
        assert ("Ready:" in closed.stdout) == (review_clean and tests == "success")
        edits = env.gh_calls("pr", "edit")
        assert edits
        published = body(edits[-1])
        assert ("Review: clean" in published) == review_clean
        assert ("The review found serious problems." in published) == (not review_clean)
        if not review_clean or tests != "success":
            events = _history(published)["events"]
            starts = {e["id"] for e in events if e["event"] == "run start" and e.get("phase") == "close"}
            assert starts and starts <= {e["run_id"] for e in events
                                         if e["event"] == "run end" and e["outcome"] == "failed"}
        pushed = env.repo.git("ls-remote", "origin", "task/SHOP-T1").split()[0]
        assert pushed == env.repo.git("rev-parse", "HEAD", cwd=where)
        if review_clean:
            for endpoint in ("check-runs", "status"):
                path = f"/commits/{pushed}/{endpoint}"
                reads_before = sum(call[-1].split("?")[0].endswith(path)
                                   for call in before_commit_reads)
                assert len(env.gh_calls("api", path=path)) > reads_before
        # GitHub remembers the draft created by the first round; later rounds edit it.
        env.open_pr(published, draft=closed.returncode != 0)

    seen = json.loads((env.tmp / "observed.json").read_text())
    assert not seen["remote"], "Close published the branch before saving its review"
    calls = [json.loads(line) for line in seen["github"].splitlines()]
    assert not any(call[:2] == ["pr", "create"] for call in calls)
    assert len(env.review_calls()) == 1


def _clock(env):
    # Let the external tools advance Forge's clock at known boundaries.
    began = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def at(seconds):
        return (began + timedelta(seconds=seconds)).isoformat()

    clock = env.repo.bin / "forge-time.txt"
    clock.write_text(at(0), encoding="utf-8")
    startup = env.repo.bin / "sitecustomize.py"
    original = startup.read_text("utf-8") if startup.exists() else ""
    startup.write_text(original + f'''\nimport os
from pathlib import Path
_original_env_get = os.environ.get
_forge_clock = Path({clock.as_posix()!r})
def _forge_env_get(key, default=None):
    if key == "FORGE_NOW":
        return _forge_clock.read_text("utf-8").strip()
    return _original_env_get(key, default)
os.environ.get = _forge_env_get
''', encoding="utf-8")
    return clock, at


def test_3_close_counts_overlapping_review_and_ci_once_through_ready(env):
    clock, at = _clock(env)
    item, _ = env.start_fix(accounting_since=at(0))
    current = [
        {**run("docs-check"), "id": 60_000_000_100, "started_at": at(11), "completed_at": at(12)},
        {**run("test group 1 of 2"), "id": 101, "started_at": at(12), "completed_at": at(13)},
        {**run("tests"), "id": 102, "run_attempt": 2,
         "started_at": at(13), "completed_at": at(14)},
        {**run("lint"), "id": 104, "started_at": at(15), "completed_at": at(19)},
        {**run("tests"), "id": 105, "head_sha": "a" * 40,
         "started_at": at(0), "completed_at": at(19)},
    ]
    # The generated review workflow reports a commit status after the tests finish.
    env.checks(current, statuses=[{"context": "forge-pr-check", "state": "success",
                                   "id": 70_000_000_103, "created_at": at(15)}])
    # The first attempt disappears after the observation at 10. Its nonterminal
    # completion field cannot extend it into the next attempt.
    prior_attempt = {**run("tests", None, "in_progress"), "id": 102, "run_attempt": 1,
                     "started_at": at(4), "completed_at": at(18)}
    env.gh.respond("api", "--paginate", "--method", "GET", "--raw-field", "filter=all",
                   stdout=json.dumps(prior_attempt) + "\n")

    # Review runs from 0 to 10. The live poll observes the terminal results at 20.
    helper = Path(os.environ["AUTOREVIEW"])
    observer = f'Path({clock.as_posix()!r}).write_text({at(10)!r}, encoding="utf-8")\n'
    helper.write_text(helper.read_text("utf-8").replace(
        'args = sys.argv[1:]', observer + '\nargs = sys.argv[1:]'), encoding="utf-8")
    gh = env.repo.bin / "gh"
    gh.write_text(gh.read_text("utf-8").replace(
        '        sys.stdout.write(rule["stdout"])',
        f'''        if args[:4] == ["api", "--paginate", "--jq", ".check_runs[]"]:
            pathlib.Path({clock.as_posix()!r}).write_text({at(20)!r}, encoding="utf-8")
        sys.stdout.write(rule["stdout"])'''), encoding="utf-8")

    closed = env.close(item)
    assert closed.returncode == 0, closed.stdout + closed.stderr
    assert "Ready:" in closed.stdout
    item_time = row(env.repo, item)["item_time"]
    assert item_time["total_seconds"] == 20
    assert item_time["seconds"]["waiting_for_ci"] == 10  # 4–10 and 11–15
    assert item_time["seconds"]["reviewing"] == 4
    assert item_time["seconds"]["building"] == 6  # 10–11 and 15–20

    # A fresh clone must read the same times from the PR even with 64-bit GitHub IDs.
    publish_to_board(env, item)
    peer = env.tmp / "peer"
    env.repo.git("clone", "-q", env.repo.git("remote", "get-url", "origin"), str(peer))
    env.repo.path = peer
    assert row(env.repo, item)["item_time"] == item_time


@pytest.mark.parametrize("case", [
    "own-record-close", "code-commit-close", "external-record-close", "own-record-merge",
])
def test_4_checks_wait_allows_own_review_record_commit_above_code_head(env, case):
    # Closest: test_github_watch.py::test_5 proves external pushes refuse head_changed;
    # this proves close tolerates Forge's own bookkeeping commit on HEAD while still
    # refusing code commits, external bookkeeping commits, and merge head changes.
    import subprocess
    import sys

    item, where = env.start_fix()
    code_sha = env.repo.git("rev-parse", "HEAD", cwd=where)
    record_rel = f".factory/fixes/{item}.json"
    record_text = (where / record_rel).read_text("utf-8")
    if case == "external-record-close":
        env.repo.git("commit", "-q", "--allow-empty", "-m", "Other local tip", cwd=where)
        # Build an external bookkeeping commit not contained in HEAD.
        parent = env.repo.git("rev-parse", code_sha, cwd=where)
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=where,
                              input=json.dumps({**json.loads(record_text), "external": True}),
                              capture_output=True, text=True, check=True).stdout.strip()
        env_idx = {**os.environ, "GIT_INDEX_FILE": str(env.tmp / "ext.idx")}
        subprocess.run(["git", "read-tree", code_sha], cwd=where, env=env_idx, check=True)
        subprocess.run(["git", "update-index", "--cacheinfo", "100644", blob, record_rel],
                       cwd=where, env=env_idx, check=True)
        ext_tree = subprocess.run(["git", "write-tree"], cwd=where, env=env_idx,
                                  capture_output=True, text=True, check=True).stdout.strip()
        new_head = subprocess.run(["git", "commit-tree", ext_tree, "-p", parent, "-m",
                                   f"Review of {item}: clean"], cwd=where, env=env_idx,
                                  capture_output=True, text=True, check=True).stdout.strip()
    elif case == "code-commit-close":
        new_head = env.commit(where, "app.py", "print('changed again')\n", "Extra code edit")
    else:
        data = json.loads(record_text)
        data["status"] = "waiting for checks"
        new_head = env.commit(where, record_rel, json.dumps(data, indent=2) + "\n",
                              f"Review of {item}: clean")

    polls = env.tmp / "polls.txt"
    polls.write_text("0", "utf-8")
    pending = [run("tests", None, "in_progress"), run("forge-pr-check")]
    green = [run("tests", "success"), run("forge-pr-check")]
    env.checks(green)
    # Replace the gh stub with a minimal script returning pending+code_sha on poll 1,
    # then green+new_head on poll 2.
    gh_script = f"""#!{sys.executable}
import json, pathlib, sys
args = sys.argv[1:]
poll_file = pathlib.Path({polls.as_posix()!r})
if args[:2] == ["pr", "view"]:
    count = int(poll_file.read_text("utf-8")) + 1
    poll_file.write_text(str(count), "utf-8")
    head_oid = {code_sha!r} if count == 1 else {new_head!r}
    sys.stdout.write(json.dumps({{"number": 7, "headRefName": "fix/{item}", "headRefOid": head_oid, "mergeable": "MERGEABLE"}}))
    sys.exit(0)
if args[:1] == ["api"] and "/check-runs?" in args[-1]:
    count = int(poll_file.read_text("utf-8"))
    rows = {pending!r} if count == 0 else {green!r}
    sys.stdout.write("HTTP/2 200\\n\\n" + "".join(json.dumps(r) + "\\n" for r in rows))
    sys.exit(0)
if args[:1] == ["api"] and "/status?" in args[-1]:
    sys.stdout.write("HTTP/2 200\\n\\n")
    sys.exit(0)
if args[:1] == ["api"] and "actions/runs" in args[-1]:
    sys.stdout.write("HTTP/2 200\\n\\n{{\\"workflow_runs\\": []}}")
    sys.exit(0)
sys.stdout.write("")
"""
    gh = env.repo.bin / "gh"
    gh.write_text(gh_script, "utf-8")
    gh.chmod(0o755)

    command = "merge" if case == "own-record-merge" else "close"
    # Catch Refused and print it so the subprocess check sees the refusal message.
    runner = (
        "import sys\n"
        "from pathlib import Path\n"
        "from forge.workflows import checks, repo_runtime as repo\n"
        "try:\n"
        f"    checks.wait(Path({where.as_posix()!r}), {item!r}, {code_sha!r}, "
        f"['tests', 'forge-pr-check'], branch='fix/{item}', command={command!r})\n"
        "except repo.Refused as error:\n"
        "    print(error, file=sys.stderr)\n"
        "    sys.exit(1)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", runner],
        cwd=where,
        env={**os.environ, "PATH": str(env.repo.bin) + os.pathsep + os.environ["PATH"],
             "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
             "FORGE_CHECKS_WAIT": "10", "FORGE_CHECKS_POLL": "0.05"},
        capture_output=True, text=True, timeout=30,
    )
    if case == "own-record-close":
        assert proc.returncode == 0, proc.stdout + proc.stderr
    else:
        assert proc.returncode != 0, proc.stdout + proc.stderr
        assert "The pull request has a new commit." in proc.stdout + proc.stderr
