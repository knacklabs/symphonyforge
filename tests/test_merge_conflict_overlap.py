"""file_queue ignores incoming merge-staged files when MERGE_HEAD is open."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from test_file_queue_order import _commit_file, _configure, _single_task_doc
from test_task import story

STORY = "FIX-MERGE-CONFLICT-OVERLAP"
pytestmark = pytest.mark.platform


def test_1_file_queue_ignores_incoming_merge_staged_files_with_merge_head_open(repo):
    _configure(repo)
    for rel in (
        "conflict.py",
        "incoming_mod.py",
        "incoming_del.py",
        "incoming_ren_old.py",
        "incoming_edited.py",
    ):
        repo.write(rel, "base\n")
    repo.git("add", "-A")
    repo.git("commit", "-qm", "Seed shared files")
    repo.git("push", "-q", "origin", "main")

    # Start an older task branch and edit conflict.py on it.
    old_doc = _single_task_doc("Old task", "OLD", "`unrelated_old.py`")
    story(repo, doc=old_doc, approved=old_doc, key="OLD")
    started = repo.forge("task", "start", "OLD/OLD")
    assert started.returncode == 0, started.stdout + started.stderr
    old_tree = Path(started.stdout.splitlines()[0].rsplit(" in ", 1)[1])
    _commit_file(old_tree, "conflict.py", "old-branch\n", "Edit conflict on old branch")

    # Advance main with a conflicting edit to conflict.py plus several unrelated incoming changes.
    repo.write("conflict.py", "main-branch\n")
    repo.write("incoming_mod.py", "main-mod\n")
    repo.write("incoming_add.py", "main-add\n")
    repo.git("rm", "-q", "incoming_del.py")
    repo.git("mv", "incoming_ren_old.py", "incoming_ren_new.py")
    repo.write("incoming_edited.py", "main-edited\n")
    repo.git("add", "-A")
    repo.git("commit", "-qm", "Advance main with incoming changes")
    repo.git("push", "-q", "origin", "main")

    # Leave a conflicted merge open in old_tree with incoming files cleanly staged.
    repo.git("fetch", "-q", "origin", cwd=old_tree)
    merged = subprocess.run(
        ["git", "merge", "--no-edit", "origin/main"],
        cwd=old_tree, capture_output=True, text=True,
    )
    assert merged.returncode != 0
    assert subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        cwd=old_tree, capture_output=True,
    ).returncode == 0

    # Add real local edits on top of the open merge: those must still block overlapping tasks.
    (old_tree / "incoming_edited.py").write_text("local-after-merge\n", encoding="utf-8")
    (old_tree / "own_staged.py").write_text("own-staged\n", encoding="utf-8")
    subprocess.run(["git", "add", "own_staged.py"], cwd=old_tree, check=True)
    (old_tree / "own_untracked.py").write_text("own-untracked\n", encoding="utf-8")

    # Unrelated tasks declaring only incoming merge-staged files must not be blocked.
    for key, path in (
        ("IMOD", "incoming_mod.py"),
        ("IADD", "incoming_add.py"),
        ("IDEL", "incoming_del.py"),
        ("IRENOLD", "incoming_ren_old.py"),
        ("IRENNEW", "incoming_ren_new.py"),
    ):
        doc = _single_task_doc(f"Task {key}", "T", f"`{path}`")
        story(repo, doc=doc, approved=doc, key=key)
        res = repo.forge("task", "start", f"{key}/T")
        assert res.returncode == 0, f"{key} unexpectedly blocked on {path}: {res.stderr}"

    # Tasks overlapping real local changes or the unmerged conflict must remain blocked.
    for key, path in (
        ("CFLCT", "conflict.py"),
        ("IEDIT", "incoming_edited.py"),
        ("OSTGD", "own_staged.py"),
        ("OUNTR", "own_untracked.py"),
    ):
        doc = _single_task_doc(f"Task {key}", "T", f"`{path}`")
        story(repo, doc=doc, approved=doc, key=key)
        res = repo.forge("task", "start", f"{key}/T")
        assert res.returncode == 1, f"{key} should be blocked on {path}: {res.stdout}{res.stderr}"
        assert f"{key}/T is waiting for OLD/OLD on {path}." in res.stderr
