"""Antigravity ask_question --resolve accepts (Recommended) tags and dash explanations.

Test-audit:
1. Protects the contract that Antigravity ask_question resolve verification strips an optional
   leading or trailing (Recommended) tag (case-insensitive) and an optional trailing explanation
   after an em-dash/en-dash (with or without surrounding spaces) or a spaced ASCII hyphen (" - ")
   when matching canonical owner choices, while still rejecting unrelated choices, free-text answers
   not matching an offered option (without leaking free-text answers into diagnostics), unspaced
   ASCII hyphens, empty trailing explanations, multi-select questions, and duplicate options that
   collapse to the same canonical choice.
2. Regressions: requiring the bare exact option string on Antigravity resolve taps (breaking real
   chats where agents follow Antigravity's "(Recommended)" instruction), rejecting unspaced em-dash
   explanations like "(Recommended) Accept—already done", leaking owner free text into diagnostics,
   allowing free-text "Other" answers like "Accept — only if we drop tests" to bypass option
   matching, or collapsing duplicate options silently.
3. Closest existing tests: test_agy_multitool_resolve_diag_prompt.py and test_ask_tool.py. Neither
   covers (Recommended) prefixes/suffixes, dash explanations, or duplicate canonical option
   collapsing in Antigravity resolve verification.
4. Drives the real Antigravity PreInvocation hook and real forge close --resolve CLI commands with
   no production test seams or private exchange JSON assertions.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from test_agy_chat_approval import _event
from test_close import STORY_DOC, env  # noqa: F401 -- pytest fixture
from test_land import land  # noqa: F401 -- pytest fixture
from test_resolve_prompt_exact_title_match import _prompt_from, _set_agy
from test_story import hook

pytestmark = pytest.mark.platform
STORY = "accept-recommended-prefix-and-descriptio"


def _agy_answer_row(choice: str) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "type": "GENERIC",
        "source": "MODEL",
        "status": "DONE",
        "content": (
            f"Created At: {(now - timedelta(seconds=2)).isoformat()}\n"
            f"Completed At: {now.isoformat()}\n"
            f"A1: {choice}"
        ),
    }


def _setup_task_stop(land, tmp_path, monkeypatch, conv: str):
    item, tree = land.start_approved_task(STORY_DOC)
    state_path = tree / ".factory/stories/SHOP/tasks/T1.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["stop"] = {
        "round": 2,
        "at": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
        "wait_id": f"stop-{conv}",
    }
    state["review"] = {
        "status": "findings",
        "findings": [{
            "title": "Edge case",
            "priority": "P1",
            "file": "app.py",
            "line": 1,
            "body": "Gain 4, Work 1, Harm 4\nCase: normal use - Example.",
        }],
        "dismissals": [],
    }
    state_path.write_text(json.dumps(state), encoding="utf-8")
    land.repo.git("add", "--", str(state_path.relative_to(tree)), cwd=tree)
    land.repo.git("commit", "-q", "--no-verify", "-m", "Seed task stop for test", cwd=tree)

    _set_agy(monkeypatch, conv)
    home = tmp_path / f"home-{conv}"
    log = home / f".gemini/antigravity-cli/brain/{conv}/.system_generated/logs/transcript_full.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    landed = land.repo.forge("land", item, cwd=land.repo.path)
    assert landed.returncode == 3, landed.stdout + landed.stderr
    prompt = _prompt_from(landed.stderr)
    return item, tree, state_path, log, prompt


def _send_ask(repo, log, conv: str, tree: Path, index: int, prompt: str,
              options: list[str], answer: str, *, is_multi_select: bool = False) -> None:
    planner = {
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "content": "",
        "tool_calls": [{
            "name": "ask_question",
            "args": {
                "questions": [{
                    "question": prompt,
                    "options": options,
                    "is_multi_select": is_multi_select,
                }],
            },
        }],
    }
    ev = _event(repo, log, index, "resolve", planner, _agy_answer_row(answer))
    ev["conversationId"] = conv
    ev["rootConversationId"] = conv
    ev["cwd"] = tree.as_posix()
    res = hook(repo, ev)
    assert res.returncode == 0, res.stderr


def _common_forge_dir(repo, tree: Path) -> Path:
    common = Path(repo.git("rev-parse", "--git-common-dir", cwd=tree))
    if not common.is_absolute():
        common = tree / common
    return common / "forge"


def _reset_stop(repo, tree: Path, state_path: Path) -> None:
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["stop"].pop("choice", None)
    state["stop"].pop("by", None)
    state["stop"].pop("reason", None)
    state["stop"].pop("follow_up_task", None)
    state["status"] = "fixing"
    state["review"]["status"] = "findings"
    state["review"]["dismissals"] = []
    for finding in state["review"]["findings"]:
        finding.pop("follow_up", None)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    repo.git("add", "--", str(state_path.relative_to(tree)), cwd=tree)
    repo.git("commit", "-q", "--no-verify", "-m", "Reset stop for test", cwd=tree)


def test_1_recommended_prefix_and_dash_explanation_verify_resolve(land, tmp_path, monkeypatch):
    conv = "conv-rec-accept"
    item, tree, state_path, log, prompt = _setup_task_stop(land, tmp_path, monkeypatch, conv)
    forge_dir = _common_forge_dir(land.repo, tree)

    cases = [
        (
            ["(Recommended) Accept", "One more round", "Split"],
            "(Recommended) Accept",
            "accept",
        ),
        (
            ["(Recommended) Accept — workflow is already exact", "One more round", "Split"],
            "(Recommended) Accept — workflow is already exact",
            "accept",
        ),
        (
            ["(Recommended) Accept—already done", "One more round", "Split"],
            "(Recommended) Accept—already done",
            "accept",
        ),
        (
            ["(recommended)  One more round - fix the last edge case", "Split", "Accept"],
            "(recommended)  One more round - fix the last edge case",
            "more",
        ),
        (
            ["Split (Recommended)", "One more round", "Accept"],
            "Split (Recommended)",
            "split",
        ),
        (
            ["(Recommended) Split–break into two PRs", "One more round - retry", "Accept (recommended) — done"],
            "(Recommended) Split–break into two PRs",
            "split",
        ),
        (
            ["(Recommended) Accept (Recommended) — already verified", "One more round", "Split"],
            "(Recommended) Accept (Recommended) — already verified",
            "accept",
        ),
    ]

    for idx, (options, answer, expected_choice) in enumerate(cases):
        if idx:
            _reset_stop(land.repo, tree, state_path)
        _send_ask(land.repo, log, conv, tree, idx * 10, prompt, options, answer)
        assert not (forge_dir / "agy-approval-diag.txt").exists()

        wrong_choice = "more" if expected_choice != "more" else "accept"
        mismatch = land.close(item, "--resolve", wrong_choice, "--reason", "Wrong choice", verify=False)
        assert mismatch.returncode == 1
        assert f"not '{wrong_choice}'" in mismatch.stderr
        assert json.loads(state_path.read_text(encoding="utf-8"))["stop"].get("choice") is None

        resolved = land.close(item, "--resolve", expected_choice, "--reason", "Owner choice", verify=False)
        assert resolved.returncode == 0, resolved.stderr
        assert json.loads(state_path.read_text(encoding="utf-8"))["stop"]["choice"] == expected_choice


def test_2_unrelated_answers_and_duplicate_canonical_options_refused(land, tmp_path, monkeypatch):
    conv = "conv-rec-refuse"
    item, tree, state_path, log, prompt = _setup_task_stop(land, tmp_path, monkeypatch, conv)
    forge_dir = _common_forge_dir(land.repo, tree)
    diag = forge_dir / "agy-approval-diag.txt"

    cases = [
        # Unrelated option label even with (Recommended) prefix.
        (
            ["(Recommended) Skip it", "One more round", "Accept"],
            "(Recommended) Skip it",
            False,
            "no fresh, unconsumed owner answer matches this stop",
            None,
        ),
        # Free-text answer without dash separator does not match and must not leak into diagnostics.
        (
            ["(Recommended) Accept — workflow is already exact", "One more round", "Split"],
            "Accept with private note",
            False,
            "ask_question answer does not match any offered option",
            "private note",
        ),
        # Free-text answer WITH dash separator must still match an offered option verbatim and not leak.
        (
            ["(Recommended) Accept — workflow is already exact", "One more round", "Split"],
            "Accept — only if we drop tests",
            False,
            "ask_question answer does not match any offered option",
            "only if we drop tests",
        ),
        # Duplicate options collapsing to the same canonical choice are refused as ambiguous.
        (
            ["(Recommended) Accept — first", "Accept — second", "One more round"],
            "(Recommended) Accept — first",
            False,
            "duplicate choices mapping to the same canonical option",
            None,
        ),
        # Multi-select decorated resolve question is still refused.
        (
            ["(Recommended) Accept — workflow is already exact", "One more round", "Split"],
            "(Recommended) Accept — workflow is already exact",
            True,
            "must be single-select",
            None,
        ),
        # Unspaced ASCII hyphenated words are NOT stripped to canonical choices.
        (
            ["Accept-now", "One-more-round", "Split"],
            "Accept-now",
            False,
            "no fresh, unconsumed owner answer matches this stop",
            None,
        ),
        # Trailing dash with no explanation text is NOT stripped to a canonical choice.
        (
            ["Accept — ", "One more round", "Split"],
            "Accept — ",
            False,
            "no fresh, unconsumed owner answer matches this stop",
            None,
        ),
    ]

    for idx, (options, answer, is_multi, expected_reason, leaked_secret) in enumerate(cases):
        _send_ask(land.repo, log, conv, tree, idx * 10, prompt, options, answer, is_multi_select=is_multi)
        refused = land.close(item, "--resolve", "accept", "--reason", "Should fail", verify=False)
        assert refused.returncode == 1, (options, answer, refused.stdout, refused.stderr)
        assert expected_reason in refused.stderr, (expected_reason, refused.stderr)
        if leaked_secret is not None:
            assert leaked_secret not in refused.stderr
            assert leaked_secret not in diag.read_text(encoding="utf-8")
        assert json.loads(state_path.read_text(encoding="utf-8"))["stop"].get("choice") is None
