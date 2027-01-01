"""Read the last completed action from Antigravity's full conversation transcript."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


_TRANSCRIPTS = ("transcript_full.jsonl", "transcript.jsonl")
_HOME_APP_DATA_ROOTS = (
    Path(".gemini") / "antigravity-cli",
    Path(".gemini") / "antigravity",
    Path(".gemini") / "antigravity-ide",
)
_T3_PROVIDERS_ROOT = Path(".t3") / "userdata" / "providers" / "antigravity"
_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
_LEADING_RECOMMENDED = re.compile(r"^\(recommended\)[ \t]*", re.I)
_TRAILING_RECOMMENDED = re.compile(r"[ \t]*\(recommended\)$", re.I)
_TRAILING_EXPLANATION = re.compile(r"(?:[ \t]*[—–][ \t]*|[ \t]+-[ \t]+).+$")


def normalize_choice(text: str) -> str:
    """Strip optional (Recommended) tag and trailing dash explanation from an option label."""
    cleaned = text.strip()
    if "\n" in cleaned or "\r" in cleaned:
        return cleaned
    cleaned = _LEADING_RECOMMENDED.sub("", cleaned)
    cleaned = _TRAILING_EXPLANATION.sub("", cleaned)
    cleaned = _TRAILING_RECOMMENDED.sub("", cleaned)
    return cleaned.strip()


@dataclass(frozen=True)
class Action:
    session: str
    event: str
    prompt: str = ""
    plan: str = ""
    choice: str = ""
    ordinary: tuple[int, ...] = ()
    exchanges: tuple[dict[str, Any], ...] = ()


def read(payload: dict[str, Any], choices: list[str]) -> Action | None:
    return inspect(payload, choices)[0]


def _valid_system_message(row: dict[str, Any]) -> bool:
    return (row.get("type") == "SYSTEM_MESSAGE"
            and row.get("source") == "SYSTEM"
            and row.get("status") == "DONE")


def _contiguous(rows: list[dict[str, Any]]) -> bool:
    return bool(rows) and rows[-1]["step_index"] - rows[0]["step_index"] == len(rows) - 1


def _matches_user_input(row: dict[str, Any], prompt: object) -> bool:
    content = row.get("content")
    if (row.get("type") != "USER_INPUT" or row.get("source") != "USER_EXPLICIT"
            or row.get("status") != "DONE"
            or not isinstance(prompt, str) or not isinstance(content, str)):
        return False
    request = f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>"
    prefix, found, suffix = content.partition(request)
    return (content.count("<USER_REQUEST>") == 1 and content.count("</USER_REQUEST>") == 1
            and bool(found) and (not prefix or prefix.endswith("\n"))
            and (suffix == "" or suffix.startswith("\n<ADDITIONAL_METADATA>")))


def _transcript_root(path: Path, session: str, logs: Path) -> tuple[Path, Path] | None:
    """Return (data_root, resolve_base) when path sits strictly in an allowed logs directory."""
    if path.name not in _TRANSCRIPTS:
        return None
    configured = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    if configured:
        data = Path(configured)
        return (data, data) if path == data / logs / path.name else None
    home = Path.home()
    for rel_root in _HOME_APP_DATA_ROOTS:
        data = home / rel_root
        if path == data / logs / path.name:
            return data, home
    t3_base = home / _T3_PROVIDERS_ROOT
    try:
        rel = path.relative_to(t3_base)
    except ValueError:
        return None
    parts = rel.parts
    if (len(parts) == 7 and _HEX64.fullmatch(parts[0])
            and parts[1:] == ("antigravity-acp", "brain", session, ".system_generated", "logs", path.name)):
        return t3_base / parts[0] / "antigravity-acp", home
    return None


def inspect(payload: dict[str, Any], choices: list[str]) -> tuple[Action | None, str]:
    session = payload.get("conversationId")
    root = payload.get("rootConversationId")
    invocation = payload.get("invocationNum")
    count = payload.get("initialNumSteps")
    if any(name in os.environ for name in ("FORGE_WORKER", "FORGE_RUNNER", "CLAUDECODE", "CODEX_THREAD_ID")):
        return None, "not in an owner Antigravity chat session"
    if payload.get("hookEventName") != "PreInvocation" or "hook_event_name" in payload:
        return None, "payload is not an Antigravity PreInvocation hook event"
    if not isinstance(session, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", session):
        return None, "invalid conversationId"
    active = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if active is not None and session != active:
        return None, "conversationId does not match active session"
    if root is not None and root != session:
        return None, "rootConversationId does not match conversationId"
    if "agent_id" in payload or "agentId" in payload or "tool_name" in payload:
        return None, "payload contains subagent or tool hook fields"
    if type(invocation) is not int or invocation < 0:
        return None, "invalid invocationNum"
    if type(count) is not int or count < 0:
        return None, "invalid initialNumSteps"
    logs = Path("brain") / session / ".system_generated" / "logs"
    supplied = payload.get("transcriptPath")
    path = Path(supplied) if isinstance(supplied, str) and supplied else None
    verified = _transcript_root(path, session, logs) if path is not None else None
    if path is None or verified is None:
        return None, "transcriptPath outside verified conversation logs directory"
    data, resolve_base = verified
    turn: list[dict[str, Any]] = []
    rows = 0
    previous = -1
    try:
        expected = resolve_base.resolve() / data.relative_to(resolve_base) / logs / path.name
        if path.resolve() != expected:
            return None, "transcriptPath resolves outside verified conversation logs directory"
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                row = json.loads(line)
                if not isinstance(row, dict):
                    return None, "transcript row is not a JSON object"
                index = row.get("step_index")
                if type(index) is not int or index <= previous:
                    return None, "transcript has invalid or non-increasing step_index"
                previous = index
                rows += 1
                if row.get("type") == "USER_INPUT":
                    turn.clear()
                turn.append(row)
    except (OSError, RuntimeError, ValueError):
        return None, "transcript could not be read or parsed"
    if not turn:
        return None, "transcript has no steps"
    if count not in (rows, previous + 1):
        return None, (f"initialNumSteps mismatch (got {count}, expected rows={rows} "
                      f"or last_step_index+1={previous + 1})")
    prompt = payload.get("lastUserInput")
    if not invocation:
        if not _matches_user_input(turn[0], prompt):
            return None, "USER_INPUT does not match lastUserInput"
        if not _contiguous(turn):
            return None, "step_index gap in current turn"
        steps = [row for row in turn if row.get("type") != "SYSTEM_MESSAGE"]
        if len(steps) != 1:
            return None, "invocationNum 0 has extra non-system steps"
        return Action(session, str(turn[0]["step_index"]), prompt=prompt), ""
    raw_steps = [(pos, row) for pos, row in enumerate(turn) if row.get("type") != "SYSTEM_MESSAGE"]
    if len(raw_steps) < 2:
        return None, "no completed ask_question exchange in current turn"
    raw_planner_idx = _planner_index(raw_steps)
    planner_pos = raw_steps[raw_planner_idx][0] if raw_planner_idx is not None else raw_steps[-2][0]
    wakes = [pos for pos, row in enumerate(turn[:planner_pos]) if _valid_system_message(row)]
    current_turn = turn
    if turn[0].get("type") == "USER_INPUT":
        if turn[0].get("source") != "USER_EXPLICIT" or turn[0].get("status") != "DONE":
            return None, "turn USER_INPUT is not completed USER_EXPLICIT"
        if isinstance(prompt, str) and prompt:
            if not _matches_user_input(turn[0], prompt):
                return None, "USER_INPUT does not match lastUserInput"
        elif prompt is None or prompt == "":
            if not wakes:
                return None, "missing lastUserInput without waking SYSTEM_MESSAGE"
            current_turn = turn[wakes[-1]:]
        else:
            return None, "invalid lastUserInput"
    elif _valid_system_message(turn[0]):
        if prompt is not None and prompt != "":
            return None, "unexpected lastUserInput in SYSTEM_MESSAGE turn"
        current_turn = turn[wakes[-1]:]
    else:
        return None, "turn does not start with USER_INPUT or SYSTEM_MESSAGE"
    if not _contiguous(current_turn):
        return None, "step_index gap in current turn"
    steps = [(pos, row) for pos, row in enumerate(current_turn) if row.get("type") != "SYSTEM_MESSAGE"]
    return _question(steps, session, choices)


def _planner_index(steps: list[tuple[int, dict[str, Any]]]) -> int | None:
    if len(steps) < 2:
        return None
    idx = len(steps) - 1
    if steps[idx][1].get("type") in ("PLANNER_RESPONSE", "USER_INPUT"):
        return None
    while idx >= 0 and steps[idx][1].get("type") not in ("PLANNER_RESPONSE", "USER_INPUT"):
        idx -= 1
    if idx < 0 or steps[idx][1].get("type") != "PLANNER_RESPONSE":
        return None
    return idx


def _find_exchange(
    steps: list[tuple[int, dict[str, Any]]],
) -> tuple[tuple[int, str, list[dict[str, Any]], list[str]] | None, str]:
    # PostToolUse runs before the answer reaches disk. The next PreInvocation sees the
    # owning PLANNER_RESPONSE followed by N contiguous tool-result steps for its N calls.
    planner_idx = _planner_index(steps)
    if planner_idx is None:
        return None, "last turn steps are not a planner response and tool result"
    planner_pos, planner = steps[planner_idx]
    results = steps[planner_idx + 1:]
    calls = planner.get("tool_calls")
    if not isinstance(calls, list) or not calls or not all(
            isinstance(call, dict) and isinstance(call.get("name"), str) and call["name"].strip()
            for call in calls):
        return None, "planner tool_calls shape is invalid"
    ask_indices = [i for i, call in enumerate(calls) if call["name"] == "ask_question"]
    if not ask_indices:
        return None, ""
    if len(results) != len(calls):
        return None, "ask_question tool result count does not match planner tool_calls"
    if any(planner["step_index"] + (r_pos - planner_pos) != r_row["step_index"]
           for r_pos, r_row in results):
        return None, "step_index gap in ask_question exchange"
    if len(ask_indices) != 1:
        return None, "multiple ask_question calls in one turn are not supported"
    ask_idx = ask_indices[0]
    call = calls[ask_idx]
    call_id = call.get("id")
    if call_id is not None:
        if not isinstance(call_id, str) or not call_id.strip():
            return None, "ask_question tool_call_id mismatch"
        if sum(1 for other in calls if other.get("id") == call_id) != 1:
            return None, "ask_question tool_call_id mismatch"
        matched = [(r_pos, r_row) for r_pos, r_row in results if r_row.get("tool_call_id") == call_id]
        if len(matched) != 1:
            return None, "ask_question tool_call_id mismatch"
        _, result = matched[0]
    else:
        _, result = results[ask_idx]
        if result.get("tool_call_id") is not None:
            return None, "ask_question tool_call_id mismatch"
    if result.get("type") != "GENERIC":
        return None, "last turn steps are not a planner response and tool result"
    if any(row.get("source") != "MODEL" or row.get("status") != "DONE"
           or row.get("cancelled") or row.get("error")
           for row in (planner, result)):
        return None, "ask_question exchange is not completed"
    content = result.get("content")
    if not isinstance(content, str):
        return None, "ask_question call or result shape is invalid"
    args = call.get("args")
    questions = args.get("questions") if isinstance(args, dict) else None
    if (not isinstance(questions, list) or not questions
            or not all(isinstance(q, dict) for q in questions)):
        return None, "ask_question arguments have no valid questions"
    event = f"call:{call_id}" if call_id else str(planner["step_index"])
    lines = content.splitlines()
    if len(lines) >= 2 and lines[0].startswith("Created At: ") and lines[1].startswith("Completed At: "):
        lines = lines[2:]
        if lines and lines[0].startswith("Duration: "):
            lines = lines[1:]
    if len(lines) != len(questions):
        return None, "ask_question answer count does not match questions"
    answers = []
    for number, line in enumerate(lines, 1):
        label = f"A{number}:"
        if not line.startswith(label):
            return None, "ask_question answer format is invalid"
        answers.append(line[len(label):].strip())
    return (planner_idx, event, questions, answers), ""


def _question(
    steps: list[tuple[int, dict[str, Any]]], session: str, choices: list[str],
) -> tuple[Action | None, str]:
    exchange, reason = _find_exchange(steps)
    if not exchange:
        return None, reason
    planner_idx, event, questions, answers = exchange
    planner_pos, planner = steps[planner_idx]
    answered = tuple(i for i, answer in enumerate(answers) if answer and answer != "User Skipped")
    if not answered:
        return None, "ask_question had no non-skipped answer"
    question = questions[0]
    if not any(q.get("question") == "Approve this plan?" for q in questions):
        exchanges = tuple(
            {
                "question": questions[i].get("question", ""),
                "options": list(questions[i].get("options")) if isinstance(questions[i].get("options"), list) else [],
                "is_multi_select": questions[i].get("is_multi_select"),
                "answer": answers[i],
            }
            for i in answered
            if i < len(questions) and i < len(answers)
        )
        return Action(session, event, ordinary=answered, exchanges=exchanges), ""
    multi = question.get("is_multi_select")
    if (len(questions) != 1 or question.get("options") != choices
            or (multi is not None and multi is not False)):
        return None, "approval ask_question options or multi-select setting invalid"
    shown_index = planner_idx
    shown = planner.get("content")
    if not shown and shown_index > 0:
        prior_pos, prior = steps[shown_index - 1]
        if (prior.get("type") == "PLANNER_RESPONSE" and prior.get("source") == "MODEL"
                and prior.get("status") == "DONE" and not prior.get("tool_calls")
                and prior["step_index"] + (planner_pos - prior_pos) == planner["step_index"]):
            shown_index -= 1
            shown = prior.get("content")
    if not isinstance(shown, str) or not shown.startswith("# "):
        return None, "shown plan missing before approval ask_question"
    headings = shown.splitlines()
    if (len(re.findall(r"^# ", shown, re.M)) != 1
            or headings.count("## What changes for you") != 1 or headings.count("## Done when") != 1):
        return None, "shown plan headings do not match a single story plan"
    # An answered question ends its presentation even when the same user turn continues.
    for i in range(shown_index - 1, -1, -1):
        _, row = steps[i]
        if i > 0 and _find_exchange(steps[: i + 1])[0]:
            break
        if row.get("type") == "PLANNER_RESPONSE" and any(
                line in ("## What changes for you", "## Done when")
                for line in str(row.get("content", "")).splitlines()):
            return None, "multiple plans shown before approval ask_question without an intervening answer"
    return Action(session, event, plan=shown, choice=answers[0]), ""
