"""Conflicted open merges do not leak staged incoming files into file_queue ownership,
and runner reconcile aborts failed remote branch merges cleanly."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import ROOT
from test_close import env  # noqa: F401 -- pytest fixture import
from test_file_queue_order import _commit_file, _configure, _single_task_doc
from test_task import story  # noqa: F401 -- pytest fixture import

STORY = "FIX-CLOSED-PR-MERGE-OVERLAP"
pytestmark = pytest.mark.platform


def _merge_open(folder: Path) -> bool:
    return subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        cwd=folder,
        capture_output=True,
    ).returncode == 0


def _start_task_with_conflicted_merge(repo) -> tuple[str, Path]:
    _configure(repo)
    repo.write("conflict.py", "value = 'base'\n")
    repo.write("unrelated.py", "value = 'base'\n")
    repo.write("deleted_on_main.py", "value = 'base'\n")
    repo.write("old_name.py", "value = 'renamed'\n")
    repo.git("add", "-A")
    repo.git("commit", "-qm", "Seed shared files")
    repo.git("push", "-q", "origin", "main")

    old_doc = _single_task_doc("Old work", "ONE", "`own.py`, `conflict.py`")
    unrelated_doc = _single_task_doc("Unrelated work", "TWO", "`unrelated.py`")
    clash_doc = _single_task_doc("Clash work", "THREE", "`conflict.py`")
    story(repo, doc=old_doc, approved=old_doc, key="OLD")

    started = repo.forge("task", "start", "OLD/ONE")
    assert started.returncode == 0, started.stdout + started.stderr
    task_tree = Path(started.stdout.splitlines()[0].rsplit(" in ", 1)[1])
    _commit_file(task_tree, "own.py", "own = True\n", "Add own file")
    _commit_file(task_tree, "conflict.py", "value = 'task'\n", "Edit conflict file on task")

    story(repo, doc=unrelated_doc, approved=unrelated_doc, key="OTHER")
    story(repo, doc=clash_doc, approved=clash_doc, key="CLASH")

    _commit_file(repo.path, "conflict.py", "value = 'main'\n", "Edit conflict file on main")
    _commit_file(repo.path, "unrelated.py", "value = 'main'\n", "Edit unrelated file on main")
    _commit_file(repo.path, "added_on_main.py", "added = True\n", "Add file on main")
    subprocess.run(["git", "rm", "-q", "deleted_on_main.py"], cwd=repo.path, check=True)
    subprocess.run(["git", "mv", "old_name.py", "new_name.py"], cwd=repo.path, check=True)
    subprocess.run(["git", "commit", "-qm", "Delete and rename files on main"], cwd=repo.path, check=True)
    repo.git("push", "-q", "origin", "main")

    merged = subprocess.run(
        ["git", "merge", "--no-edit", "main"],
        cwd=task_tree,
        capture_output=True,
        text=True,
    )
    assert merged.returncode != 0
    assert _merge_open(task_tree)
    (task_tree / "draft.py").write_text("draft = True\n", encoding="utf-8")
    (task_tree / "local_staged.py").write_text("staged = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "local_staged.py"], cwd=task_tree, check=True)
    (task_tree / "unstaged.py").write_text("a = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "unstaged.py"], cwd=task_tree, check=True)
    (task_tree / "unstaged.py").write_text("a = 2\n", encoding="utf-8")
    return "OLD/ONE", task_tree


def test_1_open_conflicted_merge_ignores_staged_incoming_main_files(repo):
    item, task_tree = _start_task_with_conflicted_merge(repo)

    # Through the real CLI, unrelated work starts cleanly while a real conflict still blocks.
    unrelated = repo.forge("task", "start", "OTHER/TWO")
    assert unrelated.returncode == 0, unrelated.stdout + unrelated.stderr
    blocked = repo.forge("task", "start", "CLASH/THREE")
    assert blocked.returncode == 1, blocked.stdout + blocked.stderr
    assert f"CLASH/THREE is waiting for {item} on conflict.py." in blocked.stderr

    # Verify both direct and worktree_status-cached file_queue paths ignore staged incoming merge files
    # while preserving genuine locally staged files.
    script = f"""
import sys
from pathlib import Path
sys.path.insert(0, {json.dumps(str(ROOT / 'src'))})
from forge.workflows import file_queue, work_queue

top = Path({json.dumps(str(repo.path))})
tree = Path({json.dumps(str(task_tree))})
raw_status = work_queue.worktree_status_paths(tree)
assert raw_status is not None
for incoming in ("unrelated.py", "added_on_main.py", "deleted_on_main.py", "old_name.py", "new_name.py"):
    assert incoming in raw_status, (incoming, raw_status)

for use_cache in (False, True):
    if use_cache:
        history = {{"landed": "main", "worktree_status": {{tree: raw_status}}}}
        dirty = file_queue._worktree_dirty_paths(tree, history=history)
    else:
        dirty = file_queue._worktree_dirty_paths(tree)
    for kept in ("conflict.py", "draft.py", "local_staged.py", "unstaged.py"):
        assert kept in dirty, (use_cache, kept, dirty)
    for incoming in ("unrelated.py", "added_on_main.py", "deleted_on_main.py", "old_name.py", "new_name.py"):
        assert incoming not in dirty, (use_cache, incoming, dirty)

items = file_queue.collect_items(top, "main")
entry = next(e for e in items if e.item == {json.dumps(item)})
for kept in ("own.py", "conflict.py", "draft.py", "local_staged.py", "unstaged.py"):
    assert kept in entry.actual_paths, (kept, entry.actual_paths)
for incoming in ("unrelated.py", "added_on_main.py", "deleted_on_main.py", "old_name.py", "new_name.py"):
    assert incoming not in entry.actual_paths, (incoming, entry.actual_paths)
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr


def test_2_runner_reconcile_aborts_conflicting_remote_branch_merge(env, monkeypatch):
    item, where = env.start_fix()
    repo = env.repo
    repo.git("push", "-q", "origin", "fix/tidy-readme", cwd=where)
    (where / "app.py").write_text("print('amended')\n", encoding="utf-8")
    repo.git("add", "app.py", cwd=where)
    repo.git("commit", "--amend", "-qm", "Amend the greeting", cwd=where)
    local = repo.git("rev-parse", "HEAD", cwd=where)
    monkeypatch.setenv("FORGE_RUNNER", "1")

    closed = env.close(item)

    assert closed.returncode == 1
    assert "The merge of the remote branch conflicts in app.py; the merge was aborted." in closed.stderr
    assert "merge origin/fix/tidy-readme" in closed.stderr
    assert repo.git("rev-parse", "HEAD", cwd=where) == local
    assert repo.git("status", "--porcelain", cwd=where) == ""
    assert not _merge_open(where)


def test_3_runner_reconcile_aborts_hook_failed_remote_branch_merge(env, monkeypatch):
    item, where = env.start_fix()
    repo = env.repo
    repo.git("push", "-q", "origin", "fix/tidy-readme", cwd=where)
    repo.git("commit", "--amend", "-qm", "Amend the work", cwd=where)
    local = repo.git("rev-parse", "HEAD", cwd=where)
    hooks = env.tmp / "merge-hooks"
    hooks.mkdir()
    hook = hooks / "pre-merge-commit"
    hook.write_text("#!/bin/sh\necho 'merge hook refused' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    repo.git("config", "core.hooksPath", hooks.as_posix(), cwd=where)
    monkeypatch.setenv("FORGE_RUNNER", "1")

    closed = env.close(item)

    assert closed.returncode == 1
    assert "The merge of the remote branch failed; the merge was aborted: merge hook refused" in closed.stderr
    assert repo.git("rev-parse", "HEAD", cwd=where) == local
    assert repo.git("status", "--porcelain", cwd=where) == ""
    assert not _merge_open(where)


def test_4_runner_reconcile_preserves_preexisting_merge_with_staged_resolutions(env, monkeypatch):
    item, where = env.start_fix()
    repo = env.repo
    repo.git("push", "-q", "origin", "fix/tidy-readme", cwd=where)
    remote = repo.git("rev-parse", "HEAD", cwd=where)
    (where / "app.py").write_text("print('amended')\n", encoding="utf-8")
    repo.git("add", "app.py", cwd=where)
    repo.git("commit", "--amend", "-qm", "Amend the greeting", cwd=where)
    local = repo.git("rev-parse", "HEAD", cwd=where)

    first = env.close(item)
    assert first.returncode == 1
    assert _merge_open(where)

    # Developer resolves the conflict and stages the resolution without committing yet.
    (where / "app.py").write_text("print('resolved')\n", encoding="utf-8")
    repo.git("add", "app.py", cwd=where)
    monkeypatch.setenv("FORGE_RUNNER", "1")

    retried = env.close(item)

    assert retried.returncode == 1
    assert "The merge of the remote branch failed:" in retried.stderr
    assert "aborted" not in retried.stderr
    assert "finish or abort the merge, then retry this command" in retried.stderr
    assert repo.git("rev-parse", "HEAD", cwd=where) == local
    assert repo.git("rev-parse", "MERGE_HEAD", cwd=where) == remote
    assert (where / "app.py").read_text("utf-8") == "print('resolved')\n"
    assert repo.git("diff", "--cached", "--name-only", cwd=where) == "app.py"
    assert repo.git("show", ":app.py", cwd=where) == "print('resolved')"
