"""A fix touching only test files under an interfaces glob passes pre-commit and forge-pr-check."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from test_close import env  # noqa: F401 (shared fixture) -- used by pytest injection

STORY = "FIX-INTERFACES-EXCLUDE-TESTS"


def test_1_test_only_routes_fix_passes_pre_commit_and_pr_check(env):
    item, where = env.start_fix({"tests/routes/test_users.py": "def test_ok():\n    assert len('users') == 5\n"})
    # Install the pre-commit hook shim the way forge sync does.
    shim = env.repo.path / ".git" / "hooks" / "pre-commit"
    shim.parent.mkdir(parents=True, exist_ok=True)
    shim.write_text(f'#!/bin/sh\nexec "{Path(sys.executable).as_posix()}" '
                    f'"{(env.repo.bin / "forge").as_posix()}" hook pre-commit "$@"\n', encoding="utf-8")
    shim.chmod(0o755)

    target = where / "tests" / "routes" / "test_more.py"
    target.write_text("def test_more():\n    assert len('more') == 4\n", encoding="utf-8")
    subprocess.run(["git", "add", "tests/routes/test_more.py"], cwd=where, check=True)
    committed = subprocess.run(["git", "commit", "-q", "-m", "Add route test"], cwd=where,
                               capture_output=True, text=True, encoding="utf-8")
    assert committed.returncode == 0, committed.stderr

    closed = env.close(item)
    assert closed.returncode == 0, closed.stderr
    pull = ["--base", env.repo.git("rev-parse", "HEAD"), "--branch", "fix/tidy-readme",
            "--head", env.repo.git("rev-parse", "HEAD", cwd=where)]
    checked = env.repo.forge("hook", "pr-check", *pull)
    assert checked.returncode == 0, checked.stderr
    assert checked.stdout == "forge-pr-check passed for fix/tidy-readme.\n"
