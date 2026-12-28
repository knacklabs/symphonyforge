"""Slack startup cursor loading and history catch-up helpers for slack_transport."""
from __future__ import annotations

from collections import OrderedDict
from decimal import Decimal
import json
from pathlib import Path
from typing import Any
from collections.abc import Callable

from forge.state import slack_platform
from forge.workflows import slack_post


def load_startup_state(
    cursor_path: Path,
    delivered_path: Path,
    init_projects: dict,
    *,
    read_cursors: Callable[[Path], dict[str, str]],
    parse_ts: Callable[[str], Decimal | None],
    logger: Any,
) -> tuple[dict[str, str], dict[str, Decimal], dict[str, dict[str, str]], OrderedDict, OrderedDict[tuple[str, str], None]]:
    """Read saved cursors and unpruned delivered wakes into dedup caches at listener startup."""
    seen: OrderedDict[str, None] = OrderedDict()
    seen_ts: OrderedDict[tuple[str, str], None] = OrderedDict()
    try:
        cursors = read_cursors(cursor_path)
    except (OSError, ValueError):
        cursors = {}
        logger.warning("Could not read Slack cursor file; starting with empty catch-up cursors.")
    startup_cursors: dict[str, Decimal] = {
        ch: parsed for ch, ts in cursors.items() if (parsed := parse_ts(ts)) is not None
    }
    outstanding_seen: dict[str, dict[str, str]] = {}
    if slack_platform.lstat_if_exists(delivered_path) is not None:
        try:
            with slack_platform.open_private_read(delivered_path, binary=True) as stream:
                raw_delivered = json.load(stream)
        except (OSError, ValueError):
            raw_delivered = {}
            logger.warning("Could not read Slack delivered-wake file; starting with empty dedup cache.")
        if isinstance(raw_delivered, dict):
            for ch, entries in raw_delivered.items():
                if ch not in init_projects or not isinstance(entries, dict):
                    continue
                floor = startup_cursors.get(ch)
                kept: dict[str, str] = {}
                for ts, ev_id in entries.items():
                    parsed = parse_ts(ts) if isinstance(ts, str) else None
                    if parsed is None or (floor is not None and parsed <= floor):
                        continue
                    kept[ts] = ev_id if isinstance(ev_id, str) else ""
                    seen_ts[(ch, ts)] = None
                    if isinstance(ev_id, str) and ev_id:
                        seen[ev_id] = None
                if kept:
                    outstanding_seen[ch] = kept
    return cursors, startup_cursors, outstanding_seen, seen, seen_ts


def _seed_channel_baseline(
    state: Any,
    history_fn: Any,
    channel: str,
    pass_gen: int,
) -> tuple[bool, bool]:
    """Initialize a channel's catch-up cursor when none has been persisted yet."""
    try:
        response = history_fn(channel=channel, limit=1)
    except Exception as err:
        code = slack_post._error_code(err)
        detail = f" ({code})" if code else f" ({type(err).__name__})"
        state.logger.warning("Slack history catch-up failed for channel %s%s.", channel, detail)
        with state.lock:
            if state.cursors.get(channel) is None:
                state.cursors[channel] = state.connect_ts
                return True, False
        return False, False
    if hasattr(response, "get") and not response.get("ok", True):
        code = response.get("error")
        detail = f" ({code})" if isinstance(code, str) and code else ""
        state.logger.warning("Slack history catch-up failed for channel %s%s.", channel, detail)
        with state.lock:
            if state.cursors.get(channel) is None:
                state.cursors[channel] = state.connect_ts
                return True, False
        return False, False
    raw_messages = response.get("messages") if hasattr(response, "get") else None
    if not isinstance(raw_messages, list):
        with state.lock:
            if state.cursors.get(channel) is None:
                state.cursors[channel] = state.connect_ts
                return True, False
        return False, False
    baseline = "0"
    for msg in raw_messages:
        if isinstance(msg, dict) and isinstance(msg.get("ts"), str):
            baseline = state.newer_ts(baseline, msg["ts"]) or baseline
    delivered_changed = False
    with state.lock:
        if state.conn_gen == pass_gen:
            hw = state.live_high_water.get(channel)
            hw_ts = hw[1] if hw is not None and hw[0] == pass_gen else None
            target_ts = state.newer_ts(baseline, hw_ts) or baseline
            state.cursors[channel] = target_ts
            state.catchup_needed.discard(channel)
            if state.prune_outstanding_locked(channel, target_ts):
                delivered_changed = True
        else:
            state.cursors[channel] = baseline
    return True, delivered_changed


def _fetch_channel_history(
    state: Any,
    history_fn: Any,
    channel: str,
    cursor_ts: str,
    cursor_parsed: Decimal,
    *,
    limit: int,
) -> dict[str, tuple[Decimal, dict]] | None:
    """Paginate conversations.history after cursor_ts; return None on stop or API failure."""
    by_ts: dict[str, tuple[Decimal, dict]] = {}
    page_cursor: str | None = None
    page_latest: str | None = None
    seen_page_cursors: set[str] = set()
    seen_latest: set[Decimal] = set()
    while True:
        if state.stop.is_set():
            return None
        call_kwargs: dict[str, object] = {
            "channel": channel, "oldest": cursor_ts, "inclusive": False, "limit": limit,
        }
        if page_cursor is not None:
            call_kwargs["cursor"] = page_cursor
        elif page_latest is not None:
            call_kwargs["latest"] = page_latest
        try:
            response = history_fn(**call_kwargs)
        except Exception as err:
            code = slack_post._error_code(err)
            detail = f" ({code})" if code else f" ({type(err).__name__})"
            state.logger.warning("Slack history catch-up failed for channel %s%s.", channel, detail)
            return None
        if hasattr(response, "get") and not response.get("ok", True):
            code = response.get("error")
            detail = f" ({code})" if isinstance(code, str) and code else ""
            state.logger.warning("Slack history catch-up failed for channel %s%s.", channel, detail)
            return None
        raw_messages = response.get("messages") if hasattr(response, "get") else None
        if not isinstance(raw_messages, list):
            return None
        latest_bound = state.parse_ts(page_latest) if page_latest is not None else None
        page_min_parsed: Decimal | None = None
        page_min_ts: str | None = None
        for msg in raw_messages:
            if not isinstance(msg, dict):
                continue
            msg_ts = msg.get("ts")
            parsed = state.parse_ts(msg_ts) if isinstance(msg_ts, str) else None
            if parsed is None or parsed <= cursor_parsed:
                continue
            if latest_bound is not None and parsed >= latest_bound:
                continue
            by_ts.setdefault(msg_ts, (parsed, msg))
            if page_min_parsed is None or parsed < page_min_parsed:
                page_min_parsed = parsed
                page_min_ts = msg_ts
        has_more = bool(response.get("has_more")) if hasattr(response, "get") else False
        if not has_more:
            return by_ts
        meta = response.get("response_metadata") if hasattr(response, "get") else None
        next_cursor = meta.get("next_cursor") if isinstance(meta, dict) else None
        if isinstance(next_cursor, str) and next_cursor and next_cursor not in seen_page_cursors:
            seen_page_cursors.add(next_cursor)
            page_cursor = next_cursor
            page_latest = None
            continue
        if (page_min_parsed is not None and page_min_ts is not None
                and page_min_parsed > cursor_parsed and page_min_parsed not in seen_latest):
            seen_latest.add(page_min_parsed)
            page_cursor = None
            page_latest = page_min_ts
            continue
        state.logger.warning(
            "Slack history catch-up stopped early for channel %s (incomplete pagination).", channel,
        )
        return None


def catchup_channels(state: Any, pass_gen: int, *, limit: int) -> None:
    """Catch up missed messages across all configured channels and persist updated cursors."""
    history_fn = getattr(state.web_client, "conversations_history", None)
    if not callable(history_fn):
        with state.lock:
            if state.conn_gen == pass_gen:
                state.catchup_needed.clear()
        return
    updated = False
    delivered_changed = False
    for channel in list(state.routing["projects"]):
        if state.stop.is_set():
            return
        with state.lock:
            cursor_ts = state.cursors.get(channel)
        cursor_parsed = state.parse_ts(cursor_ts) if cursor_ts is not None else None
        if cursor_parsed is None:
            ch_updated, ch_delivered = _seed_channel_baseline(state, history_fn, channel, pass_gen)
            updated = updated or ch_updated
            delivered_changed = delivered_changed or ch_delivered
            continue
        by_ts = _fetch_channel_history(state, history_fn, channel, cursor_ts, cursor_parsed, limit=limit)
        if by_ts is None:
            if state.stop.is_set():
                return
            continue
        candidates = sorted(
            ((parsed, msg_ts, msg) for msg_ts, (parsed, msg) in by_ts.items()),
            key=lambda item: item[0],
        )
        max_history_ts = cursor_ts
        for _parsed, msg_ts, msg in candidates:
            if state.stop.is_set():
                return
            enriched = {**msg, "channel": channel}
            enriched.setdefault("type", "message")
            state.process_message(enriched, f"history:{channel}:{msg_ts}", from_history=True)
            max_history_ts = state.newer_ts(max_history_ts, msg_ts) or max_history_ts
        with state.lock:
            if state.conn_gen == pass_gen:
                hw = state.live_high_water.get(channel)
                hw_ts = hw[1] if hw is not None and hw[0] == pass_gen else None
                target_ts = state.newer_ts(max_history_ts, hw_ts) or max_history_ts
                state.catchup_needed.discard(channel)
            else:
                target_ts = max_history_ts
            if target_ts is not None and state.cursors.get(channel) != target_ts:
                state.cursors[channel] = target_ts
                updated = True
            if state.prune_outstanding_locked(channel, target_ts):
                delivered_changed = True
    if updated:
        with state.lock:
            snapshot = dict(state.cursors)
        state.persist_cursors(snapshot)
    if delivered_changed:
        with state.lock:
            deliv_snapshot = {c: dict(v) for c, v in state.outstanding_seen.items() if v}
        state.persist_delivered(deliv_snapshot)
