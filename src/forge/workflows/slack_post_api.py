"""Slack Web API client, channel roster discovery, guest checks, reactions and posting."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import http.client
import logging
import re
from typing import Any

CHANNEL_ERRORS = frozenset({"channel_not_found", "not_in_channel", "is_archived"})
AUTH_ERRORS = frozenset({"invalid_auth", "not_authed", "token_revoked", "account_inactive", "missing_scope"})


def _rejection_message(code: Any) -> str:
    detail = f" ({code})" if isinstance(code, str) and code else ""
    if isinstance(code, str) and code in CHANNEL_ERRORS:
        action = "Check the configured channel in slack.toml and invite your Slack app to that channel, then retry."
    elif isinstance(code, str) and code in AUTH_ERRORS:
        action = "Check bot_token and chat:write permissions in slack.toml, then retry."
    else:
        action = "Check your Slack app, channel invite, and slack.toml settings, then retry."
    return f"Slack rejected the post{detail}. {action}"


REACTION_TIMEOUT = 3
_DISCOVERY_MAX_PAGES = 20
_VALID_PERSON_ID = re.compile(r"^[UW][A-Za-z0-9]+$")


def _scope_tip(channel: str, needed: Any = None) -> str:
    read_scope = "groups:read" if channel.startswith("G") else "channels:read"
    detail = f" ({needed})" if isinstance(needed, str) and needed else ""
    return (
        f"Tip: Slack app is missing scope{detail}; add {read_scope} and users:read "
        "(or groups:read for private channels) in Slack app settings and reinstall "
        "to auto-discover channel members."
    )


def _valid_person_name(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lstrip("@")
    if not cleaned or cleaned.split() != [cleaned] or ":" in cleaned or cleaned.lower() == "forge-all":
        return None
    return cleaned


def _candidate_person_names(user: Mapping[str, Any]) -> list[str]:
    profile = user.get("profile") if isinstance(user.get("profile"), Mapping) else {}
    candidates: list[str] = []
    seen: set[str] = set()

    def add(raw: Any) -> None:
        cleaned = _valid_person_name(raw)
        if cleaned is not None and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            candidates.append(cleaned)

    display = profile.get("display_name")
    add(display)
    add(profile.get("first_name"))
    for full in (display, profile.get("real_name"), user.get("real_name")):
        if isinstance(full, str) and full.strip():
            add(full.strip().split()[0])
    add(user.get("name"))
    return candidates


def merge_discovered_people(
    explicit: Mapping[str, str] | None,
    discovered: Mapping[str, str] | None,
) -> dict[str, str]:
    merged: dict[str, str] = {}
    seen_lower: set[str] = set()
    for name, uid in (explicit or {}).items():
        if isinstance(name, str) and isinstance(uid, str):
            merged[name] = uid
            seen_lower.add(name.lower())
    for name, uid in (discovered or {}).items():
        if isinstance(name, str) and isinstance(uid, str) and name.lower() not in seen_lower:
            merged[name] = uid
            seen_lower.add(name.lower())
    return merged


def discover_channel_roster(
    client: Any,
    channel: str,
) -> tuple[dict[str, str], list[dict[str, str]], str | None]:
    """Discover channel human members (name -> U...) and bot IDs (B0...) via Slack Web API."""
    from slack_sdk.errors import SlackApiError, SlackClientError

    members_fn = getattr(client, "conversations_members", None)
    users_info_fn = getattr(client, "users_info", None)
    if not callable(members_fn) or not callable(users_info_fn):
        return {}, [], None

    member_ids: list[str] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(_DISCOVERY_MAX_PAGES):
        kwargs: dict[str, Any] = {"channel": channel, "limit": 200}
        if cursor:
            kwargs["cursor"] = cursor
        try:
            resp = members_fn(**kwargs)
        except SlackApiError as error:
            if _error_code(error) == "missing_scope":
                needed = error.response.get("needed") if hasattr(error.response, "get") else None
                return {}, [], _scope_tip(channel, needed)
            return {}, [], None
        except (SlackClientError, OSError, http.client.HTTPException, ValueError):
            return {}, [], None
        if not hasattr(resp, "get") or not resp.get("ok", True):
            code = resp.get("error") if hasattr(resp, "get") else None
            if code == "missing_scope":
                needed = resp.get("needed") if hasattr(resp, "get") else None
                return {}, [], _scope_tip(channel, needed)
            return {}, [], None
        raw_members = resp.get("members")
        if isinstance(raw_members, list):
            for uid in raw_members:
                if (isinstance(uid, str) and _VALID_PERSON_ID.fullmatch(uid)
                        and uid != "USLACKBOT" and uid not in member_ids):
                    member_ids.append(uid)
        meta = resp.get("response_metadata")
        next_cursor = meta.get("next_cursor") if isinstance(meta, Mapping) else None
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    human_candidates: list[tuple[str, list[str]]] = []
    bots: list[dict[str, str]] = []
    seen_bots: set[str] = set()
    for uid in member_ids:
        try:
            resp = users_info_fn(user=uid)
        except SlackApiError as error:
            if _error_code(error) == "missing_scope":
                needed = error.response.get("needed") if hasattr(error.response, "get") else None
                return {}, [], _scope_tip(channel, needed)
            continue
        except (SlackClientError, OSError, http.client.HTTPException, ValueError):
            continue
        if not hasattr(resp, "get") or not resp.get("ok", True):
            code = resp.get("error") if hasattr(resp, "get") else None
            if code == "missing_scope":
                needed = resp.get("needed") if hasattr(resp, "get") else None
                return {}, [], _scope_tip(channel, needed)
            continue
        user = resp.get("user")
        if (not isinstance(user, Mapping) or user.get("deleted")
                or user.get("is_restricted") or user.get("is_ultra_restricted")):
            continue
        profile = user.get("profile") if isinstance(user.get("profile"), Mapping) else {}
        if user.get("is_bot"):
            bid = profile.get("bot_id") or user.get("bot_id")
            if isinstance(bid, str) and bid.startswith("B") and bid not in seen_bots:
                seen_bots.add(bid)
                bname = str(
                    profile.get("display_name") or user.get("real_name") or user.get("name") or bid
                ).strip()
                bots.append({"bot_id": bid, "user_id": uid, "name": bname or bid})
            continue
        cands = _candidate_person_names(user)
        if cands:
            human_candidates.append((uid, cands))

    first_counts: dict[str, int] = {}
    for _uid, cands in human_candidates:
        first = cands[0].lower()
        first_counts[first] = first_counts.get(first, 0) + 1

    people: dict[str, str] = {}
    used_lower: set[str] = set()
    for uid, cands in human_candidates:
        chosen: str | None = None
        for idx, cand in enumerate(cands):
            lower = cand.lower()
            if lower in used_lower:
                continue
            if idx == 0 and first_counts.get(lower, 0) > 1:
                continue
            chosen = cand
            break
        if chosen is not None:
            people[chosen] = uid
            used_lower.add(chosen.lower())
    return people, bots, None


def restricted_user_ids(client: Any, user_ids: Iterable[str]) -> set[str]:
    """Return any Slack guest or unverified UIDs among configured users (fail-closed when users.info exists)."""
    from slack_sdk.errors import SlackApiError, SlackClientError

    users_info_fn = getattr(client, "users_info", None)
    if not callable(users_info_fn):
        return set()
    restricted: set[str] = set()
    for uid in sorted({u for u in user_ids if isinstance(u, str) and _VALID_PERSON_ID.fullmatch(u)}):
        try:
            resp = users_info_fn(user=uid)
        except (SlackApiError, SlackClientError, OSError, http.client.HTTPException, ValueError):
            restricted.add(uid)
            continue
        if not hasattr(resp, "get") or not resp.get("ok", True):
            restricted.add(uid)
            continue
        user = resp.get("user")
        if (not isinstance(user, Mapping) or user.get("deleted")
                or user.get("is_restricted") or user.get("is_ultra_restricted")):
            restricted.add(uid)
    return restricted


def excluded_guest_ids(
    client: Any,
    cfg: Mapping[str, Any],
    user_id: str,
    logger: logging.Logger,
) -> set[str]:
    """Collect configured Slack guest or unverified UIDs across [people] tables and warn for each."""
    uids: set[str] = set()
    for uid in (cfg.get("people") or {}).values():
        if isinstance(uid, str) and uid != user_id:
            uids.add(uid)
    for proj in (cfg.get("projects") or {}).values():
        if isinstance(proj, Mapping) and isinstance(proj.get("people"), Mapping):
            for uid in proj["people"].values():
                if isinstance(uid, str) and uid != user_id:
                    uids.add(uid)
    found = restricted_user_ids(client, uids)
    for gid in sorted(found):
        logger.warning(
            "Ignoring Slack user %s listed in [people] (guest or users.info verification failed).",
            gid,
        )
    return found


def _web_client(bot_token: str, *, timeout: int | None = None) -> Any:
    from slack_sdk import WebClient

    sdk_log = logging.Logger("forge.slack.sdk")
    sdk_log.disabled = True
    kwargs: dict[str, Any] = {"token": bot_token, "logger": sdk_log}
    if timeout is not None:
        kwargs["timeout"] = timeout
    return WebClient(**kwargs)


def reaction_client(bot_token: str) -> Any:
    return _web_client(bot_token, timeout=REACTION_TIMEOUT)


def _error_code(error: Any) -> str | None:
    response = getattr(error, "response", None)
    code = response.get("error") if hasattr(response, "get") else None
    return code if isinstance(code, str) and code else None


def add_reaction(
    client: Any,
    channel: str,
    timestamp: str,
    name: str,
    logger: logging.Logger | None = None,
) -> bool:
    from slack_sdk.errors import SlackApiError, SlackClientError

    log = logger or logging.getLogger("forge.slack")
    try:
        response = client.reactions_add(channel=channel, timestamp=timestamp, name=name)
    except SlackApiError as error:
        code = _error_code(error)
        if code != "already_reacted":
            detail = f" ({code})" if code else ""
            log.warning("Slack reaction add (%s) failed%s.", name, detail)
        return False
    except (SlackClientError, OSError, http.client.HTTPException, ValueError):
        log.warning("Slack reaction add (%s) failed.", name)
        return False
    if hasattr(response, "get") and response.get("ok"):
        return True
    code = response.get("error") if hasattr(response, "get") else None
    if code != "already_reacted":
        detail = f" ({code})" if isinstance(code, str) and code else ""
        log.warning("Slack reaction add (%s) failed%s.", name, detail)
    return False


def _try_remove_reaction(
    client: Any,
    channel: str,
    timestamp: str,
    name: str,
    logger: logging.Logger | None = None,
) -> str:
    from slack_sdk.errors import SlackApiError, SlackClientError

    log = logger or logging.getLogger("forge.slack")
    try:
        response = client.reactions_remove(channel=channel, timestamp=timestamp, name=name)
    except SlackApiError as error:
        code = _error_code(error)
        if code == "no_reaction":
            return "absent"
        detail = f" ({code})" if code else ""
        log.warning("Slack reaction remove (%s) failed%s.", name, detail)
        return "error"
    except (SlackClientError, OSError, http.client.HTTPException, ValueError):
        log.warning("Slack reaction remove (%s) failed.", name)
        return "error"
    if hasattr(response, "get") and response.get("ok"):
        return "removed"
    code = response.get("error") if hasattr(response, "get") else None
    if code == "no_reaction":
        return "absent"
    detail = f" ({code})" if isinstance(code, str) and code else ""
    log.warning("Slack reaction remove (%s) failed%s.", name, detail)
    return "error"


def remove_reaction(
    client: Any,
    channel: str,
    timestamp: str,
    name: str,
    logger: logging.Logger | None = None,
) -> bool:
    return _try_remove_reaction(client, channel, timestamp, name, logger) == "removed"


def acknowledge_reply(
    bot_token: str,
    channel: str,
    ack_ts: str,
    logger: logging.Logger | None = None,
) -> bool:
    log = logger or logging.getLogger("forge.slack")
    client = reaction_client(bot_token)
    eyes_status = _try_remove_reaction(client, channel, ack_ts, "eyes", log)
    if eyes_status == "error":
        return False
    warning_status = _try_remove_reaction(client, channel, ack_ts, "warning", log)
    if eyes_status == "removed" or warning_status == "removed":
        return add_reaction(client, channel, ack_ts, "white_check_mark", log)
    return False


def post_message(bot_token: str, channel: str, text: str, *,
                 thread_ts: str | None = None,
                 blocks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    from slack_sdk.errors import SlackApiError, SlackClientError

    client = _web_client(bot_token)
    kwargs: dict[str, Any] = {"channel": channel, "text": text}
    if thread_ts is not None:
        kwargs["thread_ts"] = thread_ts
    if blocks is not None:
        kwargs["blocks"] = blocks
    try:
        response = client.chat_postMessage(**kwargs)
    except SlackApiError as error:
        code = error.response.get("error") if hasattr(error.response, "get") else None
        raise ValueError(_rejection_message(code)) from None
    except (SlackClientError, OSError):
        raise ValueError(
            "Could not reach Slack to post the message. Check your network connection and retry."
        ) from None
    if not hasattr(response, "get") or not response.get("ok"):
        code = response.get("error") if hasattr(response, "get") else None
        raise ValueError(_rejection_message(code))
    ts = response.get("ts")
    if not isinstance(ts, str) or not ts:
        raise ValueError("Slack did not confirm the post timestamp. Check the Slack channel before retrying.")
    return {"ok": True, "channel": channel, "ts": ts, "thread_ts": thread_ts or ts}
