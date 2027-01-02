"""A story plan whose Done-when details don't match its Done when items is refused cleanly
by both `forge read` (including early-return paths) and approval (`forge story approve`
and `forge hook approval`) with no Python traceback.
"""
from __future__ import annotations

import os

import pytest

from test_story import DOC, claude_plan, hook, new_story, ready, setup
from test_terminal_approval import terminal

STORY = "FIX-PLAN-DETAILS-MISMATCH"

VALID = DOC.replace(
    "## Tasks",
    "## For the builders\n\n### Done-when details\n\n"
    "1. Baskets persist across sign-out.\n"
    "2. The saved timestamp displays on the basket page.\n\n## Tasks",
)
TOP = VALID.split("## For the builders")[0]

BAD_DETAILS = {
    "extra": (
        VALID.replace(
            "2. The saved timestamp displays on the basket page.",
            "2. The saved timestamp displays on the basket page.\n"
            "3. Extra detail with no matching Done-when item.",
        ),
        "its Done-when details have an entry 3, which is no Done-when item",
    ),
    "duplicate": (
        VALID.replace(
            "2. The saved timestamp displays on the basket page.",
            "1. Duplicate detail reusing item 1.",
        ),
        "its Done-when details use the number 1 twice",
    ),
}


def _assert_clean_bad_doc(output: str, problem: str) -> None:
    assert "Traceback" not in output, output
    assert "ValueError" not in output, output
    assert f"plans/SHOP.md is malformed: {problem}." in output, output
    assert "Next: edit plans/SHOP.md, then run forge next" in output, output


@pytest.mark.parametrize("case", ["legacy-passed", "at-limit"])
def test_1_read_refuses_mismatched_done_when_details_before_early_exits(repo, case):
    setup(repo)
    shop = new_story(repo, "SHOP")
    bad_doc, problem = BAD_DETAILS["extra"]
    plan = shop / "plans" / "SHOP.md"
    plan.write_text(bad_doc, encoding="utf-8")
    doc_hash = repo.git("hash-object", "--", "plans/SHOP.md", cwd=shop)
    if case == "legacy-passed":
        notes = (
            f"---\nreader: claude (opus)\nread_hash: {doc_hash}\nround: 1\npassed: no\n---\n\n"
            "## Round 1\n\n1. Advisory wording note.\n   Gain 2, Work 1, Harm 1\n"
            "   Disposition: keep - minor wording\n"
        )
    else:
        notes = (
            f"---\nreader: claude (opus)\nread_hash: {doc_hash}\nround: 2\n"
            "passed: no\nread_bar: narrow\n---\n\n"
            "## Round 1\n\n1. Unresolved detail mismatch.\n   Gain 5, Work 1, Harm 4\n"
            "   Disposition: keep - will check\n\n"
            "## Round 2\n\n2. Still open note.\n   Gain 5, Work 1, Harm 4\n"
        )
    (shop / "plans" / "SHOP.read.md").write_text(notes, encoding="utf-8")
    read = repo.forge("read", "SHOP")
    assert read.returncode == 1, read.stdout + read.stderr
    _assert_clean_bad_doc(read.stdout + read.stderr, problem)


@pytest.mark.platform
@pytest.mark.skipif(os.name == "nt", reason="This terminal walkthrough uses a POSIX pseudo-terminal")
@pytest.mark.parametrize("variant", ["extra", "duplicate"])
def test_2_approval_refuses_mismatched_done_when_details_without_traceback(repo, monkeypatch, claude_payload, variant):
    setup(repo)
    shop = ready(repo, "SHOP")
    bad_doc, problem = BAD_DETAILS[variant]
    plan = shop / "plans" / "SHOP.md"
    plan.write_text(VALID, encoding="utf-8")
    read = repo.forge("read", "SHOP")
    assert read.returncode == 0, read.stdout + read.stderr
    # Edit only below `## For the builders` so the plan remains eligible by section hash.
    plan.write_text(bad_doc, encoding="utf-8")
    head = repo.git("rev-parse", "story/SHOP")

    refused_hook = hook(repo, claude_plan(claude_payload, TOP))
    assert refused_hook.returncode == 1, refused_hook.stdout + refused_hook.stderr
    _assert_clean_bad_doc(refused_hook.stdout + refused_hook.stderr, problem)
    assert repo.git("rev-parse", "story/SHOP") == head

    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    with terminal(repo) as (process, read_until, _):
        shown = read_until(b"edit plans/SHOP.md, then run forge next")
        code = process.wait(timeout=20)
    assert code == 1, shown
    _assert_clean_bad_doc(shown, problem)
    assert repo.git("rev-parse", "story/SHOP") == head
