"""Stop discovery, option validation, and resolve-exchange matching helpers."""
from __future__ import annotations

import hashlib
import json
import re
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from forge import __version__
from forge.workflows import repo_runtime as repo
from forge.workflows.read_notes import _stop_instruction, resolve_id


REVIEW_OPTIONS: dict[str, str] = {
    "One more round": "more",
    "Split": "split",
    "Accept": "accept",
}


STUCK_OPTIONS: dict[str, str] = {
    "Switch to Claude": "switch",
    "Switch to Codex": "switch",
    "Switch to Antigravity": "switch",
    "Keep Claude for one more round": "same",
    "Keep Codex for one more round": "same",
    "Keep Antigravity for one more round": "same",
    "Narrow": "narrow",
    "Split": "split",
}


SWITCH_WORKER: dict[str, str] = {"claude": "codex", "codex": "claude", "antigravity": "claude"}


_BUILDERS = ("claude", "codex", "antigravity")


_RESOLVE_OPTION_SETS: frozenset[frozenset[str]] = frozenset({
    frozenset({"One more round", "Split", "Accept"}),
    frozenset({"One more round", "Accept"}),
    *(
        frozenset({f"Switch to {other.title()}", f"Keep {current.title()} for one more round", "Narrow", *extra})
        for current in _BUILDERS
        for other in _BUILDERS
        if other != current
        for extra in ((), ("Split",))
    ),
})


def _clean_text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _parse_at(value: object, fallback: float) -> float:
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except ValueError:
            pass
    return fallback


def _record_matches_pending(rec: dict[str, Any], pending: list[dict[str, Any]]) -> list[dict[str, Any]]:
    source = _clean_text(rec.get("source"))
    if source == "tool":
        return [s for s in pending if _tool_record_matches_stop(rec, s, pending)]
    if source in ("typed", "slack") or _clean_text(rec.get("runtime")) == "slack":
        return [s for s in pending if _typed_or_slack_matches_stop(rec, s)]
    return []


def _is_multi_target_question(rec: dict[str, Any], pending: list[dict[str, Any]]) -> bool:
    if _clean_text(rec.get("source")) != "tool" or len(pending) < 2:
        return False
    rec_id = _clean_text(rec.get("id"))
    id_stops = {i for i, s in enumerate(pending) if rec_id and rec_id.startswith("resolve_") and _stop_id_matches(rec_id, s)}
    rec_item = _clean_text(rec.get("item"))
    id_non_checkout = bool(id_stops) and all(pending[i]["kind"] in ("read", "signoff") for i in id_stops)
    cwd_stops = set() if id_non_checkout else {
        i for i, s in enumerate(pending)
        if rec_item and s["kind"] in ("review", "stuck") and _target_matches(rec_item, s["target"])
    }
    bound_stops = id_stops | cwd_stops
    if len({pending[i]["target"].strip().lower() for i in bound_stops}) > 1:
        return True
    question = _clean_text(rec.get("question"))
    if not question:
        return False
    q_low = _norm_rel(question.lower())
    m = re.match(r"^how should forge handle\s+(.+?)\s*\?*$", q_low)
    subject = _norm_name(m.group(1)) if m else None
    text = subject if subject is not None else q_low
    exact_title_stops = (
        {i for i, s in enumerate(pending) if subject in _stop_names(s)[1]}
        if subject is not None else set()
    )
    if (
        exact_title_stops
        and len({pending[i]["target"].strip().lower() for i in exact_title_stops}) == 1
        and not (bound_stops - exact_title_stops)
        and not any(
            subject == ident
            for i, s in enumerate(pending)
            if i not in exact_title_stops
            for ident in _stop_idents(s)
        )
    ):
        return False
    rel_stops = {
        i for i, s in enumerate(pending)
        if s.get("rel") and _contains_ident(text, _norm_rel(_clean_text(s["rel"]).lower()))
    }
    text_stops = {
        i for i, s in enumerate(pending)
        if any(_contains_ident(text, ident) for ident in _stop_idents(s))
    }
    distinct_rels = {_norm_rel(_clean_text(pending[i]["rel"]).lower()) for i in rel_stops}
    if len(distinct_rels) > 1 or len({pending[i]["target"].strip().lower() for i in (bound_stops | text_stops)}) > 1:
        return True
    title_text = _strip_doc_paths(text, pending)
    exact_titles = (
        {t for s in pending for t in _stop_names(s)[1] if subject == t}
        if subject is not None else set()
    )
    def _matched_titles(stop: dict[str, Any]) -> set[str]:
        return {
            t for t in _stop_names(stop)[1]
            if not (exact_titles and t not in exact_titles and any(t in ex for ex in exact_titles))
            and _contains_phrase(title_text, t)
        }
    matched_by_idx = {i: titles for i, s in enumerate(pending) if (titles := _matched_titles(s))}
    if rel_stops:
        rel_titles = {t for i in rel_stops for t in _stop_names(pending[i])[1]}
        if any(i not in rel_stops and (titles - rel_titles) for i, titles in matched_by_idx.items()):
            return True
    if not bound_stops:
        return len(text_stops | set(matched_by_idx)) > 1
    if len(bound_stops) == 1:
        bound_titles = _stop_names(pending[next(iter(bound_stops))])[1]
        return any(i not in bound_stops and (titles - bound_titles) for i, titles in matched_by_idx.items())
    matched_bound = {i: titles for i, titles in matched_by_idx.items() if i in bound_stops}
    if len(matched_bound) > 1 and any(
        titles - _stop_names(pending[j])[1] for i, titles in matched_bound.items() for j in matched_bound if j != i
    ):
        return True
    known_titles = {t for i in (matched_bound or bound_stops) for t in _stop_names(pending[i])[1]}
    return any(i not in bound_stops and (titles - known_titles) for i, titles in matched_by_idx.items())


def _option_labels(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    labels: list[str] = []
    for option in raw:
        text = _clean_text(option.get("label") if isinstance(option, dict) else option)
        if text:
            labels.append(text)
    return labels


def _target_matches(candidate: str, target: str) -> bool:
    cand, tgt = _clean_text(candidate), _clean_text(target)
    if not cand or not tgt:
        return False
    if tgt == "client-signoff" or tgt.startswith(("docs/", "plans/")):
        return cand == tgt
    if "/" in tgt or (tgt.isupper() and tgt.replace("-", "").replace("_", "").isalnum()):
        return cand.lower() == tgt.lower()
    return cand == tgt


def _valid_option_sets(kind: str, *, can_split: bool, stop_tool: str = "") -> frozenset[frozenset[str]]:
    if kind in ("review", "read", "signoff"):
        return frozenset({frozenset({"One more round", "Split", "Accept"} if can_split else {"One more round", "Accept"})})
    current = (stop_tool or "claude").lower()
    extra = ("Split",) if can_split else ()
    return frozenset(
        frozenset({f"Switch to {other.title()}", f"Keep {current.title()} for one more round", "Narrow", *extra})
        for other in _BUILDERS
        if other != current
    )


def _valid_choices(kind: str, *, can_split: bool) -> set[str]:
    if kind in ("review", "read", "signoff"):
        return {"more", "split", "accept"} if can_split else {"more", "accept"}
    return {"switch", "same", "narrow", "split"} if can_split else {"switch", "same", "narrow"}


def _is_fresh(rec_at: object, stop_at: str | None) -> bool:
    if not stop_at:
        return True
    stop_ts = _parse_at(stop_at, -1.0)
    if stop_ts < 0:
        return True
    rec_ts = _parse_at(rec_at, -1.0)
    return rec_ts >= stop_ts


def _read_title(path: Path, body: str, fallback: str) -> str:
    from forge.workflows import read_notes
    heading = re.search(r"^# (.+)$", body, re.M)
    return read_notes.plain(heading[1]) if heading else fallback


def read_identity(rel: str, record: dict[str, Any]) -> str:
    """Return a stable identity for one independent cold-read stop."""
    raw = f"{rel}\0{record.get('read_hash') or ''}\0{record.get('read_at') or ''}\0{record.get('round') or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def signoff_identity(saved: dict[str, Any]) -> str:
    """Return a stable identity for one independent client sign-off stop."""
    wait = saved.get("owner_wait") or {}
    rev = json.dumps(saved.get("review") or {}, sort_keys=True)
    raw = f"{wait.get('wait_id') or ''}\0{wait.get('at') or ''}\0{rev}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _split_fix(state: dict[str, Any]) -> bool:
    return bool(state.get("split_fix") or (state.get("stacked_on") and
                state.get("why", "").startswith(("Review findings split from ", "Sign-off findings: "))))


def _pending_stops(top: Path, fallback_stop: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    from forge.git.item_records import merged as item_merged
    from forge.workflows import plan_records, proof, read_notes

    try:
        trees = sorted(set(plan_records.worktrees(top).values()) | {top})
    except (repo.Refused, OSError):
        trees = [top]
    try:
        landed = plan_records.landed_ref(top)
    except (repo.Refused, OSError):
        landed = ""
    seen: dict[tuple[str, ...], dict[str, Any]] = {}
    for tree in trees:
        read_files = [notes for folder in ("specs", "decisions", "stories")
                      for notes in sorted((tree / "docs" / folder).glob("*.read.md"))]
        cfg = repo.DEFAULTS
        if read_files and (tree / "forge.toml").is_file():
            try:
                cfg = repo.config(tree)
            except repo.Refused:
                cfg = repo.DEFAULTS
        for state_file in (*sorted((tree / ".factory" / "fixes").glob("*.json")),
                           *sorted((tree / ".factory" / "stories").glob("*/tasks/*.json"))):
            try:
                state = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if state.get("status") == "merged":
                continue
            stop = state.get("stop")
            if not isinstance(stop, dict) or (stop.get("choice") and stop.get("by") != "default"):
                continue
            if "question" in stop:
                if stop.get("predicted_files"):
                    continue
                skind = "stuck"
            else:
                skind = "review"
            if state_file.parent.name == "fixes":
                sitem = state_file.stem
                if landed and item_merged(landed, sitem, top):
                    continue
                stitle = read_notes.plain(state.get("why", "")) or sitem
            else:
                skey = state_file.parent.parent.name
                sitem = f"{skey}/{state_file.stem}"
                if landed and item_merged(landed, sitem, top):
                    continue
                stitle = read_notes.plain(state.get("title", "") or state.get("why", "")) or ""
                if not stitle:
                    try:
                        _, _, row = proof.task(tree, sitem)
                        plan = (tree / "plans" / f"{skey}.md").read_text(encoding="utf-8")
                        story_title = re.search(r"^# (.+)$", plan, re.M)
                        stitle = (f"{story_title[1]}: {row.get('name', '')}"
                                  if story_title else row.get("name", "")) or sitem
                    except Exception:
                        stitle = sitem
            key = (sitem, skind)
            entry = {"target": sitem, "kind": skind, "title": stitle, "identity": "",
                     "can_split": not _split_fix(state), "stop_tool": _clean_text(stop.get("tool")).lower(),
                     "stop_at": stop.get("at")}
            if key not in seen or (entry["stop_at"] or "") > (seen[key]["stop_at"] or ""):
                seen[key] = entry
        for notes in read_files:
            doc = notes.with_name(notes.name.removesuffix(".read.md") + ".md")
            if not doc.is_file():
                continue
            try:
                record, findings = read_notes._record(notes.read_text(encoding="utf-8"))
                if not read_notes.legacy_stop(record, findings, cfg["cold_read_rounds"]):
                    continue
                _, body = read_notes._record(doc.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            sitem, rel = doc.stem, doc.relative_to(tree).as_posix()
            ident = read_identity(rel, record)
            key = ("read", rel, ident)
            if key not in seen:
                seen[key] = {"target": sitem, "kind": "read", "rel": rel, "identity": ident,
                             "title": _read_title(doc, body, sitem), "can_split": True,
                             "stop_tool": "", "stop_at": record.get("read_at")}
        signoff_file = tree / ".factory" / "client-signoff.json"
        if signoff_file.is_file():
            try:
                saved = json.loads(signoff_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                saved = {}
            if isinstance(saved, dict) and saved.get("stop"):
                ident = signoff_identity(saved)
                key = ("signoff", "client-signoff", ident)
                if key not in seen:
                    seen[key] = {"target": "client-signoff", "kind": "signoff", "identity": ident,
                                 "title": "Client sign-off", "can_split": True, "stop_tool": "",
                                 "stop_at": (saved.get("owner_wait") or {}).get("at")}
    if fallback_stop:
        fkind = fallback_stop["kind"]
        fident = fallback_stop.get("identity") or ""
        if fkind == "read":
            fkey: tuple[str, ...] = ("read", fallback_stop.get("rel") or "", fident)
        elif fkind == "signoff":
            fkey = ("signoff", "client-signoff", fident)
        else:
            fkey = (fallback_stop["target"], fkind)
        if fkey not in seen:
            seen[fkey] = fallback_stop
    return list(seen.values())


def _norm_rel(text: str) -> str:
    return re.sub(r"(?<![a-zA-Z0-9._/-])(?:\./)+(?=[a-zA-Z0-9_])", "", text.replace("\\", "/"))


def _norm_name(text: str) -> str:
    return _clean_text(text).lower().rstrip(".?!").strip()


def _ident_pattern(ident: str) -> str:
    return rf"(?<![a-z0-9._/-]){re.escape(ident.lower())}(?![a-z0-9_/-]|\.[a-z0-9_/-])"


def _contains_ident(text: str, ident: str) -> bool:
    return bool(text and ident and re.search(_ident_pattern(ident), text))


def _contains_phrase(text: str, phrase: str) -> bool:
    return bool(text and phrase and re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", text))


def _stop_idents(stop: dict[str, Any]) -> list[str]:
    rel = _norm_rel(_clean_text(stop.get("rel")).lower())
    tgt = _clean_text(stop.get("target")).lower()
    return [rel, tgt] if rel and tgt and rel != tgt else ([rel] if rel else ([tgt] if tgt else []))


def _stop_target_matches(candidate: str, stop: dict[str, Any]) -> bool:
    raw = _clean_text(candidate).replace("\\", "/")
    rel = _norm_rel(_clean_text(stop.get("rel")))
    return _target_matches(raw, stop["target"]) or bool(rel and _target_matches(_norm_rel(raw), rel))


def _stop_id_matches(rec_id: str, stop: dict[str, Any]) -> bool:
    rel = _norm_rel(_clean_text(stop.get("rel")))
    return bool(rec_id and (rec_id == resolve_id(stop["target"]) or (rel and rec_id == resolve_id(rel))))


_DOC_PATH = re.compile(r"(?<![a-z0-9._-])[a-z0-9._-]+(?:/[a-z0-9._-]+)+\.md(?![a-z0-9_/-]|\.[a-z0-9_/-])", re.I)


def _strip_doc_paths(text: str, pending: list[dict[str, Any]]) -> str:
    text = _DOC_PATH.sub(" ", _norm_rel(text))
    rels = sorted({_norm_rel(_clean_text(s.get("rel")).lower()) for s in pending if s.get("rel")}, key=len, reverse=True)
    for rel in rels:
        text = re.sub(_ident_pattern(rel), " ", text)
    return text


def _stop_names(stop: dict[str, Any]) -> tuple[set[str], set[str]]:
    tgt = stop["target"].strip().lower()
    titles: set[str] = set()
    title = _norm_name(stop.get("title") or "")
    if title:
        titles.add(title)
        if "/" in stop["target"] and ": " in title:
            story_name, task_name = (part.strip() for part in title.split(": ", 1))
            if task_name:
                titles.add(task_name)
                if story_name:
                    titles.add(f"{task_name} (part of {story_name})")
    return ({tgt} | titles), titles


def _same_stop(stop: dict[str, Any], target: str, kind: str, identity: str) -> bool:
    if stop["target"] != target or stop["kind"] != kind:
        return False
    return not identity or stop.get("identity") == identity


def _question_matches_stop(question: str, stop: dict[str, Any], pending: list[dict[str, Any]],
                           *, bound: bool = False) -> bool:
    if not question:
        return bound
    q_low = _norm_rel(question.lower().strip())
    m = re.match(r"^how should forge handle\s+(.+?)\s*\?*$", q_low)
    subject = _norm_name(m.group(1)) if m else None
    _, own_titles = _stop_names(stop)
    own_idents = _stop_idents(stop)
    own_ident = stop.get("identity") or ""

    if subject is not None:
        if subject in own_idents:
            return True
        other_idents = {
            oid
            for other in pending
            if not _same_stop(other, stop["target"], stop["kind"], own_ident)
            for oid in _stop_idents(other)
            if oid not in own_idents
        }
        if subject in other_idents:
            return False
        if subject in own_titles:
            return True
        for other in pending:
            if _same_stop(other, stop["target"], stop["kind"], own_ident):
                continue
            _, other_titles = _stop_names(other)
            if any(oid not in own_idents and _contains_ident(subject, oid) for oid in _stop_idents(other)):
                return False
            if subject in (other_titles - own_titles):
                return False
        return bound and subject in ("this stop", "this stuck item")

    title_text = _strip_doc_paths(q_low, pending)
    for other in pending:
        if _same_stop(other, stop["target"], stop["kind"], own_ident):
            continue
        _, other_titles = _stop_names(other)
        if any(oid not in own_idents and _contains_ident(q_low, oid) for oid in _stop_idents(other)):
            return False
        if any(_contains_phrase(title_text, ot) for ot in (other_titles - own_titles)):
            return False
    if any(_contains_ident(q_low, ident) for ident in own_idents):
        return True
    return any(_contains_phrase(title_text, nm) for nm in own_titles)


def _tool_record_matches_stop(rec: dict[str, Any], stop: dict[str, Any], pending: list[dict[str, Any]]) -> bool:
    if not _is_fresh(rec.get("at"), stop.get("stop_at")):
        return False
    options = frozenset(rec.get("options") or ())
    if options not in _valid_option_sets(stop["kind"], can_split=stop["can_split"], stop_tool=stop["stop_tool"]):
        return False
    rec_item = _clean_text(rec.get("item"))
    rec_id = _clean_text(rec.get("id"))
    if rec_id and rec_id.startswith("resolve_") and not _stop_id_matches(rec_id, stop):
        return False
    if rec_item and stop["kind"] in ("review", "stuck") and not _target_matches(rec_item, stop["target"]):
        return False
    bound = bool(rec_item and _target_matches(rec_item, stop["target"])) or _stop_id_matches(rec_id, stop)
    return _question_matches_stop(_clean_text(rec.get("question")), stop, pending, bound=bound)


def _typed_or_slack_matches_stop(rec: dict[str, Any], stop: dict[str, Any]) -> bool:
    if not _is_fresh(rec.get("at"), stop.get("stop_at")):
        return False
    rec_target = _clean_text(rec.get("target"))
    if not rec_target or not _stop_target_matches(rec_target, stop):
        return False
    rec_item = _clean_text(rec.get("item"))
    if rec_item and stop["kind"] in ("review", "stuck") and not _target_matches(rec_item, stop["target"]):
        return False
    return _clean_text(rec.get("choice")).lower() in _valid_choices(stop["kind"], can_split=stop["can_split"])


def _answer_to_choice(kind: str, answer: str) -> tuple[str, str]:
    """Return (choice, switch_dest) for a tool answer label."""
    if kind in ("review", "read", "signoff"):
        return REVIEW_OPTIONS.get(answer, ""), ""
    mapped = STUCK_OPTIONS.get(answer, "")
    if mapped == "switch" and answer.lower().startswith("switch to "):
        return "switch", answer[len("Switch to "):].strip().lower()
    return mapped, ""


def _tool_mismatch_reason(rec: dict[str, Any], stop: dict[str, Any], pending: list[dict[str, Any]], matched: list[dict[str, Any]]) -> str:
    target, rec_id, rec_item = stop["target"], _clean_text(rec.get("id")), _clean_text(rec.get("item"))
    if rec_id and rec_id.startswith("resolve_") and not _stop_id_matches(rec_id, stop):
        return f"the recorded answer's id '{rec_id}' does not match '{resolve_id(stop.get('rel') or target)}'."
    if rec_item and stop["kind"] in ("review", "stuck") and not _target_matches(rec_item, target):
        return f"the recorded answer was captured for item '{rec_item}', not '{target}'."
    if len(matched) == 1 and not _same_stop(matched[0], target, stop["kind"], stop.get("identity") or ""):
        return f"the recorded answer matched a different open stop '{matched[0]['target']}', not '{target}'."
    rec_question = _clean_text(rec.get("question"))
    bound = bool(rec_item and _target_matches(rec_item, target)) or _stop_id_matches(rec_id, stop)
    if not _question_matches_stop(rec_question, stop, pending, bound=bound):
        if not rec_question:
            return "the recorded answer has no prompt or item identifier matching this stop."
        expected = f"How should Forge handle {stop.get('title') or target}?"
        return f"the recorded prompt '{rec_question}' does not match '{expected}'."
    return "no fresh, unconsumed owner answer matches this stop."


def _has_approval_hook(path: Path, event: str | None = None) -> bool:
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else data
    if not isinstance(hooks, dict):
        return False
    groups = hooks.get(event) if event is not None else [g for vals in hooks.values() if isinstance(vals, list) for g in vals]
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


def _missing_prerequisite_note(top: Path, host: str, session: str) -> str:
    """Report missing hook, session, or version-pin prerequisites when no resolve exchange arrives."""
    base = "no fresh, unconsumed owner answer matches this stop"
    issues: list[str] = []
    if host == "codex":
        if not session:
            issues.append("no CODEX_THREAD_ID session is active")
        hooks_path = top / ".codex" / "hooks.json"
        if not hooks_path.is_file():
            issues.append(".codex/hooks.json is missing (run forge sync and trust the hooks with /hooks in Codex)")
        elif not _has_approval_hook(hooks_path, "UserPromptSubmit"):
            issues.append(".codex/hooks.json is missing the UserPromptSubmit approval hook (run forge sync and trust it with /hooks in Codex)")
        cfg_path = top / ".codex" / "config.toml"
        try:
            cfg_data = tomllib.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        except (OSError, tomllib.TOMLDecodeError):
            cfg_data = {}
        if not (isinstance(cfg_data.get("features"), dict) and cfg_data["features"].get("hooks") is True):
            issues.append(".codex/config.toml does not enable [features] hooks = true (run forge sync)")
    elif host == "claude":
        if not session:
            issues.append("no CLAUDE_CODE_SESSION_ID session is active")
        if not _has_approval_hook(top / ".claude" / "settings.json", "PostToolUse"):
            issues.append(".claude/settings.json is missing the PostToolUse approval hook (run forge sync)")
    elif host == "antigravity":
        if not session:
            issues.append("no ANTIGRAVITY_CONVERSATION_ID session is active")
        if not _has_approval_hook(top / ".agents" / "hooks.json"):
            issues.append(".agents/hooks.json is missing the approval hook (run forge sync)")
    try:
        pinned = _clean_text(repo.config(top).get("version"))
    except (repo.Refused, OSError):
        pinned = ""
    if pinned and pinned.removeprefix("v") != __version__:
        issues.append(f"forge.toml pins Forge {pinned}, but v{__version__} is installed")
    return f"{base} ({'; '.join(issues)})." if issues else f"{base}."


def _refusal_message(target: str, kind: str, reason: str, *, can_split: bool, stop_tool: str = "", title: str = "", tool: str = "") -> tuple[str, str]:
    if kind == "stuck":
        current = (stop_tool or "claude").lower()
        req = tool.lower()
        other = req if req in _BUILDERS and req != current else SWITCH_WORKER.get(current, "claude")
        options = [f"Switch to {other.title()}", f"Keep {current.title()} for one more round", "Narrow",
                   *(["Split"] if can_split else [])]
        codex_choices = "switch|same|narrow|split" if can_split else "switch|same|narrow"
        prompt = f"How should Forge handle {title}?" if title else "How should Forge handle this stuck item?"
        route = _stop_instruction(prompt, options, target=target, codex_choices=codex_choices, switch_note=True)
        tool_flag = f" --tool {req}" if req in _BUILDERS else ""
        cmd = f'forge close {target} --resolve <{codex_choices}>{tool_flag} --reason "<human\'s choice>"'
    else:
        options = ["One more round", "Split", "Accept"] if can_split else ["One more round", "Accept"]
        codex_choices = "more|split|accept" if can_split else "more|accept"
        prompt = f"How should Forge handle {title}?" if title else "How should Forge handle this stop?"
        route = _stop_instruction(prompt, options, target=target, codex_choices=codex_choices)
        if kind == "read":
            cmd = f'forge read {target} --resolve <accept|more|split> --reason "<human\'s choice>"'
        elif kind == "signoff":
            cmd = 'forge decision accept client-signoff --by "<name>" --resolve <accept|more|split> --reason "<human\'s choice>"'
        else:
            cmd = f'forge close {target} --resolve <{codex_choices}> --reason "<human\'s choice>"'
    slack_fmt = f"resolve {target} <{codex_choices}>"
    return (
        f"Cannot verify owner's resolve choice for {target}: {reason}\n"
        f"{route}\n"
        f"Or have the owner run the command directly in their own interactive terminal, "
        f"or reply via forge-slack with `resolve <target> <choice>` (for this stop: `{slack_fmt}`).",
        cmd,
    )

