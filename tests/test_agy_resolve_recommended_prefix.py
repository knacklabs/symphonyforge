"""Antigravity ask_question --resolve accepts (Recommended) tags and dash explanations.

Test-audit:
1. Protects the contract that Antigravity ask_question resolve verification strips an optional
   leading or trailing (Recommended) tag (case-insensitive) and an optional trailing explanation
   after a spaced dash/en-dash/em-dash (" - ", " – ", " — ") when matching canonical owner choices,
   while still rejecting unrelated choices, free-text answers not matching an offered option,
   hyphenated words without surrounding spaces, multi-select questions, and duplicate options that
   collapse to the same canonical choice.
2. Regressions: requiring the bare exact option string on Antigravity resolve taps (breaking real
   chats where agents follow Antigravity's "(Recommended)" instruction), allowing free-text "Other"
   answers like "Accept — only if we drop tests" to bypass option matching, collapsing duplicate
   options silently, or hiding diagnostic reasons on refused resolve exchanges.
3. Closest existing tests: test_agy_multitool_resolve_diag_prompt.py and test_ask_tool.py. Neither
   covers (Recommended) prefixes/suffixes, spaced dash explanations, or duplicate canonical option
   collapsing in Antigravity resolve verification.
4. Drives the real Antigravity PreInvocation hook and real forge close --resolve CLI commands with
   no production test seams.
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
    store = forge_dir / "resolve-exchanges"

    cases = [
        (
            ["(Recommended) Accept", "One more round", "Split"],
            "(Recommended) Accept",
            "accept",
            "Accept",
        ),
        (
            ["(Recommended) Accept — workflow is already exact", "One more round", "Split"],
            "(Recommended) Accept — workflow is already exact",
            "accept",
            "Accept",
        ),
        (
            ["(recommended)  One more round - fix the last edge case", "Split", "Accept"],
            "(recommended)  One more round - fix the last edge case",
            "more",
            "One more round",
        ),
        (
            ["Split (Recommended)", "One more round", "Accept"],
            "Split (Recommended)",
            "split",
            "Split",
        ),
        (
            ["(Recommended) Split – break into two PRs", "One more round - retry", "Accept (recommended) — done"],
            "(Recommended) Split – break into two PRs",
            "split",
            "Split",
        ),
        (
            ["(Recommended) Accept (Recommended) — already verified", "One more round", "Split"],
            "(Recommended) Accept (Recommended) — already verified",
            "accept",
            "Accept",
        ),
    ]

    for idx, (options, answer, expected_choice, expected_canonical) in enumerate(cases):
        if idx:
            _reset_stop(land.repo, tree, state_path)
        _send_ask(land.repo, log, conv, tree, idx * 10, prompt, options, answer)
        assert not (forge_dir / "agy-approval-diag.txt").exists()

        unconsumed = [
            json.loads(p.read_text(encoding="utf-8"))
            for p in store.glob("*.json")
            if not json.loads(p.read_text(encoding="utf-8")).get("consumed")
        ]
        assert len(unconsumed) == 1
        assert unconsumed[0]["answer"] == expected_canonical
        assert sorted(unconsumed[0]["options"]) == sorted(["One more round", "Split", "Accept"])

        resolved = land.close(item, "--resolve", expected_choice, "--reason", "Owner choice", verify=False)
        assert resolved.returncode == 0, resolved.stderr
        assert json.loads(state_path.read_text(encoding="utf-8"))["stop"]["choice"] == expected_choice


def test_2_unrelated_answers_and_duplicate_canonical_options_refused(land, tmp_path, monkeypatch):
    conv = "conv-rec-refuse"
    item, tree, state_path, log, prompt = _setup_task_stop(land, tmp_path, monkeypatch, conv)
    forge_dir = _common_forge_dir(land.repo, tree)
    store = forge_dir / "resolve-exchanges"

    cases = [
        # Unrelated option label even with (Recommended) prefix.
        (
            ["(Recommended) Skip it", "One more round", "Accept"],
            "(Recommended) Skip it",
            False,
            "no fresh, unconsumed owner answer matches this stop",
        ),
        # Free-text answer without dash separator does not match any offered option.
        (
            ["(Recommended) Accept — workflow is already exact", "One more round", "Split"],
            "Accept with changes",
            False,
            "does not match any offered option",
        ),
        # Free-text answer WITH dash separator must still match an offered option verbatim.
        (
            ["(Recommended) Accept — workflow is already exact", "One more round", "Split"],
            "Accept — only if we drop tests",
            False,
            "does not match any offered option",
        ),
        # Duplicate options collapsing to the same canonical choice are refused as ambiguous.
        (
            ["(Recommended) Accept — first", "Accept — second", "One more round"],
            "(Recommended) Accept — first",
            False,
            "duplicate choices mapping to the same canonical option",
        ),
        # Multi-select decorated resolve question is still refused.
        (
            ["(Recommended) Accept — workflow is already exact", "One more round", "Split"],
            "(Recommended) Accept — workflow is already exact",
            True,
            "must be single-select",
        ),
        # Hyphenated words without surrounding spaces are NOT stripped to canonical choices.
        (
            ["Accept-now", "One-more-round", "Split"],
            "Accept-now",
            False,
            "no fresh, unconsumed owner answer matches this stop",
        ),
        # Trailing dash with no explanation text is NOT stripped to a canonical choice.
        (
            ["Accept — ", "One more round", "Split"],
            "Accept — ",
            False,
            "no fresh, unconsumed owner answer matches this stop",
        ),
        # Em-dash without surrounding spaces is NOT stripped.
        (
            ["(Recommended) Accept—already done", "One more round", "Split"],
            "(Recommended) Accept—already done",
            False,
            "no fresh, unconsumed owner answer matches this stop",
        ),
    ]

    for idx, (options, answer, is_multi, expected_reason) in enumerate(cases):
        _send_ask(land.repo, log, conv, tree, idx * 10, prompt, options, answer, is_multi_select=is_multi)
        assert not (store.is_dir() and list(store.glob("*.json"))), (options, answer)
        refused = land.close(item, "--resolve", "accept", "--reason", "Should fail", verify=False)
        assert refused.returncode == 1, (options, answer, refused.stdout, refused.stderr)
        assert expected_reason in refused.stderr, (expected_reason, refused.stderr)
        assert json.loads(state_path.read_text(encoding="utf-8"))["stop"].get("choice") is None

    # A tampered raw exchange record whose answer is not in its offered options is also refused.
    store.mkdir(parents=True, exist_ok=True)
    (store / "tampered.json").write_text(json.dumps({
        "runtime": "antigravity",
        "source": "tool",
        "session": conv,
        "item": item,
        "at": datetime.now(timezone.utc).isoformat(),
        "consumed": False,
        "tool": "ask_question",
        "id": "",
        "question": prompt,
        "options": ["(Recommended) Accept — workflow is already exact", "One more round", "Split"],
        "answer": "Accept — tampered",
    }), encoding="utf-8")
    tampered = land.close(item, "--resolve", "accept", "--reason", "Should fail", verify=False)
    assert tampered.returncode == 1
    assert json.loads(state_path.read_text(encoding="utf-8"))["stop"].get("choice") is None
