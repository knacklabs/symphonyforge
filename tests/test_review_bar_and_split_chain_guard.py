"""Review prompt bar against contrived edge cases and guards against recursive split chains."""
from __future__ import annotations

import json

import pytest

from conftest import ROOT
from test_close import CLEAN, GREEN, blocked, env, finding  # noqa: F401 -- pytest fixture
from test_worker import install_claude

STORY = "tighten-review-bar-against-contrived-edg"
pytestmark = pytest.mark.platform


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_1_review_template_focuses_on_majority_users_within_byte_limit():
    raw = (ROOT / "src/forge/templates/review.md").read_bytes()
    assert len(raw) <= 43_500, f"review.md is {len(raw):,} bytes (limit 43,500)"
    text = _flat(raw.decode("utf-8"))
    for phrase in (
        "Your working folder is a read-only checkout",
        "the standard note that the sandbox is empty does not apply to this run",
        "Pin every finding to a line in a file this branch changes",
        "majority-user impact in normal use",
        "compliance checkboxes or contrived synthetic or adversarial parser inputs",
        "unless the task or fix targets security or parser hardening",
        "Keep rare/synthetic edge cases advisory (`P2`) or omit them",
    ):
        assert phrase in text, phrase


def test_2_split_of_split_avoids_nested_prefix_and_warns(env):
    repo = env.repo
    env.checks(GREEN)
    env.commit(repo.path, "src/cart.py", "def save():\n    return True\n", "Add cart helper")
    repo.git("push", "-q", "origin", "main")

    # Simulate a legacy split fix (no split_fix flag or stacked_on) that can still reach --resolve split.
    parent_slug = "review-findings-split-from-cart"
    parent_item, parent_where = env.start(
        parent_slug,
        f"fix/{parent_slug}",
        f".factory/fixes/{parent_slug}.json",
        {
            "kind": "fix",
            "why": "Review findings split from cart: Cart save drops coupons (src/cart.py:1)",
            "done_when": "A review no longer finds: Cart save drops coupons (src/cart.py:1)",
        },
        {"src/cart.py": "def save():\n    return False\n"},
    )
    defect = finding("P0", "Cart save drops coupons", "src/cart.py", 1)
    for attempt in range(2):
        env.commit(parent_where, "src/cart.py", f"def save():\n    return {attempt}\n")
        env.reviews(blocked(defect))
        stopped = env.close(parent_item)
        assert stopped.returncode == 1, stopped.stdout + stopped.stderr
    assert "already a follow-up split; prefer Accept or Drop" in stopped.stderr

    branches_before = set(repo.git("branch", "--format=%(refname:short)").splitlines())
    split = env.close(parent_item, "--resolve", "split", "--reason", "Split again to track coupon bug")
    assert split.returncode == 0, split.stdout + split.stderr
    assert "already a follow-up split (depth 2)" in split.stdout + split.stderr
    assert "prefer Accept or Drop" in split.stdout + split.stderr

    [child_branch] = set(repo.git("branch", "--format=%(refname:short)").splitlines()) - branches_before
    child_name = child_branch.removeprefix("fix/")
    assert not child_name.startswith("review-findings-split-from-review-findin"), child_name
    assert child_name.startswith("review-findings-split-from-cart"), child_name

    child_state = json.loads(repo.git("show", f"{child_branch}:.factory/fixes/{child_name}.json"))
    assert child_state["split_from"] == "cart"
    assert child_state["split_depth"] == 2
    assert child_state["split_files"] == ["src/cart.py"]
    assert child_state["split_fix"] is True

    # Direct forge fix start with a truncated nested split-from title also avoids piling prefixes.
    nested = repo.forge(
        "fix", "start",
        "Review findings split from review-findings-split-from-review-findin-25: Edge bug (src/cart.py:1)",
        "--done", "A review no longer finds: Edge bug (src/cart.py:1)",
    )
    assert nested.returncode == 0, nested.stdout + nested.stderr
    started_line = next(line for line in nested.stdout.splitlines() if line.startswith("Started fix "))
    started_name = started_line.split()[2]
    assert not started_name.startswith("review-findings-split-from-review-findin"), started_name
    assert started_name == "review-findings-split-from-item", started_name


def test_3_split_followup_warns_when_all_cited_files_removed_on_main(env):
    repo = env.repo
    install_claude(repo)
    env.checks(GREEN)
    env.commit(repo.path, "src/retired.py", "def old():\n    return 1\n", "Add retired module")
    env.commit(repo.path, "src/kept.py", "def live():\n    return 1\n", "Add kept module")
    repo.git("push", "-q", "origin", "main")
    base = repo.git("rev-parse", "origin/main")

    gone_item, _ = env.start(
        "review-findings-split-from-retired",
        "fix/review-findings-split-from-retired",
        ".factory/fixes/review-findings-split-from-retired.json",
        {
            "kind": "fix",
            "why": "Review findings split from retired: Old bug (src/retired.py:1)",
            "done_when": "A review no longer finds: Old bug (src/retired.py:1)",
            "base": base,
            "split_fix": True,
            "split_from": "retired",
            "split_depth": 1,
            "split_files": ["src/retired.py"],
        },
        {"src/retired.py": "def old():\n    return 2\n"},
    )
    alive_item, _ = env.start(
        "review-findings-split-from-kept",
        "fix/review-findings-split-from-kept",
        ".factory/fixes/review-findings-split-from-kept.json",
        {
            "kind": "fix",
            "why": "Review findings split from kept: Live bug (src/kept.py:1)",
            "done_when": "A review no longer finds: Live bug (src/kept.py:1)",
            "base": base,
            "split_fix": True,
            "split_from": "kept",
            "split_depth": 1,
            "split_files": ["src/kept.py"],
        },
        {"src/kept.py": "def live():\n    return 2\n"},
    )

    # Remove only src/retired.py on main and push.
    (repo.path / "src/retired.py").unlink()
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "Remove retired module")
    repo.git("push", "-q", "origin", "main")

    env.reviews(CLEAN)
    closed_gone = env.close(gone_item)
    gone_close_out = closed_gone.stdout + closed_gone.stderr
    assert "All files cited by this split follow-up were removed on main" in gone_close_out
    assert f"forge fix drop {gone_item} --because" in gone_close_out

    worked_gone = repo.forge("work", gone_item)
    gone_work_out = worked_gone.stdout + worked_gone.stderr
    assert "All files cited by this split follow-up were removed on main" in gone_work_out
    assert f"forge fix drop {gone_item} --because" in gone_work_out

    env.reviews(CLEAN)
    closed_alive = env.close(alive_item)
    assert "All files cited by this split follow-up were removed on main" not in (
        closed_alive.stdout + closed_alive.stderr
    )
    worked_alive = repo.forge("work", alive_item)
    assert "All files cited by this split follow-up were removed on main" not in (
        worked_alive.stdout + worked_alive.stderr
    )
