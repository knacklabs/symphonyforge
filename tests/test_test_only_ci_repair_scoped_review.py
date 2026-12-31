"""Test-only CI repairs on an already-accepted or split production tree get a scoped review.

Only Autoreview and GitHub are faked; real forge close and forge hook pr-check commands own
review scoping, preservation of owner-accepted/split state, and fingerprint agreement.
"""
import json

import pytest

from test_close import GREEN, blocked, body, env, finding  # noqa: F401 -- pytest fixture
from test_hotspot_stop import saved, seed

STORY = "test-only-ci-repair-scoped-review"


def _stop_fix(env):
    seed(env, "src/a.py")
    env.checks(GREEN)
    item, where = env.start_fix({"app.py": "def greet():\n    return 'hello'\n",
                                 "src/a.py": "pass  # initial\n"})
    defect = {
        **finding("P0", "Round 1 defect", "src/a.py"),
        "body": "Gain 5, Work 1, Harm 5\nCase: normal use - Normal saves lose the basket.",
    }
    env.reviews(blocked(defect), blocked(defect))
    assert env.close(item).returncode == 1
    env.commit(where, "src/a.py", "pass  # round 2\n", "Second attempt")
    stopped = env.close(item)
    assert stopped.returncode == 1, stopped.stdout + stopped.stderr
    assert "One more round, split or accept?" in stopped.stderr
    return item, where, defect


@pytest.mark.parametrize("mode", ["accept", "split", "accept-after-main-move"])
def test_1_test_only_repair_scopes_review_and_keeps_production_state(env, mode):
    item, where, defect = _stop_fix(env)
    choice = "split" if mode == "split" else "accept"
    reason = "Owner resolves the remaining production finding"
    resolved = env.close(item, "--resolve", choice, "--reason", reason)
    assert resolved.returncode == 0, resolved.stdout + resolved.stderr
    if mode == "accept":
        first_clean = env.close(item)
        assert first_clean.returncode == 0, first_clean.stdout + first_clean.stderr
        env.open_pr(body(env.gh_calls("pr", "create")[-1]))
    elif mode == "accept-after-main-move":
        first_clean = env.close(item)
        assert first_clean.returncode == 0, first_clean.stdout + first_clean.stderr
        env.open_pr(body(env.gh_calls("pr", "create")[-1]))
        env.commit(env.repo.path, "NEWS.md", "Unrelated main change\n", "Advance main")
        env.repo.git("push", "-q", "origin", "main")
        env.repo.git("fetch", "-q", "origin", "main", cwd=where)
        env.repo.git("merge", "-q", "--no-edit", "origin/main", cwd=where)
    else:
        env.commit(where, "tests/test_greeting.py", "def test_seed():\n    assert True\n", "Seed test")
        env.reviews(blocked(defect))
        seeded = env.close(item)
        assert seeded.returncode == 0, seeded.stdout + seeded.stderr
        env.open_pr(body(env.gh_calls("pr", "create")[-1]))
        saved_before = saved(where, item)["review"]
        assert any("Split into follow-up" in str(f.get("follow_up", "")) for f in saved_before["findings"])

    saved_review = saved(where, item)["review"]
    reviewed_commit = saved_review.get("test_only_baseline") or saved_review["commit"]
    before_calls = len(env.review_calls())
    # Test-only CI repair plus Forge bookkeeping (.factory/** and plans/spotted/**).
    env.commit(where, ".factory/repair-note.txt", "CI repair note\n", "Record repair note")
    env.commit(where, "plans/spotted/repair.json", '{"items": []}\n', "Update spotted note")
    env.commit(where, "tests/test_greeting.py", "def test_greeting():\n    assert 1 == 1\n",
               "Repair failing test")

    # Autoreview tries to re-open a P0 on unchanged production code; Forge must drop it.
    spurious = {
        **finding("P0", "Re-opened production defect", "src/a.py"),
        "body": "Gain 5, Work 1, Harm 5\nCase: normal use - Unchanged production file.",
    }
    env.reviews(blocked(spurious))
    closed = env.close(item)

    assert closed.returncode == 0, closed.stdout + closed.stderr
    assert "Ready:" in closed.stdout
    assert "One more round, split or accept?" not in closed.stderr
    assert len(env.review_calls()) == before_calls + 1

    call = env.review_calls()[-1]
    prompt = env.prompt()
    assert "## Test-only repair review" in prompt
    assert "tests/test_greeting.py" in prompt
    assert "## Repair review" not in prompt
    assert "This merge brought in the default branch" not in prompt
    if mode != "accept-after-main-move":
        assert call["args"][call["args"].index("--base") + 1] == reviewed_commit

    review_state = saved(where, item)["review"]
    assert review_state["status"] == "clean"
    assert not any(f["title"] == "Re-opened production defect" for f in review_state["findings"])
    if mode.startswith("accept"):
        assert any(d.get("accepted") and reason in d.get("because", "") for d in review_state["dismissals"])
        assert f"Human accepted the remaining finding: {reason}" in body(env.gh_calls("pr", "edit")[-1])
    else:
        assert any("Split into follow-up" in str(f.get("follow_up", "")) for f in review_state["findings"])

    checked = env.repo.forge(
        "hook", "pr-check", "--base", "origin/main", "--head", "HEAD",
        "--branch", "fix/tidy-readme", cwd=where,
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr

    # A real blocking finding in the changed test file itself must still block close.
    env.commit(where, "tests/test_greeting.py", "def test_greeting():\n    assert True\n",
               "Weaken test assertion")
    test_defect = {
        **finding("P1", "Test: weakened test assertion", "tests/test_greeting.py"),
        "body": "Gain 4, Work 1, Harm 3\nCase: normal use - Assertion always passes.",
    }
    env.reviews(blocked(test_defect))
    weakened = env.close(item)
    assert weakened.returncode == 1, weakened.stdout + weakened.stderr
    assert "Test: weakened test assertion" in weakened.stdout
    assert saved(where, item)["review"]["test_only_baseline"] == reviewed_commit

    # Second test-only repair after a blocked test finding stays scoped to the production baseline.
    env.open_pr(body(env.gh_calls("pr", "edit")[-1]), draft=True)
    assert env.close(item, "--resolve", "more", "--reason", "Fix weakened test assertion").returncode == 0
    env.commit(where, "tests/test_greeting.py", "from app import greet\n\ndef test_greeting():\n    assert greet() == 'hello'\n",
               "Restore strong assertion")
    env.reviews(blocked(spurious))
    recovered = env.close(item)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert "Ready:" in recovered.stdout
    second_call = env.review_calls()[-1]
    second_prompt = env.prompt()
    assert "## Test-only repair review" in second_prompt
    assert "tests/test_greeting.py" in second_prompt
    assert "Test: weakened test assertion" in second_prompt
    assert "## Repair review" not in second_prompt
    assert "This merge brought in the default branch" not in second_prompt
    if mode != "accept-after-main-move":
        assert second_call["args"][second_call["args"].index("--base") + 1] == reviewed_commit
    final_review = saved(where, item)["review"]
    assert final_review["status"] == "clean"
    assert final_review["test_only_baseline"] == reviewed_commit
    assert not any(f["title"] == "Re-opened production defect" for f in final_review["findings"])
    if mode.startswith("accept"):
        assert any(d.get("accepted") and reason in d.get("because", "") for d in final_review["dismissals"])
    else:
        assert any("Split into follow-up" in str(f.get("follow_up", "")) for f in final_review["findings"])
    rechecked = env.repo.forge(
        "hook", "pr-check", "--base", "origin/main", "--head", "HEAD",
        "--branch", "fix/tidy-readme", cwd=where,
    )
    assert rechecked.returncode == 0, rechecked.stdout + rechecked.stderr


def test_2_mixed_test_and_production_change_keeps_full_review(env):
    item, where, _ = _stop_fix(env)
    reason = "Owner accepts for now"
    assert env.close(item, "--resolve", "accept", "--reason", reason).returncode == 0
    assert env.close(item).returncode == 0
    env.open_pr(body(env.gh_calls("pr", "create")[-1]))

    accepted_commit = saved(where, item)["review"]["commit"]
    branch_base = env.repo.git("merge-base", "origin/main", "HEAD", cwd=where)
    before_calls = len(env.review_calls())
    env.commit(where, "tests/test_greeting.py", "def test_greeting():\n    assert True\n",
               "Update test")
    env.commit(where, "app.py", "def greet():\n    return 'changed'\n", "Change production code")
    prod_defect = {
        **finding("P0", "Production regression", "app.py"),
        "body": "Gain 5, Work 1, Harm 5\nCase: normal use - Greeting broke.",
    }
    env.reviews(blocked(prod_defect))
    closed = env.close(item)

    assert closed.returncode == 1, closed.stdout + closed.stderr
    assert "Production regression" in closed.stderr
    assert len(env.review_calls()) == before_calls + 1
    call = env.review_calls()[-1]
    actual_base = call["args"][call["args"].index("--base") + 1]
    assert actual_base == branch_base
    assert actual_base != accepted_commit
    prompt = env.prompt()
    assert "## Test-only repair review" not in prompt
    assert "## Repair review" not in prompt
    assert "This merge brought in the default branch" not in prompt
