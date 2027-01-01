"""Clean refusal when plan Done-when details numbering mismatches Done when items."""
from __future__ import annotations

import json
import os

import pytest

from test_story import DOC, ready, setup
from test_terminal_approval import terminal

pytestmark = pytest.mark.platform

STORY = "plan-details-mismatch-refusal"

DETAILS_MISMATCH = (
    "## For the builders\n\n"
    "### Done-when details\n\n"
    "1. Save the basket.\n"
    "3. Show the saved basket after sign-in.\n\n"
)
BAD_DOC = DOC.replace("## Tasks", DETAILS_MISMATCH + "## Tasks")
WANTED = [
    "plans/SHOP.md is malformed: its Done-when details have an entry 3, which is no Done-when item.",
    "Next: edit plans/SHOP.md, then run forge next",
]


@pytest.mark.skipif(os.name == "nt", reason="This terminal walkthrough uses a POSIX pseudo-terminal")
def test_1_read_and_approve_refuse_mismatched_details(repo, monkeypatch):
    """Rule: forge read and forge story approve refuse Done-when details mismatches without a traceback."""
    setup(repo)
    where = ready(repo, "SHOP")
    plan = where / "plans" / "SHOP.md"
    notes = where / "plans" / "SHOP.read.md"
    state_file = where / ".factory" / "stories" / "SHOP" / "story.json"
    before_state = json.loads(state_file.read_text(encoding="utf-8"))

    # Edit below ## For the builders so approval_hash stays equal to the waiting digest.
    plan.write_text(BAD_DOC, encoding="utf-8")

    # 1. forge story approve refuses cleanly with no ValueError traceback and leaves state unchanged.
    with monkeypatch.context() as human:
        for name in ("ANTIGRAVITY_CONVERSATION_ID", "CLAUDECODE", "CODEX_THREAD_ID", "FORGE_WORKER", "FORGE_RUNNER"):
            human.delenv(name, raising=False)
        with terminal(repo) as (process, read_until, _write):
            output = read_until(WANTED[0].encode())
            process.wait(timeout=20)
    assert process.returncode == 1, output
    assert WANTED[1] in output, output
    assert "Traceback" not in output and "ValueError" not in output, output
    assert json.loads(state_file.read_text(encoding="utf-8")) == before_state

    # 2. forge read at the normal pre-read check refuses cleanly with no traceback.
    read_normal = repo.forge("read", "SHOP")
    assert read_normal.returncode == 1, read_normal.stderr
    assert read_normal.stderr.splitlines()[-2:] == WANTED, read_normal.stderr
    assert "Traceback" not in read_normal.stderr and "ValueError" not in read_normal.stderr

    # 3. forge read at the cold-read round limit refuses cleanly with no traceback.
    bad_hash = repo.git("hash-object", "--", str(plan))
    notes.write_text(
        f"---\nround: 2\nread_bar: yes\npassed: no\nread_hash: {bad_hash}\n---\n\n"
        "## Round 2\n\n"
        "1. Missing case (Frequency: 2, Harm: 3, Cost: 1). Clarify empty basket handling.\n",
        encoding="utf-8",
    )
    read_limit = repo.forge("read", "SHOP")
    assert read_limit.returncode == 1, read_limit.stderr
    assert read_limit.stderr.splitlines()[-2:] == WANTED, read_limit.stderr
    assert "Traceback" not in read_limit.stderr and "ValueError" not in read_limit.stderr
