"""Multi-tool Antigravity ask_question matching, --resolve diagnostic surfacing, and unified stop prompts.

Test-audit:
1. Protects three contracts: (a) Antigravity PreInvocation accepts multi-tool turns containing one
   ask_question by matching call["id"] == result["tool_call_id"] or positional order (with GENERIC
   and A1:... verification when IDs are None) while rejecting malformed/ambiguous multi-tool turns;
   (b) forge close --resolve surfaces the last .git/forge/agy-approval-diag.txt reason when no
   exchange matches under Antigravity; and (c) forge land and forge close --resolve emit the exact
   same stop prompt string for tasks and standalone fixes and instruct calling ask_question in its own turn.
2. Regressions: slicing only steps[-2:] or requiring len(tool_calls) == 1 in agy_approval, hiding
   agy-approval-diag.txt on --resolve refusal, or formatting task stop prompts as "Story: Task" in
   close --resolve while land/next print "Task (part of Story)".
3. Closest existing tests: test_agy_approval.py, test_ask_tool.py, and
   test_resolve_prompt_exact_title_match.py. None tests multi-tool Antigravity ask_question turns,
   surfacing agy-approval-diag.txt from forge close --resolve, or task prompt parity between
   forge land and forge close --resolve.
4. Drives real forge CLI commands and the real Antigravity PreInvocation hook with no test seams.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from test_agy_approval import _system_message
from test_agy_chat_approval import _answer, _chat, _event, _message, _question, _silent
from test_close import STORY_DOC, env  # noqa: F401 -- pytest fixture
from test_land import ITEM as FIX_ITEM, _fix, land  # noqa: F401 -- pytest fixture
from test_resolve_prompt_exact_title_match import _prompt_from, _set_agy
from test_story import hook

STORY = "fix-agy-multitool-resolve-diag-prompt"

TASK_STORY_DOC = (
    STORY_DOC
    .replace("# Shoppers can save a basket", "# Callbacks remember the chat, and a call can go on in WhatsApp")
    .replace("| T1 | Save a basket |", "| T1 | Send the open question after the call |")
    .replace("`app.py`", "`calls.py`")
)
EXPECTED_TASK_PROMPT = (
    "How should Forge handle Send the open question after the call "
    "(part of Callbacks remember the chat, and a call can go on in WhatsApp)?"
)
FIX_WHY = "Fix rounding. Keep cents on every checkout total"
EXPECTED_FIX_PROMPT = (
    "How should Forge handle Fix rounding: keep cents on every checkout total?"
)


def _tool_result(step_type: str, content: str, *, tool_call_id: str | None = None) -> dict:
    row = {"type": step_type, "source": "MODEL", "status": "DONE", "content": content}
    if tool_call_id is not None:
        row["tool_call_id"] = tool_call_id
    return row


def _agy_answer_row(choice: str, *, tool_call_id: str | None = None) -> dict:
    now = datetime.now(timezone.utc)
    row = {
        "type": "GENERIC",
        "source": "MODEL",
        "status": "DONE",
        "content": (
            f"Created At: {(now - timedelta(seconds=2)).isoformat()}\n"
            f"Completed At: {now.isoformat()}\n"
            f"A1: {choice}"
        ),
    }
    if tool_call_id is not None:
        row["tool_call_id"] = tool_call_id
    return row


def test_1_multitool_antigravity_turn_matches_ask_question_by_id_or_position(repo, monkeypatch, tmp_path):
    story, _, log = _chat(repo, monkeypatch, tmp_path)
    diag = repo.path / ".git/forge/agy-approval-diag.txt"
    store = repo.path / ".git/forge/resolve-exchanges"

    # Negative controls: wrong result count, multiple ask_question calls, non-GENERIC positional
    # result, missing A1: prefix, mismatched tool_call_id, and duplicate planner call IDs all fail
    # with unchanged state.
    ask_call = {"name": "ask_question", "args": {"questions": [
        {"question": "How should Forge handle Save a basket?",
         "options": ["One more round", "Split", "Accept"], "is_multi_select": False},
    ]}}
    run_call = {"name": "run_command", "args": {"CommandLine": "forge next"}}
    bad_turns = [
        # 2 calls, only 1 result.
        (
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "",
             "tool_calls": [run_call, ask_call]},
            [_agy_answer_row("Accept")],
            "result count does not match",
        ),
        # 2 ask_question calls in one turn.
        (
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "",
             "tool_calls": [ask_call, ask_call]},
            [_agy_answer_row("Accept"), _agy_answer_row("Split")],
            "multiple ask_question calls",
        ),
        # Positional match when IDs are None, but result at ask_index is not GENERIC.
        (
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "",
             "tool_calls": [run_call, ask_call]},
            [_tool_result("RUN_COMMAND", "ok"), _tool_result("VIEW_FILE", "A1: Accept")],
            "not a planner response and tool result",
        ),
        # Positional match when IDs are None, GENERIC result lacks A1: answer line.
        (
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "",
             "tool_calls": [run_call, ask_call]},
            [_tool_result("RUN_COMMAND", "ok"), _tool_result("GENERIC", "plain text without prefix")],
            "answer format is invalid",
        ),
        # Present call["id"] does not match any tool_call_id.
        (
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "",
             "tool_calls": [{**run_call, "id": "call-1"}, {**ask_call, "id": "call-2"}]},
            [_tool_result("RUN_COMMAND", "ok", tool_call_id="call-1"),
             _agy_answer_row("Accept", tool_call_id="call-other")],
            "tool_call_id mismatch",
        ),
        # Two planner calls share the question's ID while only one GENERIC result carries it.
        (
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "",
             "tool_calls": [{**run_call, "id": "call-dup"}, {**ask_call, "id": "call-dup"}]},
            [_tool_result("RUN_COMMAND", "ok"),
             _agy_answer_row("Accept", tool_call_id="call-dup")],
            "tool_call_id mismatch",
        ),
    ]
    for offset, (planner, results, expected_diag) in enumerate(bad_turns):
        ev = _event(repo, log, offset * 5, "review", planner, *results)
        _silent(repo, ev)
        assert expected_diag in diag.read_text("utf-8"), (expected_diag, diag.read_text("utf-8"))
    assert not (store.is_dir() and list(store.glob("*.json")))
    assert "is waiting for approval" in repo.forge("next").stdout

    # Positional match (IDs None) in a 3-tool turn with an intervening SYSTEM_MESSAGE records the
    # resolve exchange cleanly and clears the diagnostic file.
    read_call = {"name": "read_file", "args": {"Path": "README.md"}}
    pos_planner = {
        "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "",
        "tool_calls": [run_call, ask_call, read_call],
    }
    pos_ev = _event(
        repo, log, 30, "resolve",
        pos_planner,
        _tool_result("RUN_COMMAND", "ok"),
        _system_message("Background check completed."),
        _agy_answer_row("Accept"),
        _tool_result("VIEW_FILE", "contents"),
    )
    _silent(repo, pos_ev)
    assert not diag.exists()
    recorded = [json.loads(p.read_text("utf-8")) for p in store.glob("*.json")]
    assert len(recorded) == 1
    assert recorded[0]["runtime"] == "antigravity"
    assert recorded[0]["question"] == "How should Forge handle Save a basket?"
    assert recorded[0]["answer"] == "Accept"

    # ID-matched multi-tool plan approval (results out of positional order) records story approval.
    approval_q = _question()
    approval_q["tool_calls"] = [
        {**run_call, "id": "call-run"},
        {**approval_q["tool_calls"][0], "id": "call-ask"},
    ]
    id_ev = _event(
        repo, log, 40, "approve",
        approval_q,
        dict(_answer("Approve plan"), tool_call_id="call-ask"),
        _tool_result("RUN_COMMAND", "ok", tool_call_id="call-run"),
    )
    assert "Recorded the approval of Shoppers can save a basket." in _message(repo, id_ev)
    assert not diag.exists()
    assert "Next: forge task start SHOP/SAVE" in repo.forge("next").stdout


def test_2_resolve_surfaces_agy_diag_and_unifies_task_stop_prompt(land, tmp_path, monkeypatch):
    item, tree = land.start_approved_task(TASK_STORY_DOC)
    state_path = tree / ".factory/stories/SHOP/tasks/T1.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["stop"] = {"round": 2, "at": "2026-10-01T11:00:00+00:00", "wait_id": "task-stop"}
    state_path.write_text(json.dumps(state), encoding="utf-8")

    _set_agy(monkeypatch, "conv-unify-diag")
    home = tmp_path / "agy-home"
    log = home / ".gemini/antigravity-cli/brain/conv-unify-diag/.system_generated/logs/transcript_full.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    # forge land emits the canonical task stop prompt and the own-turn safeguard.
    landed = land.repo.forge("land", item, cwd=land.repo.path)
    assert landed.returncode == 3, landed.stdout + landed.stderr
    land_prompt = _prompt_from(landed.stderr)
    assert land_prompt == EXPECTED_TASK_PROMPT
    assert "Call ask_question in its own turn." in landed.stderr

    # Trigger a real Antigravity PreInvocation diagnostic (turn ends in PLANNER_RESPONSE).
    moved_on = {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "Continuing."}
    bad_ev = _event(land.repo, log, 0, "review", _question(""), _answer("Blue"), moved_on)
    bad_ev["conversationId"] = "conv-unify-diag"
    bad_ev["rootConversationId"] = "conv-unify-diag"
    bad_ev["cwd"] = tree.as_posix()
    assert hook(land.repo, bad_ev).returncode == 0

    # forge close --resolve surfaces the exact diagnostic reason and prints the exact same prompt as land.
    refused = land.close(item, "--resolve", "more", "--reason", "Try one more round", verify=False)
    assert refused.returncode == 1
    assert "last turn steps are not a planner response and tool result" in refused.stderr
    assert _prompt_from(refused.stderr) == land_prompt
    assert "Call ask_question in its own turn." in refused.stderr
    assert json.loads(state_path.read_text(encoding="utf-8"))["stop"].get("choice") is None

    # Answering in a multi-tool positional turn (IDs None) using that exact prompt clears the
    # diagnostic and lets forge close --resolve succeed.
    multi_planner = {
        "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "",
        "tool_calls": [
            {"name": "run_command", "args": {"CommandLine": "forge next"}},
            {"name": "ask_question", "args": {"questions": [
                {"question": land_prompt, "options": ["One more round", "Split", "Accept"],
                 "is_multi_select": False},
            ]}},
        ],
    }
    ok_ev = _event(
        land.repo, log, 10, "resolve",
        multi_planner,
        _tool_result("RUN_COMMAND", "stopped"),
        _agy_answer_row("One more round"),
    )
    ok_ev["conversationId"] = "conv-unify-diag"
    ok_ev["rootConversationId"] = "conv-unify-diag"
    ok_ev["cwd"] = tree.as_posix()
    assert hook(land.repo, ok_ev).returncode == 0

    common = Path(land.repo.git("rev-parse", "--git-common-dir", cwd=tree))
    if not common.is_absolute():
        common = tree / common
    assert not (common / "forge" / "agy-approval-diag.txt").exists()

    resolved = land.close(item, "--resolve", "more", "--reason", "Try one more round", verify=False)
    assert resolved.returncode == 0, resolved.stderr
    assert json.loads(state_path.read_text(encoding="utf-8"))["stop"]["choice"] == "more"


def test_3_standalone_fix_land_and_resolve_share_stop_prompt(land, tmp_path, monkeypatch):
    tree = _fix(land, status="hotspot", worked=True)
    state_path = tree / ".factory/fixes" / f"{FIX_ITEM}.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["why"] = FIX_WHY
    state["stop"] = {"round": 2, "at": "2026-10-01T11:00:00+00:00", "wait_id": "fix-stop"}
    state_path.write_text(json.dumps(state), encoding="utf-8")

    _set_agy(monkeypatch, "conv-fix-prompt")
    home = tmp_path / "agy-home-fix"
    log = home / ".gemini/antigravity-cli/brain/conv-fix-prompt/.system_generated/logs/transcript_full.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    landed = land.repo.forge("land", FIX_ITEM, cwd=land.repo.path)
    assert landed.returncode == 3, landed.stdout + landed.stderr
    land_prompt = _prompt_from(landed.stderr)
    assert land_prompt == EXPECTED_FIX_PROMPT
    assert "Call ask_question in its own turn." in landed.stderr

    refused = land.close(FIX_ITEM, "--resolve", "more", "--reason", "Try one more round", verify=False)
    assert refused.returncode == 1
    assert _prompt_from(refused.stderr) == land_prompt
    assert "Call ask_question in its own turn." in refused.stderr
    assert json.loads(state_path.read_text(encoding="utf-8"))["stop"].get("choice") is None

    multi_planner = {
        "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "",
        "tool_calls": [
            {"name": "run_command", "args": {"CommandLine": "forge next"}},
            {"name": "ask_question", "args": {"questions": [
                {"question": land_prompt, "options": ["One more round", "Split", "Accept"],
                 "is_multi_select": False},
            ]}},
        ],
    }
    ok_ev = _event(
        land.repo, log, 0, "resolve",
        multi_planner,
        _tool_result("RUN_COMMAND", "stopped"),
        _agy_answer_row("One more round"),
    )
    ok_ev["conversationId"] = "conv-fix-prompt"
    ok_ev["rootConversationId"] = "conv-fix-prompt"
    ok_ev["cwd"] = tree.as_posix()
    assert hook(land.repo, ok_ev).returncode == 0

    resolved = land.close(FIX_ITEM, "--resolve", "more", "--reason", "Try one more round", verify=False)
    assert resolved.returncode == 0, resolved.stderr
    assert json.loads(state_path.read_text(encoding="utf-8"))["stop"]["choice"] == "more"
