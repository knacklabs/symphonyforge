"""`forge next --wait` scopes wake triggers and stops to the viewer's own work.

Test-audit:
1. Protects the wait-mode scoping contract: `forge next --wait` ignores teammates' remote-only
   branches and remote PR stops (including REST-normalized open PRs carrying `user.login`) and
   does not wake on a teammate's stop on a prerequisite blocking the viewer's part, while keeping
   prerequisites alive so their merge wakes the viewer. It still wakes for the viewer's own local
   checkouts, items assigned to the viewer's cached GitHub login, items matching any viewer login
   field (such as `started_by` even when PR author or recipient differs), and items falling back to
   Git author email when `viewer-login.json` is absent. Plain `forge next` still shows teammates'
   remote work on demand.
2. Any regression in `work_queue._wait_viewer_scope`, `work_queue._wait_item_ownership`,
   `work_queue.wait_state`, `stops._watched_remote_stops`, `plan_records.github_login` caching
   `viewer-login.json`, or `github_watch_poll._normalize_rest_pr` preserving `author` fails this.
3. Closest existing tests: `tests/test_wait_for_teammate_stop.py` (same Git author on both clones
   and no GitHub login) and `tests/test_runner_skips_other_peoples_work.py` (tests background
   runner pickup, not `forge next --wait`). New file because neither verifies wait-mode filtering
   against a distinct teammate author/login, prerequisite merge-only wakes, or login fallback rules.
4. No production seam needed; uses real bare remote, teammate clone with a distinct Git author,
   `forge next`, and `forge next --wait` with third-party `gh` stubs only.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from conftest import _install
from test_runner_moves_approved_work_to_merge import TWO_PART_PLAN
from test_runner_wait_for_stop import _start_fix, _waiting
from test_story import approved_constitution

STORY = "next-wait-scope-to-viewer"


def _git_as(cwd: Path, email: str, name: str, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _offline_gh(tmp_path: Path) -> tuple[dict[str, str], Path]:
    offline = tmp_path / "offline-bin"
    offline.mkdir(exist_ok=True)
    called = offline / "gh-called"
    _install(
        offline, "gh",
        f"#!{sys.executable}\nfrom pathlib import Path\n"
        f"Path({called.as_posix()!r}).touch()\nraise SystemExit(1)\n",
    )
    return {**os.environ, "PATH": f"{offline}{os.pathsep}{os.environ['PATH']}"}, called


def _run_wait(repo, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(repo.bin / "forge"), "next", "--wait"],
        cwd=repo.path, env=env, capture_output=True, text=True,
        stdin=subprocess.DEVNULL, timeout=20,
    )


def _install_login_gh(repo, login: str) -> None:
    _install(
        repo.bin, "gh",
        f"""#!{sys.executable}
import sys
args = sys.argv[1:]
if args[:2] == ["api", "user"]:
    sys.stdout.write({login!r} + "\\n")
    sys.exit(0)
if args[:2] == ["pr", "list"]:
    sys.stdout.write("[]\\n")
    sys.exit(0)
sys.exit(1)
""",
    )


def _push_remote_fix(remote: Path, tmp_path: Path, slug: str, *, email: str, name: str,
                     state_extra: dict | None = None) -> str:
    clone = tmp_path / f"clone-{slug}"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    _git_as(clone, email, name, "switch", "-qc", f"fix/{slug}")
    state_rel = Path(f".factory/fixes/{slug}.json")
    state_file = clone / state_rel
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "branch": f"fix/{slug}", "status": "started", "why": f"Work on {slug}",
        "done_when": f"{slug} is done", "kind": "mechanical",
        "steps": [{"step": "start", "at": "2026-12-10T12:00:00Z"}],
        **(state_extra or {}),
    }
    state_file.write_text(json.dumps(state), encoding="utf-8")
    _git_as(clone, email, name, "add", str(state_rel))
    _git_as(clone, email, name, "commit", "-qm", f"Start {slug}")
    _git_as(clone, email, name, "push", "-q", "origin", f"fix/{slug}")
    return _git_as(clone, email, name, "rev-parse", "HEAD")


def test_1_next_wait_ignores_teammates_remote_branches_and_stops(repo, tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    repo.git("init", "-q", "--bare", "-b", "main", str(remote))
    repo.git("remote", "set-url", "origin", str(remote))
    approved_constitution(repo)
    repo.git("push", "-q", "-u", "origin", "main")
    monkeypatch.setenv("FORGE_NOW", "2026-12-10T12:00:00Z")

    # Configure a login stub so the normal `forge next` command caches viewer-login.json = "kirti".
    _install_login_gh(repo, "kirti")

    # Approved story SHOP-1: ONE is assigned to sakshi (unblocks TWO), TWO is assigned to kirti,
    # THREE is assigned to sakshi (unrelated to kirti).
    plan = (
        TWO_PART_PLAN
        .replace(
            "| ONE | First part | First change | 1 | `one.txt` | none | | no | |",
            "| ONE | First part | First change | 1 | `one.txt` | none | | no | sakshi |",
        )
        .replace(
            "| TWO | Second part | Second change | 2 | `two.txt` | none | ONE | no | |",
            "| TWO | Second part | Second change | 2 | `two.txt` | none | ONE | no | kirti |",
        )
        + "| THREE | Third part | Third change | 2 | `three.txt` | none | | no | sakshi |\n"
    )
    repo.write("plans/SHOP-1.md", plan)
    repo.write(".factory/stories/SHOP-1/story.json", json.dumps({
        "status": "approved",
        "approval": {"hash": "ok", "at": "2026-12-10T12:00:00Z"},
    }))
    repo.git("add", "plans/SHOP-1.md", ".factory/stories/SHOP-1/story.json")
    repo.git("commit", "-qm", "Add approved SHOP-1")
    repo.git("push", "-q", "origin", "main")

    # Running `forge next` caches viewer-login.json = "kirti" via `gh api user`.
    initial_next = repo.forge("next")
    assert initial_next.returncode == 0, initial_next.stdout + initial_next.stderr
    assert json.loads((repo.path / ".git/forge/viewer-login.json").read_text("utf-8"))["data"] == "kirti"

    # 1. Teammate (sakshi) pushes a brand-new remote fix (no PR, no local checkout, different author).
    _push_remote_fix(remote, tmp_path, "sakshi-new-fix", email="sakshi@example.com", name="Sakshi")

    # 2. Teammate (sakshi) pushes a remote fix with a published PR stop authored by sakshi.
    sakshi_pr_head = _push_remote_fix(
        remote, tmp_path, "sakshi-stopped-pr", email="sakshi@example.com", name="Sakshi",
    )
    sakshi_stop = json.dumps({
        "head": sakshi_pr_head, "kind": "owner", "reason": "Sakshi needs to pick a label.",
        "next_step": "forge work sakshi-stopped-pr", "recipient_login": "sakshi",
    })
    # 3. Teammate (sakshi) starts unrelated task SHOP-1/THREE on a remote branch.
    t_clone = tmp_path / "clone-tasks"
    subprocess.run(["git", "clone", "-q", str(remote), str(t_clone)], check=True)
    for tid, extra_branch in (("THREE", "task/SHOP-1-THREE"),):
        _git_as(t_clone, "sakshi@example.com", "Sakshi", "switch", "-qc", extra_branch, "origin/main")
        rel = Path(f".factory/stories/SHOP-1/tasks/{tid}.json")
        (t_clone / rel).parent.mkdir(parents=True, exist_ok=True)
        (t_clone / rel).write_text(json.dumps({
            "branch": extra_branch, "status": "started",
            "steps": [{"step": "start", "at": "2026-12-10T12:00:00Z"}],
        }), encoding="utf-8")
        _git_as(t_clone, "sakshi@example.com", "Sakshi", "add", str(rel))
        _git_as(t_clone, "sakshi@example.com", "Sakshi", "commit", "-qm", f"Start SHOP-1/{tid}")
        _git_as(t_clone, "sakshi@example.com", "Sakshi", "push", "-q", "origin", extra_branch)

    # First check with ONLY teammate's remote fixes/task and NO viewer-owned active work:
    # temporarily drop SHOP-1/TWO assignment by using a clean clone without SHOP-1 first?
    # Better: check SHOP-1/TWO IS assigned to kirti, so remove SHOP-1/ONE first to test pure ignore,
    # then add SHOP-1/ONE to verify dependency promotion!
    repo.write(".git/forge/prs-cache.json", json.dumps({
        "open_snapshot": [{
            "number": 41, "headRefName": "fix/sakshi-stopped-pr", "headRefOid": sakshi_pr_head,
            "state": "OPEN", "isCrossRepository": False, "author": {"login": "sakshi"},
            "url": "https://github.com/acme/client/pull/41",
            "body": f"<!-- forge:begin -->\n<!-- forge:runner-stop {sakshi_stop} -->\n<!-- forge:end -->",
        }],
    }))
    repo.git("fetch", "-q", "origin")

    # Wait stays silent while only teammate's remote branches/stops exist — including a stop on
    # sakshi's prerequisite SHOP-1/ONE that blocks kirti's assigned part SHOP-1/TWO.
    _git_as(t_clone, "sakshi@example.com", "Sakshi", "switch", "-qc", "task/SHOP-1-ONE", "origin/main")
    one_rel = Path(".factory/stories/SHOP-1/tasks/ONE.json")
    (t_clone / one_rel).parent.mkdir(parents=True, exist_ok=True)
    (t_clone / one_rel).write_text(json.dumps({
        "branch": "task/SHOP-1-ONE", "status": "working",
        "stop": {"question": "Which schema should ONE use?", "at": "2026-12-10T12:05:00Z"},
        "steps": [{"step": "start", "at": "2026-12-10T12:00:00Z"}],
    }), encoding="utf-8")
    _git_as(t_clone, "sakshi@example.com", "Sakshi", "add", str(one_rel))
    _git_as(t_clone, "sakshi@example.com", "Sakshi", "commit", "-qm", "Stop SHOP-1/ONE")
    _git_as(t_clone, "sakshi@example.com", "Sakshi", "push", "-q", "origin", "task/SHOP-1-ONE")
    repo.git("fetch", "-q", "origin")

    with _waiting(repo, tmp_path) as (wait, output):
        # Merging SHOP-1/ONE onto origin/main DOES wake kirti's wait for SHOP-1/TWO.
        _git_as(t_clone, "sakshi@example.com", "Sakshi", "switch", "-q", "main")
        _git_as(t_clone, "sakshi@example.com", "Sakshi", "merge", "-q", "--no-ff", "task/SHOP-1-ONE", "-m", "Merge SHOP-1/ONE")
        _git_as(t_clone, "sakshi@example.com", "Sakshi", "push", "-q", "origin", "main")
        repo.git("fetch", "-q", "origin", "main")
        assert wait.wait(timeout=20) == 0, output.read_text(encoding="utf-8")
        merged_out = output.read_text(encoding="utf-8")
    assert "Merged SHOP-1/ONE." in merged_out, merged_out
    assert "Which schema should ONE use?" not in merged_out, merged_out
    assert "sakshi-new-fix" not in merged_out, merged_out
    assert "sakshi-stopped-pr" not in merged_out, merged_out
    assert "SHOP-1/THREE" not in merged_out, merged_out

    offline_env, gh_called = _offline_gh(tmp_path)

    # A stop directly on kirti's assigned part SHOP-1/TWO (even pushed by a different Git email) wakes kirti.
    _git_as(t_clone, "sakshi@example.com", "Sakshi", "switch", "-qc", "task/SHOP-1-TWO", "origin/main")
    two_rel = Path(".factory/stories/SHOP-1/tasks/TWO.json")
    (t_clone / two_rel).parent.mkdir(parents=True, exist_ok=True)
    (t_clone / two_rel).write_text(json.dumps({
        "branch": "task/SHOP-1-TWO", "status": "working",
        "stop": {"question": "Which color should TWO use?", "at": "2026-12-10T12:10:00Z"},
        "steps": [{"step": "start", "at": "2026-12-10T12:00:00Z"}],
    }), encoding="utf-8")
    _git_as(t_clone, "sakshi@example.com", "Sakshi", "add", str(two_rel))
    _git_as(t_clone, "sakshi@example.com", "Sakshi", "commit", "-qm", "Stop SHOP-1/TWO")
    _git_as(t_clone, "sakshi@example.com", "Sakshi", "push", "-q", "origin", "task/SHOP-1-TWO")
    repo.git("fetch", "-q", "origin")
    assigned_wait = _run_wait(repo, offline_env)
    assert assigned_wait.returncode == 0, assigned_wait.stdout + assigned_wait.stderr
    assert not gh_called.exists()
    assert "SHOP-1/TWO needs you:" in assigned_wait.stdout, assigned_wait.stdout
    assert "Which color should TWO use?" in assigned_wait.stdout, assigned_wait.stdout
    assert "sakshi-new-fix" not in assigned_wait.stdout, assigned_wait.stdout
    assert "sakshi-stopped-pr" not in assigned_wait.stdout, assigned_wait.stdout
    assert "SHOP-1/THREE" not in assigned_wait.stdout, assigned_wait.stdout

    # A remote branch with started_by="kirti" wakes kirti even when committed with another Git email
    # and opened by a different PR author (no short-circuit to "other" on PR author mismatch).
    kirti_started_head = _push_remote_fix(
        remote, tmp_path, "kirti-started-remote", email="other-box@example.com", name="Other Box",
        state_extra={"started_by": "kirti"},
    )
    repo.write(".git/forge/prs-cache.json", json.dumps({
        "open_snapshot": [
            {
                "number": 41, "headRefName": "fix/sakshi-stopped-pr", "headRefOid": sakshi_pr_head,
                "state": "OPEN", "isCrossRepository": False, "author": {"login": "sakshi"},
                "url": "https://github.com/acme/client/pull/41",
                "body": f"<!-- forge:begin -->\n<!-- forge:runner-stop {sakshi_stop} -->\n<!-- forge:end -->",
            },
            {
                "number": 42, "headRefName": "fix/kirti-started-remote", "headRefOid": kirti_started_head,
                "state": "OPEN", "isCrossRepository": False, "author": {"login": "sakshi"},
                "url": "https://github.com/acme/client/pull/42",
                "body": "<!-- forge:begin -->\n<!-- forge:runner-stop "
                + json.dumps({
                    "head": kirti_started_head, "kind": "owner", "reason": "Pick timeout for started_by fix.",
                    "next_step": "forge work kirti-started-remote", "recipient_login": "sakshi",
                })
                + " -->\n<!-- forge:end -->",
            },
        ],
    }))
    repo.git("fetch", "-q", "origin")
    started_wait = _run_wait(repo, offline_env)
    assert started_wait.returncode == 0, started_wait.stdout + started_wait.stderr
    assert "kirti-started-remote needs you:" in started_wait.stdout, started_wait.stdout
    assert "Pick timeout for started_by fix." in started_wait.stdout, started_wait.stdout
    assert "sakshi-stopped-pr" not in started_wait.stdout, started_wait.stdout

    # Viewer's own local fix stop still wakes immediately.
    _start_fix(repo, "kirti-local-fix")
    repo.write(".git/forge/runner.json", json.dumps({
        **json.loads((repo.path / ".git/forge/runner.json").read_text("utf-8")),
        "stopped": ["kirti-local-fix"],
    }))
    own_wait = _run_wait(repo, offline_env)
    assert own_wait.returncode == 0, own_wait.stdout + own_wait.stderr
    assert "kirti-local-fix needs you:" in own_wait.stdout, own_wait.stdout

    # Plain `forge next` still shows teammates' remote-only work on demand.
    full = repo.forge("next")
    assert full.returncode == 0, full.stdout + full.stderr
    assert "sakshi-new-fix" in full.stdout, full.stdout


def test_2_next_wait_exits_no_work_when_only_teammate_remote_branch_exists(repo, tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    repo.git("init", "-q", "--bare", "-b", "main", str(remote))
    repo.git("remote", "set-url", "origin", str(remote))
    approved_constitution(repo)
    repo.git("push", "-q", "-u", "origin", "main")
    monkeypatch.setenv("FORGE_NOW", "2026-12-10T12:00:00Z")

    # Teammate pushes a brand-new remote branch with a different Git author email (no viewer-login.json needed).
    _push_remote_fix(remote, tmp_path, "peer-only-fix", email="peer@example.com", name="Peer")
    repo.git("fetch", "-q", "origin")

    offline_env, gh_called = _offline_gh(tmp_path)
    waited = _run_wait(repo, offline_env)
    assert waited.returncode == 0, waited.stdout + waited.stderr
    assert not gh_called.exists()
    assert waited.stdout == "No work is left.\n", waited.stdout

    # With no viewer-login.json cached, a nonempty login like started_by="other-login" must not
    # discard an item whose Git author email matches the viewer; meanwhile a REST open PR carrying
    # only user.login="peer" and a published stop is still ignored by `forge next --wait`.
    _push_remote_fix(
        remote, tmp_path, "own-remote-fix", email="forge-test@example.com", name="Viewer",
        state_extra={"status": "working", "started_by": "other-login"},
    )
    repo.git("fetch", "-q", "origin")
    rest_stop = json.dumps({
        "head": "0" * 40, "kind": "owner", "reason": "Peer stop on REST PR.",
        "next_step": "forge work peer-rest-pr", "recipient_login": None,
    })
    rest_pr = {
        "number": 52, "state": "open",
        "html_url": "https://github.com/acme/client/pull/52",
        "user": {"login": "peer"},
        "body": f"<!-- forge:begin -->\n<!-- forge:runner-stop {rest_stop} -->\n<!-- forge:end -->",
        "head": {"ref": "fix/peer-rest-pr", "sha": "0" * 40, "repo": {"full_name": "acme/client"}},
        "base": {"ref": "main", "repo": {"full_name": "acme/client"}},
    }
    polled = repo.bin / "polled-rest"
    _install(
        repo.bin, "gh",
        f"""#!{sys.executable}
import json, pathlib, sys
args = sys.argv[1:]
if args[:1] == ["api"] and "repos/{{owner}}/{{repo}}/pulls" in args[-1]:
    pathlib.Path({polled.as_posix()!r}).touch()
    sys.stdout.write('HTTP/2 200\\nETag: "pulls-peer"\\n\\n' + json.dumps({rest_pr!r}) + "\\n")
    sys.exit(0)
if args[:2] == ["pr", "list"]:
    sys.stdout.write("[]\\n")
    sys.exit(0)
sys.exit(1)
""",
    )
    watch_env = {k: v for k, v in os.environ.items() if k != "FORGE_NO_RUNNER"}
    watch_env["FORGE_RUNNER_PASS"] = "0.1"
    from test_runner_moves_approved_work_to_merge import _wait_for
    watch_out = tmp_path / "rest-wait.log"
    with watch_out.open("w+b") as stream, subprocess.Popen(
        [sys.executable, str(repo.bin / "forge"), "next", "--wait"],
        cwd=repo.path, env=watch_env, stdin=subprocess.DEVNULL,
        stdout=stream, stderr=subprocess.STDOUT,
    ) as rest_wait:
        try:
            _wait_for(
                lambda: polled.exists() and (repo.path / ".git/forge/prs-cache.json").is_file(),
                timeout=20,
            )
            # Trigger viewer's own stop while the peer REST PR is cached; only own-remote-fix wakes.
            own_clone = tmp_path / "clone-own-remote-fix"
            own_state = own_clone / ".factory/fixes/own-remote-fix.json"
            data = json.loads(own_state.read_text("utf-8"))
            data["status"] = "started"
            own_state.write_text(json.dumps(data), encoding="utf-8")
            _git_as(own_clone, "forge-test@example.com", "Viewer", "add", ".factory/fixes/own-remote-fix.json")
            _git_as(own_clone, "forge-test@example.com", "Viewer", "commit", "-qm", "Park own fix")
            _git_as(own_clone, "forge-test@example.com", "Viewer", "push", "-q", "origin", "fix/own-remote-fix")
            repo.git("fetch", "-q", "origin")
            assert rest_wait.wait(timeout=20) == 0, watch_out.read_text(encoding="utf-8")
        finally:
            if rest_wait.poll() is None:
                rest_wait.kill()
            rest_wait.wait(timeout=10)
    shown = watch_out.read_text(encoding="utf-8")
    saved = json.loads((repo.path / ".git/forge/prs-cache.json").read_text("utf-8"))
    assert saved["open_snapshot"][0]["author"] == {"login": "peer"}, saved
    assert "own-remote-fix needs you:" in shown, shown
    assert "peer-only-fix" not in shown, shown
    assert "peer-rest-pr" not in shown, shown
