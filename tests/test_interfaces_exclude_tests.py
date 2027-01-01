"""Test files under route folders are not treated as interface changes on fix branches."""
from __future__ import annotations

import subprocess

import pytest

from test_close import env  # noqa: F401 -- shared pytest fixture
from test_githooks import hooked, start_fix

STORY = "FIX-INTERFACES-EXCLUDE-TESTS"

ROUTE_TESTS = (
    ("apps/server/src/modules/mod/tests/routes/foo.db.test.ts",
     "test('ok', () => expect(status).toBe(200));\n"),
    ("src/routes/bar.test.ts", "test('ok', () => expect(status).toBe(200));\n"),
    ("src/routes/qux.spec.ts", "test('ok', () => expect(status).toBe(200));\n"),
    ("tests/routes/test_baz.py", "def test_ok(status):\n    assert status == 200\n"),
)
PROD_ROUTE = "apps/server/src/modules/mod/routes/foo.ts"


def _commit_files(folder, files: dict[str, str], *, verify: bool = True) -> subprocess.CompletedProcess:
    for rel, text in files.items():
        target = folder / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=folder, check=True)
    flags = () if verify else ("--no-verify",)
    return subprocess.run(["git", "commit", "-q", "-m", "Work", *flags], cwd=folder,
                          capture_output=True, text=True, encoding="utf-8")


@pytest.mark.platform
def test_1_pre_commit_allows_route_tests_and_refuses_route_code(repo):
    hooked(repo, interfaces=["**/routes/**"])

    _, folder = start_fix(repo, "Add route regression tests")
    ok = _commit_files(folder, dict(ROUTE_TESTS))
    assert ok.returncode == 0, ok.stderr

    fix, prod_folder = start_fix(repo, "Change a route handler")
    blocked = _commit_files(prod_folder, {PROD_ROUTE: "export const handler = () => {};\n"})
    assert blocked.returncode != 0
    assert blocked.stderr == (
        f"Fix {fix} changes the interface {PROD_ROUTE}, so it has to become a story, unless "
        f"the human allows it with forge fix allow-large.\n"
        f"Next: forge story new <KEY> --from-fix {fix}\n"
    )


@pytest.mark.platform
def test_2_pr_check_allows_route_tests_and_refuses_route_code(env):
    item, ok_folder = env.start_fix(dict(ROUTE_TESTS))
    assert env.close(item).returncode == 0
    base = env.repo.git("rev-parse", "HEAD")
    head = env.repo.git("rev-parse", "HEAD", cwd=ok_folder)
    passed = env.repo.forge("hook", "pr-check", "--base", base, "--branch", "fix/tidy-readme", "--head", head)
    assert passed.returncode == 0, passed.stderr
    assert passed.stdout == "forge-pr-check passed for fix/tidy-readme.\n"

    # A production file under routes/ is still refused on a separate fix.
    prod_folder = env.tmp / "prod-route"
    env.repo.git("worktree", "add", "-q", "-b", "fix/change-route", str(prod_folder))
    fix_state = (
        (ok_folder / ".factory/fixes/tidy-readme.json").read_text(encoding="utf-8")
        .replace("tidy-readme", "change-route")
    )
    _commit_files(
        prod_folder,
        {
            ".factory/fixes/change-route.json": fix_state,
            PROD_ROUTE: "export const handler = () => {};\n",
        },
        verify=False,
    )
    prod_head = env.repo.git("rev-parse", "HEAD", cwd=prod_folder)
    refused = env.repo.forge("hook", "pr-check", "--base", base, "--branch", "fix/change-route", "--head", prod_head)
    assert refused.returncode == 1
    assert refused.stderr.splitlines()[-2:] == [
        f"The fix on fix/change-route changes the interface path {PROD_ROUTE}, and has no allow-large reason.",
        "Next: forge story new <KEY> --from-fix change-route (or, with the human's permission, "
        'forge fix allow-large "<reason>")',
    ]
