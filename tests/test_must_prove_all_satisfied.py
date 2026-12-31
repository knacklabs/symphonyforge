"""Merged tasks satisfy story must-prove-all notes for later parts."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from test_close import CLEAN, GREEN, approve_story, env
from test_story import worktree
from test_thinreview_record import RECORD_DOC
from test_worker import calls, install_claude

STORY = "FIX-STORY-MUST-PROVE-SATISFIED-BY-MERGED-PART"


def test_1_merged_must_prove_all_note_is_satisfied_for_later_parts(env):
    # Test audit:
    # 1. Contract: a must-prove-all note stays required until an earlier task of the same story
    #    actually proves it on the default branch (including squash-merged Proof lists with
    #    rendered close statuses); once proven there, later parts omit it from briefs, close,
    #    and forge-pr-check while part-specific and after-merge notes remain unchanged.
    # 2. Regression: later parts must repeat already-proven must-prove-all note lines, an
    #    unmerged branch or failed/skipped/unreachable/mismatched proof prematurely satisfies a
    #    note, or review.fingerprint drifts between close and forge-pr-check.
    # 3. Choice: new focused test; closest is
    #    tests/test_thinreview_record.py::test_1_accepted_notes_reach_only_their_assigned_builder,
    #    which runs npm install and checks --no-ff merge routing without squash-merge status lines,
    #    unmerged-branch gating, non-proving results, or mismatched check text.
    # 4. No production seam: exercises forge task start, work, close, and hook pr-check.
    log = install_claude(env.repo)
    config = env.repo.path / "forge.toml"
    config_lines = [line for line in config.read_text(encoding="utf-8").splitlines()
                    if line.partition("=")[0].strip() not in ("checks", "test", "test_place")]
    test_command = f'"{Path(sys.executable).as_posix()}" -m pytest -q -p no:cacheprovider tests/test_plan_note.py'
    config_lines.extend(['checks = ["forge-pr-check"]', 'test_place = "local"',
                         f"test = {json.dumps(test_command)}"])
    config.write_text("\n".join(config_lines) + "\n", encoding="utf-8")
    probe = env.repo.path / "tests/test_plan_note.py"
    probe.parent.mkdir(parents=True, exist_ok=True)
    probe.write_text(
        "from pathlib import Path\n\n"
        "def test_saved_basket_is_visible():\n"
        "    assert Path('basket.txt').read_text(encoding='utf-8') == 'saved basket\\n'\n\n"
        "def test_returning_shopper_can_see_saved_basket():\n"
        "    assert Path('page.txt').read_text(encoding='utf-8') == 'saved basket\\n'\n",
        encoding="utf-8",
    )
    env.repo.git("add", "forge.toml", "tests/test_plan_note.py")
    env.repo.git("commit", "-q", "-m", "Configure local plan note tests")
    env.repo.git("push", "-q", "origin", "main")

    approve_story(env.repo, RECORD_DOC, key="ALLDONE")
    story_branch = worktree(env.repo, "story/ALLDONE")
    notes = story_branch / "plans/ALLDONE.read.md"
    header, _, _ = notes.read_text(encoding="utf-8").partition("\n## Round 1")
    notes_text = (
        header + "\n\n## Owner decisions\n\n"
        "1. The basket must survive sign-out.\n"
        "   Disposition: keep - must prove all: observe the saved basket after signing out\n\n"
        "2. The returning shopper page must show the basket.\n"
        "   Disposition: keep - must prove B: check the returning shopper page\n\n"
        "3. The saved basket needs a post-merge check.\n"
        "   Disposition: keep - must prove after merge B (owner A Person): observe the saved basket after merge\n\n"
        "## Round 1\n\nNo findings.\n"
    )
    env.commit(story_branch, "plans/ALLDONE.read.md", notes_text, "Record plan notes")
    env.repo.git("merge", "-q", "--ff-only", "story/ALLDONE")
    env.repo.git("push", "-q", "origin", "main")
    base_before_merge = env.repo.git("rev-parse", "main")

    def pr_check(branch_path: Path, base: str, branch_name: str) -> subprocess.CompletedProcess[str]:
        head = env.repo.git("rev-parse", "HEAD", cwd=branch_path)
        checkout = env.tmp / "ci-all-done-base"
        shutil.rmtree(checkout, ignore_errors=True)
        env.repo.git("worktree", "add", "--detach", "-q", str(checkout), base)
        try:
            ci_cfg = (checkout / "forge.toml").read_text(encoding="utf-8").replace(
                'checks = ["forge-pr-check"]', 'checks = ["build", "forge-pr-check"]'
            ).replace('test_place = "local"', 'test_place = "ci"')
            (checkout / "forge.toml").write_text(ci_cfg, encoding="utf-8")
            return env.repo.forge("hook", "pr-check", "--base", base, "--head", head,
                                  "--branch", branch_name, cwd=checkout)
        finally:
            env.repo.git("worktree", "remove", "--force", str(checkout))

    # Start A and prove note 1 on an unmerged branch: B must still owe note 1.
    assert env.repo.forge("task", "start", "ALLDONE/A").returncode == 0
    a_worktree = worktree(env.repo, "task/ALLDONE-A")
    env.commit(a_worktree, "basket.txt", "saved basket\n",
               "Save the basket\n\nProof list:\n"
               "- 1: `tests/test_plan_note.py::test_saved_basket_is_visible`\n"
               "- note 1: `tests/test_plan_note.py::test_saved_basket_is_visible`\n")

    assert env.repo.forge("task", "start", "ALLDONE/B").returncode == 0
    assert env.repo.forge("work", "ALLDONE/B").returncode == 0
    brief_unmerged = calls(log)[-1]["brief"]
    assert "Plan read note 1: The basket must survive sign-out." in brief_unmerged
    assert "Plan read note 2: The returning shopper page must show the basket." in brief_unmerged
    assert "Plan read note 3: The saved basket needs a post-merge check." in brief_unmerged

    b_worktree = worktree(env.repo, "task/ALLDONE-B")
    env.commit(b_worktree, "page.txt", "saved basket\n",
               "Show the basket\n\nProof list:\n"
               "- 2: `tests/test_plan_note.py::test_returning_shopper_can_see_saved_basket`\n")
    refused_ci = pr_check(b_worktree, base_before_merge, "task/ALLDONE-B")
    assert refused_ci.returncode == 1
    assert "Plan read note 1 has no proof line in the Proof list." in refused_ci.stdout + refused_ci.stderr
    assert "Plan read note 2 has no proof line in the Proof list." in refused_ci.stdout + refused_ci.stderr

    refused_local = env.close("ALLDONE/B", "--no-review", "--by", "A Person", "--reason",
                              "Verify pre-merge note requirement")
    assert refused_local.returncode == 1
    assert "note 1" in refused_local.stdout + refused_local.stderr

    # Squash-merge A with non-proving results first: note 1 must still be owed.
    def squash_a(proof_body: str, note_override: str | None = None) -> None:
        env.repo.git("reset", "--hard", base_before_merge)
        if note_override is not None:
            env.commit(env.repo.path, "plans/ALLDONE.read.md", note_override, "Older note wording")
        env.repo.git("merge", "--squash", "-q", "task/ALLDONE-A")
        if note_override is not None:
            (env.repo.path / "plans/ALLDONE.read.md").write_text(note_override, encoding="utf-8")
            env.repo.git("add", "plans/ALLDONE.read.md")
        env.repo.git("commit", "-q", "-m", "Squash ALLDONE/A", "-m",
                     f"Proof list:\n{proof_body}\n\nForge-merged: ALLDONE/A")
        if note_override is not None:
            env.commit(env.repo.path, "plans/ALLDONE.read.md", notes_text, "Current note wording")
        env.repo.git("push", "-q", "--force", "origin", "main")

    for bad_line in (
        "- note 1: check: not reachable in this part - checked later by B",
        "- note 1: `tests/test_plan_note.py::test_saved_basket_is_visible (failed in close's run)`",
        "- note 1: `tests/test_plan_note.py::test_saved_basket_is_visible (skipped in close's run)`",
        "- note 1: not run (close ran no tests for this change)",
    ):
        squash_a("- 1: `tests/test_plan_note.py::test_saved_basket_is_visible (passed in close's run)`\n"
                 + bad_line)
        bad_ci = pr_check(b_worktree, env.repo.git("rev-parse", "main"), "task/ALLDONE-B")
        assert bad_ci.returncode == 1, bad_line
        assert "Plan read note 1 has no proof line in the Proof list." in bad_ci.stdout + bad_ci.stderr, bad_line

    # A reused note number with different check text must not satisfy the current note.
    old_notes = notes_text.replace(
        "must prove all: observe the saved basket after signing out",
        "must prove all: check a completely different basket rule",
    )
    squash_a("- 1: `tests/test_plan_note.py::test_saved_basket_is_visible (passed in close's run)`\n"
             "- note 1: `tests/test_plan_note.py::test_saved_basket_is_visible (passed in close's run)`",
             note_override=old_notes)
    mismatch_ci = pr_check(b_worktree, env.repo.git("rev-parse", "main"), "task/ALLDONE-B")
    assert mismatch_ci.returncode == 1
    assert "Plan read note 1 has no proof line in the Proof list." in mismatch_ci.stdout + mismatch_ci.stderr

    # Squash-merge A with real passing proof on origin/main: note 1 is now satisfied for B.
    squash_a("- 1: `tests/test_plan_note.py::test_saved_basket_is_visible (in the branch; close's test run gives its result)`\n"
             "- note 1: `tests/test_plan_note.py::test_saved_basket_is_visible (passed in close's run)`")
    merged_main = env.repo.git("rev-parse", "main")
    env.repo.git("merge", "-q", "--no-edit", "origin/main", cwd=b_worktree)

    assert env.repo.forge("work", "ALLDONE/B").returncode == 0
    brief_after = calls(log)[-1]["brief"]
    assert "Plan read note 1: The basket must survive sign-out." not in brief_after
    assert "Plan read note 2: The returning shopper page must show the basket." in brief_after
    assert "Plan read note 3: The saved basket needs a post-merge check." in brief_after

    # Part-specific note 2 is still required even though note 1 is satisfied.
    still_missing_note2 = pr_check(b_worktree, merged_main, "task/ALLDONE-B")
    assert still_missing_note2.returncode == 1
    output_missing_note2 = still_missing_note2.stdout + still_missing_note2.stderr
    assert "Plan read note 1" not in output_missing_note2
    assert "Plan read note 2 has no proof line in the Proof list." in output_missing_note2

    # Add note 2 only (no note 1): close and forge-pr-check both pass cleanly.
    env.repo.git("commit", "--allow-empty", "-q", "-m", "Prove note 2 only", "-m",
                 "Proof list:\n"
                 "- 2: `tests/test_plan_note.py::test_returning_shopper_can_see_saved_basket`\n"
                 "- note 2: `tests/test_plan_note.py::test_returning_shopper_can_see_saved_basket`\n",
                 cwd=b_worktree)
    env.reviews(CLEAN)
    env.checks(GREEN)
    closed_b = env.close("ALLDONE/B")
    assert closed_b.returncode == 0, closed_b.stdout + closed_b.stderr
    passed_ci = pr_check(b_worktree, merged_main, "task/ALLDONE-B")
    assert passed_ci.returncode == 0, passed_ci.stdout + passed_ci.stderr
    assert "forge-pr-check passed" in passed_ci.stdout + passed_ci.stderr
