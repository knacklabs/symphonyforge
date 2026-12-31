"""The pull request check tells workers how to record missing proof."""

import pytest

from test_close import GREEN, env, run  # noqa: F401 -- pytest fixture env
from test_done_when_tests import _ci_close, _greeting_files, _proof, _start_fix_without_proof

STORY = "FIX-PROOF-LIST-FAILURE-SAYS-WHY"


@pytest.mark.parametrize("earlier_proof", [False, True], ids=["no-earlier-proof", "renamed-test"])
def test_1_pr_check_explains_missing_proof(env, earlier_proof):
    # A merge-only Proof list can leave the gate with no test name or with an older name
    # that no longer exists. Both refusals need the same guidance. Use real Git and Forge.
    _ci_close(env)
    _, where = _start_fix_without_proof(env, _greeting_files())
    repo = env.repo
    base = repo.git("rev-parse", "main")
    test_file = "tests/test_greeting.py"
    expected = "The fix's Done-when line names no test in the Proof list."
    if earlier_proof:
        _proof(env, where, f"- Done when: `{test_file}::test_1_greets` (reuse)")
        expected = f"{test_file}::test_1_greets is not on this branch."
    repo.git("commit", "--allow-empty", "-m", "Update main")
    repo.git("merge", "--no-commit", "main", cwd=where)
    if earlier_proof:
        renamed = "tests/test_welcome.py"
        repo.git("mv", test_file, renamed, cwd=where)
        test_file = renamed
    repo.git("commit", "-m", "Merge main", "-m",
             f"Proof list:\n- Done when: `{test_file}::test_1_greets` (reuse)", cwd=where)

    checked = repo.forge("hook", "pr-check", "--base", base, "--head",
                         repo.git("rev-parse", "HEAD", cwd=where), "--branch", "fix/tidy-readme")
    output = checked.stdout + checked.stderr
    assert checked.returncode == 1, output
    assert f"Done-when proof: {expected}" in output
    assert "Put each test name in backticks." in output
    assert "Forge skips Proof lists on merge commits." in output


@pytest.mark.parametrize("case", ["missing-done-when", "missing-test", "valid-ci-unrun"])
def test_2_ci_close_refuses_bad_proof_list_before_review_and_push(env, case):
    # Closest: test_1 checks forge-pr-check directly; this proves CI-mode forge close
    # rejects malformed or missing proof locally before calling review or pushing.
    _ci_close(env)
    if case == "valid-ci-unrun":
        env.checks(GREEN + [run("build")])
    item, where = _start_fix_without_proof(env, _greeting_files())
    if case == "missing-done-when":
        proof = "Proof list:\ntests/test_greeting.py::test_1_greets"
        expected = "Done-when proof: The fix's Done-when line names no test in the Proof list."
    elif case == "missing-test":
        proof = "Proof list:\n- Done when: `tests/test_missing.py::test_1_greets` (reuse)"
        expected = "Done-when proof: tests/test_missing.py::test_1_greets is not on this branch."
    else:
        proof = "Proof list:\n- Done when: `tests/test_greeting.py::test_1_greets` (reuse)"
        expected = "Ready:"
    env.repo.git("commit", "--allow-empty", "-q", "-m", "Proof", "-m", proof, cwd=where)

    closed = env.close(item)
    output = closed.stdout + closed.stderr
    if case == "valid-ci-unrun":
        assert closed.returncode == 0, output
        assert expected in output
        assert len(env.review_calls()) == 1
    else:
        assert closed.returncode == 1, output
        assert expected in output
        assert len(env.review_calls()) == 0
        assert not env.repo.git("ls-remote", "origin", f"fix/{item}")
