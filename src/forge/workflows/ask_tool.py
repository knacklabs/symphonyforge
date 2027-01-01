"""Host question-tool prompts, option parsing, and resolve-exchange contract."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tomllib
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from forge.adapters.agy_approval import normalize_choice
from forge.workflows import lane_state, repo_runtime as repo
from forge.workflows.ask_tool_matching import (
    REVIEW_OPTIONS as REVIEW_OPTIONS,
    STUCK_OPTIONS as STUCK_OPTIONS,
    SWITCH_WORKER as SWITCH_WORKER,
    _BUILDERS as _BUILDERS,
    _RESOLVE_OPTION_SETS as _RESOLVE_OPTION_SETS,
    _answer_to_choice as _answer_to_choice,
    _canonical_option_labels as _canonical_option_labels,
    _clean_text as _clean_text,
    _is_fresh as _is_fresh,
    _is_multi_target_question as _is_multi_target_question,
    _option_labels as _option_labels,
    _parse_at as _parse_at,
    _pending_stops as _pending_stops,
    _record_matches_pending as _record_matches_pending,
    _refusal_message as _refusal_message,
    _same_stop as _same_stop,
    _tool_mismatch_reason as _tool_mismatch_reason,
    _tool_record_matches_stop as _tool_record_matches_stop,
    _typed_or_slack_matches_stop as _typed_or_slack_matches_stop,
    _valid_option_sets as _valid_option_sets,
    read_identity as read_identity,
    signoff_identity as signoff_identity,
)
from forge.workflows.read_notes import (
    ANTIGRAVITY_TOOL as ANTIGRAVITY_TOOL,
    CLAUDE_TOOL as CLAUDE_TOOL,
    CODEX_TOOL as CODEX_TOOL,
    _quoted as _quoted,
    _stop_instruction as _stop_instruction,
    active_host as active_host,
    format_stop_question as format_stop_question,
    resolve_id as resolve_id,
)


HOST_TOOLS: dict[str, str] = {
    "antigravity": ANTIGRAVITY_TOOL,
    "claude": CLAUDE_TOOL,
    "codex": CODEX_TOOL,
}


STORE_DIR = "resolve-exchanges"


_MAX_AGE_SECONDS = 7 * 24 * 60 * 60


_MAX_ENTRIES = 200


_SUCCESS = {"success", "succeeded", "completed"}


_CODEX_TYPED = re.compile(
    r"^\s*resolve\s+(?P<target>[A-Za-z0-9._/-]+)\s+"
    r"(?:(?P<switch>switch)(?:\s+(?P<tool>claude|codex|antigravity))?|(?P<choice>more|split|accept|same|narrow))\s*$",
    re.I,
)


_SLACK_RESOLVE_PREFIX = re.compile(
    r"^\s*(?:<@[UW][A-Za-z0-9]+(?:\|[^>\s]*)?>(?:[ \t]+[^\s:]+:)?[ \t]+)?"
)


_PLAIN_SLACK_CHOICE = re.compile(
    r"^\s*(?:(?P<switch>switch)(?:\s+(?P<tool>claude|codex|antigravity))?|(?P<choice>more|split|accept|same|narrow))\s*[.!]?\s*$",
    re.I,
)


_PLAIN_OPTION_CHOICES: dict[str, tuple[str, str]] = {
    **{k.lower(): (v, "") for k, v in REVIEW_OPTIONS.items()},
    **{
        k.lower(): (v, k[len("Switch to "):].lower() if k.lower().startswith("switch to ") else "")
        for k, v in STUCK_OPTIONS.items()
    },
}


_SLACK_TS = re.compile(r"^(\d+)(?:\.(\d+))?$")


_BULLET = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(.+?)\s*$")


_INLINE_OPTIONS = re.compile(r"^\s*(?:options|choices)\s*:\s*(.+?)\s*$", re.I)


def format_stuck_question(question: str, *, item: str = "", tool: str = "", can_split: bool = True) -> str:
    """Append the active host's question-tool instruction to a saved host-independent stuck question."""
    base = (question or "").rstrip()
    if not base:
        return base
    current = (tool or "claude").lower()
    other = SWITCH_WORKER.get(current, "claude")
    options = [f"Switch to {other.title()}", f"Keep {current.title()} for one more round", "Narrow",
               *(["Split"] if can_split else [])]
    codex_choices = "switch|same|narrow|split" if can_split else "switch|same|narrow"
    first_line = base.splitlines()[0]
    title = first_line.split(" is stuck.", 1)[0].strip() if " is stuck." in first_line else ""
    prompt = f"How should Forge handle {title}?" if title else "How should Forge handle this stuck item?"
    instruction = _stop_instruction(prompt, options, target=item, codex_choices=codex_choices, switch_note=True)
    return f"{base}\n{instruction}"


def question_options(text: str) -> list[str]:
    """Extract 2+ explicit option labels from a worker Question: block, or [] for plain questions."""
    if not text:
        return []
    found: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if match := _BULLET.match(line):
            option = match.group(1).strip()
            if option:
                found.append(option)
        elif match := _INLINE_OPTIONS.match(line):
            body = match.group(1).strip().rstrip(".?")
            if any(sep in body for sep in ("|", ";", ",")):
                raw_parts = [part.strip() for part in re.split(r"\s*[|;,]\s*", body) if part.strip()]
                parts: list[str] = []
                for idx, part in enumerate(raw_parts):
                    if idx == len(raw_parts) - 1:
                        if re.match(r"^or\s+", part, flags=re.I):
                            parts.append(re.sub(r"^or\s+", "", part, flags=re.I).strip())
                        else:
                            parts.extend(piece.strip() for piece in re.split(r"\s+or\s+", part, flags=re.I)
                                         if piece.strip())
                    else:
                        parts.append(part)
            else:
                parts = [piece.strip() for piece in re.split(r"\s+or\s+", body, flags=re.I) if piece.strip()]
            for cleaned in parts:
                if cleaned:
                    found.append(cleaned)
    deduped = list(dict.fromkeys(found))
    return deduped if len(deduped) >= 2 else []


def worker_question_instruction(text: str, *, target: str = "") -> str:
    """Return the active host's single-choice instruction for a worker question with options, or ''."""
    options = question_options(text)
    if not options:
        return ""
    host = active_host()
    quoted = _quoted(options)
    shown_target = target or "<target>"
    qid = resolve_id(target)
    typed = f"resolve {shown_target} <choice>"
    if host == "antigravity":
        return f"Ask the owner with {ANTIGRAVITY_TOOL} (single-choice) using options: {quoted}. Call {ANTIGRAVITY_TOOL} in its own turn."
    if host == "claude":
        return f"Ask the owner with {CLAUDE_TOOL} (single-choice) using options: {quoted}."
    if host == "codex":
        return (f"In Codex Default chat, ask the owner to reply with `{typed}` choosing one of: {quoted}; "
                f'in Codex Plan Mode, use {CODEX_TOOL} (id "{qid}") with those options.')
    return (f"Ask the owner with {ANTIGRAVITY_TOOL} (Antigravity) or {CLAUDE_TOOL} (Claude Code), "
            f'or in Codex ask them to reply with `{typed}` in Default chat or use {CODEX_TOOL} (id "{qid}") '
            f"in Plan Mode, using options: {quoted}.")


def format_worker_question(text: str, *, target: str = "") -> str:
    """Append the active host's single-choice instruction when a worker question lists 2+ options."""
    if not text:
        return text
    instruction = worker_question_instruction(text, target=target)
    return f"{text}\n{instruction}" if instruction else text


def parse_codex_typed_resolve(text: str) -> dict[str, str] | None:
    """Parse a Codex Default-mode typed resolve confirmation line, or return None."""
    if not isinstance(text, str):
        return None
    match = _CODEX_TYPED.match(text.strip())
    if not match:
        return None
    choice = (match.group("switch") or match.group("choice") or "").lower()
    tool = (match.group("tool") or "").lower()
    return {"target": match.group("target"), "choice": choice, "tool": tool}


def parse_slack_resolve(text: object, *, thread_item: str = "") -> dict[str, str] | None:
    """Parse an owner Slack resolve reply, or a plain choice reply in an ask thread for thread_item."""
    if not isinstance(text, str):
        return None
    body = _SLACK_RESOLVE_PREFIX.sub("", text, count=1)
    if explicit := parse_codex_typed_resolve(body):
        return explicit
    target = _clean_text(thread_item)
    if not target:
        return None
    cleaned = body.strip()
    if match := _PLAIN_SLACK_CHOICE.match(cleaned):
        choice = (match.group("switch") or match.group("choice") or "").lower()
        tool = (match.group("tool") or "").lower()
        return {"target": target, "choice": choice, "tool": tool}
    if mapped := _PLAIN_OPTION_CHOICES.get(cleaned.rstrip(".!").strip().lower()):
        choice, tool = mapped
        return {"target": target, "choice": choice, "tool": tool}
    return None


def is_resolve_question(question: object) -> bool:
    """Return True when a single question offers a complete Forge resolve option set."""
    if not isinstance(question, dict):
        return False
    labels = _canonical_option_labels(question.get("options"))
    return labels is not None and frozenset(labels) in _RESOLVE_OPTION_SETS


def resolve_question_problem(question: object) -> str:
    """Return a diagnostic reason when a resolve-like question cannot be recorded, or ''."""
    if not isinstance(question, dict):
        return ""
    raw = question.get("options")
    if not isinstance(raw, list):
        return ""
    labels = _option_labels(raw)
    if len(labels) != len(raw):
        return ""
    normalized = [normalize_choice(label) for label in labels]
    if not all(normalized) or frozenset(normalized) not in _RESOLVE_OPTION_SETS:
        return ""
    if len(set(labels)) != len(labels) or len(set(normalized)) != len(normalized):
        return "ask_question options contain duplicate choices mapping to the same canonical option"
    multi = question.get("is_multi_select")
    if multi is not None and multi is not False:
        return "ask_question resolve choice must be single-select"
    answer = _clean_text(question.get("answer"))
    if not answer or answer == "User Skipped":
        return "ask_question had no non-skipped answer"
    if answer not in labels:
        return f"ask_question answer {answer!r} does not match any offered option"
    return ""


def is_resolve_exchange(tool_name: str, payload: dict[str, Any] | None = None) -> bool:
    """Return True when a host question-tool call carries at least one complete resolve option set."""
    if tool_name not in HOST_TOOLS.values() or not isinstance(payload, dict):
        return False
    if "options" in payload:
        return is_resolve_question(payload)
    tool_input = payload.get("tool_input")
    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
    return isinstance(questions, list) and any(is_resolve_question(q) for q in questions)


def marker(runtime: str, session: str, event: str) -> str:
    """Return the deterministic SHA-256 replay marker for a runtime/session/event tuple."""
    return hashlib.sha256(f"{runtime}\0{session}\0{event}".encode()).hexdigest()


def _store_dir(top: Path) -> Path:
    return repo.forge_dir(top) / STORE_DIR


_HOSTED_GIT_HOSTS = frozenset({"github.com", "gitlab.com", "bitbucket.org"})
_HOSTED_SSH_ALT_HOSTS = {
    "ssh.github.com": ("github.com", ":443"),
    "altssh.gitlab.com": ("gitlab.com", ":443"),
    "altssh.bitbucket.org": ("bitbucket.org", ":443"),
}


def _hosted_git_key(host: str, port: str, path_part: str, *, ssh: bool = False) -> str:
    canonical = host
    if ssh and host in _HOSTED_SSH_ALT_HOSTS:
        alt_target, alt_port = _HOSTED_SSH_ALT_HOSTS[host]
        if port not in ("", alt_port):
            return ""
        canonical = alt_target
    elif host in _HOSTED_GIT_HOSTS:
        if port not in (("", ":22") if ssh else ("",)):
            return ""
    else:
        return ""
    slug = path_part.strip("/").removesuffix(".git").strip("/")
    if not slug or slug.startswith("~") or "/" not in slug:
        return ""
    return f"hosted:{canonical}/{slug.lower()}"


def _ssh_origin_key(user: str, host: str, port: str, path_part: str, *, scp: bool) -> str:
    if user.lower() == "git" and (hosted := _hosted_git_key(host, port, path_part, ssh=True)):
        return hosted
    clean = path_part.rstrip("/")
    if scp:
        if clean.startswith("/"):
            return f"ssh:{user}@{host}{port}:/{clean.lstrip('/')}"
        if clean.startswith("~/"):
            return f"ssh:{user}@{host}{port}:~/{clean[2:].lstrip('/')}"
        if clean.startswith("~"):
            return f"ssh:{host}{port}:{clean}"
        return f"ssh:{user}@{host}{port}:~/{clean}"
    if clean.startswith("/~/"):
        return f"ssh:{user}@{host}{port}:~/{clean[3:].lstrip('/')}"
    if clean.startswith("/~"):
        return f"ssh:{host}{port}:{clean[1:]}"
    return f"ssh:{user}@{host}{port}:/{clean.lstrip('/')}"


def _normalize_origin(raw: str, *, base: Path) -> str:
    url = raw.strip()
    if not url:
        return ""
    if url.lower().startswith("file://"):
        parsed = urlsplit(url)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return f"file://{parsed.netloc.lower()}{unquote(parsed.path).rstrip('/')}"
        local_path = unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:", local_path):
            local_path = local_path[1:]
        try:
            return f"local:{Path(local_path).resolve().as_posix().rstrip('/')}"
        except OSError:
            return f"local:{local_path.rstrip('/')}"
    if "://" in url:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        port = f":{parsed.port}" if parsed.port else ""
        if scheme in ("https", "http"):
            default_port = (scheme == "https" and parsed.port == 443) or (scheme == "http" and parsed.port == 80)
            if hosted := _hosted_git_key(host, "" if default_port else port, parsed.path):
                return hosted
            return f"http:{host}{port}/{parsed.path.strip('/')}"
        if scheme == "ssh":
            return _ssh_origin_key(parsed.username or "", host, port, parsed.path, scp=False)
        if scheme == "git":
            return f"git:{host}{port}/{parsed.path.strip('/')}"
        return f"{scheme}:{host}{port}{parsed.path.rstrip('/')}"
    if match := re.match(r"^(?:(?P<user>[^/@:]+)@)?(?P<host>[^/:]+):(?P<path>.+)$", url):
        host = match.group("host").lower()
        if len(host) > 1:  # exclude Windows drive letters like C:\repo
            return _ssh_origin_key(match.group("user") or "", host, "", match.group("path"), scp=True)
    candidate = Path(url)
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        return f"local:{candidate.resolve().as_posix().rstrip('/')}"
    except OSError:
        return f"local:{candidate.as_posix().rstrip('/')}"


def _origin_key(top: Path) -> str:
    try:
        out = repo.run("git", "config", "--get", "remote.origin.url", cwd=top)
    except (repo.Refused, OSError):
        return ""
    return _normalize_origin(out.stdout, base=top) if out.returncode == 0 else ""


def _sibling_checkouts(top: Path) -> list[Path]:
    origin = _origin_key(top)
    if not origin:
        return []
    try:
        own_store = _store_dir(top).resolve()
    except (repo.Refused, OSError):
        own_store = None
    found: list[Path] = []
    seen_stores: set[Path] = {own_store} if own_store is not None else set()
    for candidate in lane_state.remembered():
        if not candidate.is_dir():
            continue
        try:
            cand_root = repo.root(candidate)
            cand_store = _store_dir(cand_root).resolve()
        except (repo.Refused, OSError):
            continue
        if cand_store in seen_stores:
            continue
        if _origin_key(cand_root) == origin:
            seen_stores.add(cand_store)
            found.append(cand_root)
    return found


def _resolve_stores(top: Path) -> list[Path]:
    stores = [_store_dir(top)]
    for sibling in _sibling_checkouts(top):
        try:
            stores.append(_store_dir(sibling))
        except (repo.Refused, OSError):
            continue
    return stores


def _hooks_pin(top: Path) -> str:
    hooks_sh = top / ".forge" / "hooks.sh"
    if not hooks_sh.is_file():
        return ""
    try:
        text = hooks_sh.read_text(encoding="utf-8")
    except OSError:
        return ""
    match = re.search(r"^forge_pin=([0-9][0-9A-Za-z.-]*)$", text, re.M)
    return match.group(1) if match else ""


def _repo_pin(top: Path) -> str:
    try:
        cfg = repo.config(top)
    except (repo.Refused, OSError):
        return ""
    return _clean_text(cfg.get("version")).removeprefix("v")


def _codex_hooks_ok(top: Path) -> bool:
    hooks_json = top / ".codex" / "hooks.json"
    if not hooks_json.is_file():
        return False
    try:
        data = json.loads(hooks_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    hooks = data.get("hooks") if isinstance(data, dict) else None
    groups = hooks.get("UserPromptSubmit") if isinstance(hooks, dict) else None
    if not isinstance(groups, list):
        return False
    for group in groups:
        if not isinstance(group, dict):
            continue
        entries = group.get("hooks")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and re.search(r"\bforge\s+hook\s+approval\b", _clean_text(entry.get("command"))):
                return True
    return False


def _codex_hooks_enabled(top: Path) -> bool:
    cfg_path = top / ".codex" / "config.toml"
    if not cfg_path.is_file():
        return True
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    features = data.get("features")
    if not isinstance(features, dict) or "hooks" not in features:
        return True
    return features.get("hooks") is not False


def _agy_diag_reason(top: Path) -> str:
    for root in (top, *_sibling_checkouts(top)):
        try:
            diag = repo.forge_dir(root) / "agy-approval-diag.txt"
        except (repo.Refused, OSError):
            continue
        if diag.is_file():
            try:
                text = " ".join(diag.read_text(encoding="utf-8").split())
            except OSError:
                continue
            if text:
                return text
    return ""


def _missing_exchange_reason(top: Path, host: str | None, session: str) -> str:
    base = "no fresh, unconsumed owner answer matches this stop"
    if host == "antigravity":
        diag = _agy_diag_reason(top)
        if not session:
            extra = f"; Antigravity approval hook last reported: {diag}" if diag else ""
            return f"{base} (no active antigravity session id is set in this shell, so chat replies cannot be matched{extra})."
        return f"{base} (Antigravity approval hook last reported: {diag})." if diag else f"{base}."
    if not session:
        label = host or "host"
        diag = _agy_diag_reason(top) if not host else ""
        extra = f"; Antigravity approval hook last reported: {diag}" if diag else ""
        return f"{base} (no active {label} session id is set in this shell, so chat replies cannot be matched{extra})."
    if host != "codex":
        return f"{base}."
    if not _codex_hooks_ok(top):
        return f"{base} (.codex/hooks.json is missing Forge's UserPromptSubmit approval hook in this checkout; run forge sync)."
    if not _codex_hooks_enabled(top):
        return f"{base} (.codex/config.toml disables hooks with [features] hooks = false; enable hooks or run forge sync)."
    pin = _repo_pin(top)
    local_hook_pin = _hooks_pin(top)
    if pin and local_hook_pin != pin:
        return (f"{base} (.forge/hooks.sh is missing or pins {local_hook_pin or 'none'} instead of "
                f"forge.toml's v{pin}; run forge sync and install the pinned Forge release).")
    for sibling in _sibling_checkouts(top):
        sib_pin = _hooks_pin(sibling)
        if not _codex_hooks_ok(sibling) or not _codex_hooks_enabled(sibling) or (pin and sib_pin != pin):
            target_ver = f"v{pin}" if pin else "the repo's pinned release"
            return (f"{base} (another local clone of this repo has missing, disabled, or older Codex hooks; "
                    f"pull and run forge sync there, or upgrade your installed Forge to {target_ver}).")
    return (f"{base} (no Codex UserPromptSubmit hook reply reached this checkout; verify Codex hooks "
            f"are enabled and trusted in the checkout where your chat is open, or use your own interactive terminal).")


def _now_ts() -> float:
    return _parse_at(repo.now(), datetime.now(timezone.utc).timestamp())


def _prune_store(store: Path) -> None:
    cutoff = _now_ts() - _MAX_AGE_SECONDS
    entries: list[tuple[float, str, Path]] = []
    for path in store.glob("*.json"):
        try:
            mtime = path.stat().st_mtime
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
            stamp = _parse_at(raw.get("at") if isinstance(raw, dict) else None, mtime)
            if stamp < cutoff:
                path.unlink(missing_ok=True)
                continue
            entries.append((stamp, path.name, path))
        except OSError:
            continue
    if len(entries) > _MAX_ENTRIES:
        entries.sort(key=lambda entry: (entry[0], entry[1]))
        for _, _, path in entries[: len(entries) - _MAX_ENTRIES]:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue


def _mark_ambiguous(path: Path, rec: dict[str, Any]) -> None:
    if rec.get("ambiguous"):
        return
    rec["ambiguous"] = True
    try:
        path.write_text(json.dumps(rec, sort_keys=True) + "\n", encoding="utf-8")
    except OSError:
        return


def _write_exchange(top: Path, key: str, record: dict[str, Any]) -> Path | None:
    now_ts = _now_ts()
    if _parse_at(record.get("at"), now_ts) < now_ts - _MAX_AGE_SECONDS:
        return None
    try:
        pending = _pending_stops(top)
        if len(_record_matches_pending(record, pending)) > 1 or _is_multi_target_question(record, pending):
            record = {**record, "ambiguous": True}
    except (repo.Refused, OSError):
        pass
    try:
        store = _store_dir(top)
        store.mkdir(parents=True, exist_ok=True)
    except (repo.Refused, OSError):
        return None
    path = store / f"{key}.json"
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    except FileExistsError:
        return None
    except OSError:
        return None
    _prune_store(store)
    try:
        lane_state.remember(top)
    except (repo.Refused, OSError):
        pass
    return path


def _is_antigravity_payload(payload: dict[str, Any]) -> bool:
    return bool(
        os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or "conversationId" in payload
        or "hookEventName" in payload
    )


def _is_non_owner_caller(payload: dict[str, Any] | None = None) -> bool:
    if os.environ.get("FORGE_WORKER") == "1" or os.environ.get("FORGE_RUNNER") == "1":
        return True
    return bool(payload and (_clean_text(payload.get("agent_id")) or _clean_text(payload.get("agentId"))))


def _completed_payload(payload: dict[str, Any], response: dict[str, Any]) -> bool:
    if any(part.get("is_error") is True or part.get("cancelled") is True for part in (payload, response)):
        return False
    status = response.get("status")
    return status is None or _clean_text(status).lower() in _SUCCESS


def _answer_values(raw: object) -> list[Any] | None:
    if isinstance(raw, dict):
        values = raw.get("answers")
    elif isinstance(raw, list):
        values = raw
    elif isinstance(raw, str):
        values = [raw]
    else:
        return None
    return values if isinstance(values, list) else None


def _question_key(question: dict[str, Any]) -> str:
    qid = _clean_text(question.get("id"))
    return qid if qid else _clean_text(question.get("question"))


def _single_answer(question: dict[str, Any], answers: dict[str, Any]) -> str:
    key = _question_key(question)
    if not key or key not in answers:
        return ""
    values = _answer_values(answers[key])
    if values is None or len(values) != 1:
        return ""
    answer = _clean_text(values[0])
    if not answer or answer == "User Skipped":
        return ""
    return answer


def has_ordinary_answer(payload: dict[str, Any]) -> bool:
    """Return True when a Claude/Codex question call contains an answered non-resolve question."""
    tool_input = payload.get("tool_input")
    response = payload.get("tool_response")
    if not isinstance(tool_input, dict) or not isinstance(response, dict):
        return False
    questions = tool_input.get("questions")
    answers = response.get("answers")
    if not isinstance(questions, list) or not isinstance(answers, dict):
        return False
    key_counts = Counter(key for q in questions if isinstance(q, dict) and (key := _question_key(q)))
    for question in questions:
        if not isinstance(question, dict) or is_resolve_question(question):
            continue
        key = _question_key(question)
        if not key or key_counts.get(key, 0) != 1 or key not in answers:
            continue
        values = _answer_values(answers[key])
        if values and any((cleaned := _clean_text(v)) and cleaned != "User Skipped" for v in values):
            return True
    return False


def record_hook_exchange(top: Path, payload: dict[str, Any], *, item: str = "") -> Path | None:
    """Record resolve-eligible Claude Code or Codex Plan Mode hook exchanges."""
    if not isinstance(payload, dict) or _is_antigravity_payload(payload) or _is_non_owner_caller(payload):
        return None
    tool = payload.get("tool_name")
    if tool == CLAUDE_TOOL:
        if "turn_id" in payload:
            return None
        runtime = "claude"
    elif tool == CODEX_TOOL:
        if "turn_id" not in payload or payload.get("async") is True:
            return None
        runtime = "codex"
    else:
        return None
    session = _clean_text(payload.get("session_id"))
    event = _clean_text(payload.get("tool_use_id"))
    if not session or not event:
        return None
    tool_input = payload.get("tool_input")
    response = payload.get("tool_response")
    if not isinstance(tool_input, dict) or not isinstance(response, dict):
        return None
    if not _completed_payload(payload, response):
        return None
    questions = tool_input.get("questions")
    answers = response.get("answers")
    if not isinstance(questions, list) or not questions or not isinstance(answers, dict):
        return None
    key_counts = Counter(key for q in questions if isinstance(q, dict) and (key := _question_key(q)))
    single = len(questions) == 1
    if single and len(answers) != 1:
        return None
    last: Path | None = None
    for idx, question in enumerate(questions):
        if not is_resolve_question(question):
            continue
        if key_counts.get(_question_key(question), 0) != 1:
            continue
        multi = question.get("multiSelect")
        is_multi = question.get("is_multi_select")
        if (multi is not None and multi is not False) or (is_multi is not None and is_multi is not False):
            continue
        raw_options = _option_labels(question.get("options"))
        options = _canonical_option_labels(question.get("options"))
        answer = _single_answer(question, answers)
        if not options or not answer or answer not in raw_options:
            continue
        record = {
            "runtime": runtime,
            "source": "tool",
            "session": session,
            "item": item,
            "at": repo.now(),
            "consumed": False,
            "tool": tool,
            "id": _clean_text(question.get("id")),
            "question": _clean_text(question.get("question")),
            "options": options,
            "answer": normalize_choice(answer),
        }
        ev = event if single else f"{event}:{idx}"
        written = _write_exchange(top, marker(runtime, session, ev), record)
        if written is not None:
            last = written
    return last


def record_codex_typed_resolve(top: Path, payload: dict[str, Any], *, item: str = "") -> Path | None:
    """Record a Codex Default-mode typed resolve confirmation."""
    if not isinstance(payload, dict) or _is_antigravity_payload(payload) or _is_non_owner_caller(payload):
        return None
    parsed = parse_codex_typed_resolve(payload.get("prompt"))
    if not parsed:
        return None
    session = _clean_text(payload.get("session_id"))
    turn_id = _clean_text(payload.get("turn_id"))
    if not session or not turn_id:
        return None
    record = {
        "runtime": "codex",
        "source": "typed",
        "session": session,
        "item": item,
        "at": repo.now(),
        "consumed": False,
        "target": parsed["target"],
        "choice": parsed["choice"],
        "tool": parsed["tool"],
    }
    return _write_exchange(top, marker("codex", session, turn_id), record)


def record_antigravity_exchange(
    top: Path,
    session: str,
    event: str,
    exchanges: tuple[dict[str, Any], ...],
    *,
    item: str = "",
) -> Path | None:
    """Record resolve-eligible Antigravity ask_question exchanges."""
    if _is_non_owner_caller():
        return None
    clean_session = _clean_text(session)
    clean_event = _clean_text(event)
    if not clean_session or not clean_event or not exchanges:
        return None
    last: Path | None = None
    single = len(exchanges) == 1
    for idx, ex in enumerate(exchanges):
        if not is_resolve_question(ex):
            continue
        multi = ex.get("is_multi_select")
        if multi is not None and multi is not False:
            continue
        raw_options = _option_labels(ex.get("options"))
        options = _canonical_option_labels(ex.get("options"))
        answer = _clean_text(ex.get("answer"))
        if not options or not answer or answer == "User Skipped" or answer not in raw_options:
            continue
        record = {
            "runtime": "antigravity",
            "source": "tool",
            "session": clean_session,
            "item": item,
            "at": repo.now(),
            "consumed": False,
            "tool": ANTIGRAVITY_TOOL,
            "id": "",
            "question": _clean_text(ex.get("question")),
            "options": options,
            "answer": normalize_choice(answer),
        }
        ev = clean_event if single else f"{clean_event}:{idx}"
        written = _write_exchange(top, marker("antigravity", clean_session, ev), record)
        if written is not None:
            last = written
    return last


def _slack_ts_iso(value: object) -> str:
    raw = _clean_text(value)
    match = _SLACK_TS.fullmatch(raw)
    if not match:
        return ""
    seconds = int(match.group(1))
    if seconds <= 0:
        return ""
    micros = int((match.group(2) or "").ljust(6, "0")[:6])
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).replace(microsecond=micros).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def record_slack_message(top: Path, receipt: dict[str, Any], *, thread_item: str = "") -> Path | None:
    """Record an owner forge-slack resolve reply."""
    if not isinstance(receipt, dict):
        return None
    parsed = parse_slack_resolve(receipt.get("text"), thread_item=thread_item)
    if not parsed:
        return None
    ts_raw = _clean_text(receipt.get("ts"))
    answer_at = _slack_ts_iso(ts_raw)
    if not answer_at:
        return None
    channel = _clean_text(receipt.get("channel"))
    event_id = _clean_text(receipt.get("event_id")) or ts_raw
    sender = _clean_text(receipt.get("sender"))
    if not event_id or not sender:
        return None
    record = {
        "runtime": "slack", "source": "slack", "session": channel, "item": "", "at": answer_at,
        "consumed": False, "target": parsed["target"], "choice": parsed["choice"], "tool": parsed["tool"],
        "channel": channel, "event_id": event_id, "sender": sender, "ts": ts_raw,
        "thread_ts": _clean_text(receipt.get("thread_ts")),
    }
    return _write_exchange(top, marker("slack", channel or "slack", event_id), record)


def _active_session(host: str) -> str:
    if host == "antigravity":
        return _clean_text(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
    if host == "codex":
        return _clean_text(os.environ.get("CODEX_THREAD_ID"))
    if host == "claude":
        return _clean_text(os.environ.get("CLAUDE_CODE_SESSION_ID"))
    return ""


def _terminal_fallback() -> bool:
    blocked = ("ANTIGRAVITY_CONVERSATION_ID", "CLAUDECODE", "CODEX_THREAD_ID", "FORGE_WORKER", "FORGE_RUNNER")
    return (not any(os.environ.get(name) for name in blocked)
            and sys.stdin.isatty() and sys.stdout.isatty())


def verify_resolve(
    top: Path,
    target: str,
    choice: str,
    *,
    kind: str = "review",
    stop_at: str | None = None,
    can_split: bool = True,
    stop_tool: str = "",
    tool: str = "",
    title: str = "",
    rel: str = "",
    identity: str = "",
) -> dict[str, Any] | None:
    """Verify a resolve choice against host question-tool, Codex typed, terminal, or Slack proof."""
    if _terminal_fallback():
        return None
    host = active_host()
    is_worker = os.environ.get("FORGE_WORKER") == "1" or os.environ.get("FORGE_RUNNER") == "1"
    session = _active_session(host) if host else ""
    dest = (tool or SWITCH_WORKER.get((stop_tool or "claude").lower(), "claude")).lower() if kind == "stuck" else ""
    current_stop = {"target": target, "kind": kind, "title": title, "rel": rel, "identity": identity,
                    "can_split": can_split, "stop_tool": (stop_tool or "").lower(), "stop_at": stop_at}
    pending = _pending_stops(top, fallback_stop=current_stop)
    candidates: list[tuple[float, str, Path, dict[str, Any], bool]] = []
    ambiguous = False
    conflict_note = ""
    conflict_key: tuple[float, str] = (-1.0, "")
    for store in _resolve_stores(top):
        if not store.is_dir():
            continue
        for path in sorted(store.glob("*.json")):
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict) or rec.get("consumed"):
                continue
            runtime = _clean_text(rec.get("runtime"))
            source = _clean_text(rec.get("source"))
            if source == "tool":
                eligible = (not is_worker and bool(host) and runtime == host and bool(session)
                            and _clean_text(rec.get("session")) == session)
                matched = [s for s in pending if _tool_record_matches_stop(rec, s, pending)]
            elif source == "typed":
                eligible = (not is_worker and host == "codex" and runtime == "codex" and bool(session)
                            and _clean_text(rec.get("session")) == session)
                matched = [s for s in pending if _typed_or_slack_matches_stop(rec, s)]
            elif source == "slack" or runtime == "slack":
                eligible = True
                matched = [s for s in pending if _typed_or_slack_matches_stop(rec, s)]
            else:
                continue
            if rec.get("ambiguous"):
                if eligible and any(_same_stop(s, target, kind, identity) for s in matched):
                    ambiguous = True
                continue
            if len(matched) > 1:
                _mark_ambiguous(path, rec)
                if eligible and any(_same_stop(s, target, kind, identity) for s in matched):
                    ambiguous = True
                continue
            if len(matched) != 1 or not _same_stop(matched[0], target, kind, identity):
                if (eligible and source == "tool" and _is_fresh(rec.get("at"), stop_at)
                        and (canon_opts := _canonical_option_labels(rec.get("options"))) is not None
                        and frozenset(canon_opts) in _valid_option_sets(kind, can_split=can_split, stop_tool=stop_tool)):
                    key = (_parse_at(rec.get("at"), 0.0), path.name)
                    if key >= conflict_key:
                        conflict_key = key
                        conflict_note = _tool_mismatch_reason(rec, current_stop, pending, matched)
                continue
            candidates.append((_parse_at(rec.get("at"), 0.0), path.name, path, rec, eligible))
    if not candidates:
        msg = ("the recorded answer matches more than one open stop; identify this stop explicitly." if ambiguous
               else conflict_note or _missing_exchange_reason(top, host, session))
        repo.refuse(_refusal_message(target, kind, msg, can_split=can_split, stop_tool=stop_tool, title=title, tool=tool))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, _, path, latest, latest_eligible = candidates[0]
    if not latest_eligible:
        if any(item[4] for item in candidates[1:]):
            msg = "a newer verified owner answer in another session supersedes the earlier choice; resolve from that session."
        elif not session:
            label = host or "host"
            msg = f"a matching owner answer exists, but no active {label} session id is set in this shell to verify it."
        else:
            msg = "a matching owner answer was recorded in another session; reply in this session or resolve from that session."
        repo.refuse(_refusal_message(target, kind, msg, can_split=can_split, stop_tool=stop_tool, title=title, tool=tool))
    source = _clean_text(latest.get("source"))
    runtime = _clean_text(latest.get("runtime"))
    if source == "tool":
        got_choice, got_dest = _answer_to_choice(kind, _clean_text(latest.get("answer")))
    else:
        got_choice = _clean_text(latest.get("choice")).lower()
        got_dest = (_clean_text(latest.get("tool")) or SWITCH_WORKER.get((stop_tool or "claude").lower(), "claude")).lower() if got_choice == "switch" else ""
    if got_choice != choice:
        repo.refuse(_refusal_message(
            target, kind,
            f"the owner's latest recorded answer is '{got_choice or latest.get('answer')}', not '{choice}'.",
            can_split=can_split, stop_tool=stop_tool, title=title, tool=tool,
        ))
    if kind == "stuck" and choice == "switch" and got_dest != dest:
        repo.refuse(_refusal_message(
            target, kind,
            f"the owner's latest recorded switch destination is '{got_dest}', not '{dest}'.",
            can_split=can_split, stop_tool=stop_tool, title=title, tool=tool,
        ))
    return {"path": path, "source": source, "runtime": runtime}


def consume_resolve(top: Path, receipt: dict[str, Any] | Path | None, **kwargs: Any) -> None:
    """Strip a verified resolve exchange to a minimal replay stub after commit."""
    path: Path | None = None
    if isinstance(receipt, Path):
        path = receipt
    elif isinstance(receipt, dict) and isinstance(receipt.get("path"), (str, Path)):
        path = Path(receipt["path"])
    if path is None or not path.is_file():
        return
    try:
        path.write_text(json.dumps({"consumed": True, "at": repo.now()}, sort_keys=True) + "\n", encoding="utf-8")
    except OSError:
        return

