"""Cohesive Slack message routing and delivery helpers extracted from slack_transport.listen."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from forge.adapters import slack_files
from forge.state import slack_format
from forge.workflows import ask_tool


def _mentions_bot(msg_text: str, eff_bot_user: str | None) -> bool:
    return bool(eff_bot_user) and any(
        m.group(1) == eff_bot_user for m in slack_format.HUMAN_MENTION.finditer(msg_text)
    )


def _routable_bot(msg_text: str, channel: str, rt: dict) -> bool:
    return slack_format.mentions_routable_bot(
        msg_text, rt.get("eff_bot_user"), rt["channel_main"][channel], rt["channel_tokens"][channel],
    )


def _warn_unlisted(logger: Any, channel: str, sender_label: str, where: str) -> None:
    logger.warning(
        "Dropped bot mention on channel %s from unlisted %s. Add under %s.",
        channel, sender_label, where,
    )


def _drop_unlisted(
    state: Any,
    channel: str,
    thread: str,
    ts_key: tuple[str, str],
    event_id: str,
    rt: dict,
    sender_label: str,
    where: str,
    *,
    untrack_auth: set[str] | None = None,
) -> None:
    if not state.record_event_once(event_id, ts_key, count_unlisted=True):
        return
    if untrack_auth is not None:
        tracked = state.local.tracked_thread_session(channel, thread)
        if tracked is not None and rt["session_checkouts"].get((channel, tracked)) in untrack_auth:
            state.local.untrack_thread(channel, thread)
    _warn_unlisted(state.logger, channel, sender_label, where)


def _clear_tracked_if_authorized(
    state: Any,
    channel: str,
    thread: str,
    ts_key: tuple[str, str],
    event_id: str,
    rt: dict,
    authorized: set[str],
) -> None:
    tracked = state.local.tracked_thread_session(channel, thread)
    if tracked is not None and rt["session_checkouts"].get((channel, tracked)) in authorized:
        if state.record_event_once(event_id, ts_key):
            state.local.untrack_thread(channel, thread, session=None)


def _can_mark_ambiguous(state: Any, channel: str, thread: str, rt: dict, authorized: set[str]) -> bool:
    tracked = state.local.tracked_thread_session(channel, thread)
    return tracked is None or rt["session_checkouts"].get((channel, tracked)) in authorized


def _ordinary_deliveries(
    state: Any,
    channel: str,
    rt: dict,
    eligible: set[str],
    tracked_name: str | None,
    *,
    is_thread_reply: bool,
    owner_of: Any,
    sender_session: str | None,
    skip_bot_self: bool,
) -> list[tuple[str, str | None, bool, bool, str]]:
    tracked_proj = (
        rt["session_checkouts"].get((channel, tracked_name))
        if (is_thread_reply and tracked_name)
        else None
    )
    return slack_format.ordinary_deliveries(
        eligible, rt["project_auth"], tracked_name=tracked_name, tracked_proj=tracked_proj,
        owner_of=owner_of, user=state.user, sender_session=sender_session, skip_bot_self=skip_bot_self,
    )


def _route_unaddressed_bot_message(
    state: Any,
    message: dict,
    channel: str,
    text: str,
    thread: str,
    ts_key: tuple[str, str],
    event_id: str,
    rt: dict,
    *,
    lines: list[str],
    bot_id: str | None,
    bot_owners: dict[str, str],
    is_thread_reply: bool,
) -> dict[str, Any] | None:
    session_checkouts = rt["session_checkouts"]
    targets = rt["targets"]
    eff_bot_user = rt.get("eff_bot_user")
    channel_main = rt["channel_main"]
    user = state.user

    first_line = lines[0].strip() if lines else ""
    unaddr_origin = slack_format.BOT_FROM_PREFIX.match(first_line) if lines else None
    is_malformed_envelope = bool(
        lines and (
            slack_format.BOT_MALFORMED_ENVELOPE.match(first_line)
            or (
                len(lines) >= 2
                and first_line.startswith(("<@", "forge-all"))
                and slack_format.BOT_FROM.match(lines[1].strip())
            )
        )
    )
    if not is_malformed_envelope and any(
        match.group(1) in targets for match in slack_format.HUMAN_MENTION.finditer(text)
    ):
        if unaddr_origin:
            orig_user, orig_session, first_body = unaddr_origin.groups()
            tail = "\n".join(lines[1:])
            unaddr_body = f"{first_body}\n{tail}" if first_body and tail else (first_body or tail)
            inline_projects = {p for p, o in bot_owners.items() if o == orig_user and o != user}
        else:
            orig_session = None
            unaddr_body = text
            inline_projects = {p for p, o in bot_owners.items() if o != user}
        main_target = channel_main[channel]
        if main_target is not None and session_checkouts.get((channel, main_target)) in inline_projects:
            return {
                "sender": bot_owners[session_checkouts[(channel, main_target)]],
                "sender_session": orig_session,
                "body": unaddr_body,
                "sessions": [main_target],
                "deliveries": None,
                "is_broadcast": False,
                "track_explicit": True,
                "dropped_partial": None,
                "authorized_projects": set(),
            }
        if (_mentions_bot(text, eff_bot_user) and main_target is not None
                and session_checkouts.get((channel, main_target)) not in bot_owners):
            _drop_unlisted(state, channel, thread, ts_key, event_id, rt,
                           f"bot {bot_id}", "[bots]/[slack.bots]")
        return None

    if is_malformed_envelope or slack_format.starts_with_address(text):
        return None
    parsed_origin = slack_format.extract_unaddressed_bot_origin(text, message.get("blocks"))
    if parsed_origin is None:
        return None
    origin_user, sender_session, body = parsed_origin
    eligible = (
        {p for p, o in bot_owners.items() if o == origin_user}
        if origin_user is not None
        else set(bot_owners)
    )
    if not eligible:
        return None
    tracked = state.local.tracked_thread_session(channel, thread) if is_thread_reply else None
    deliveries = _ordinary_deliveries(
        state, channel, rt, eligible, tracked, is_thread_reply=is_thread_reply,
        owner_of=bot_owners.__getitem__, sender_session=sender_session, skip_bot_self=True,
    )
    if not deliveries:
        return None
    return {
        "sender": deliveries[0][4],
        "sender_session": sender_session,
        "body": body,
        "sessions": [d[0] for d in deliveries],
        "deliveries": deliveries,
        "is_broadcast": False,
        "track_explicit": False,
        "dropped_partial": None,
        "authorized_projects": set(),
    }


def _route_enveloped_bot_message(
    state: Any,
    channel: str,
    thread: str,
    ts_key: tuple[str, str],
    event_id: str,
    rt: dict,
    *,
    envelope: tuple[Any, str, str | None, str],
    bot_id: str | None,
    bot_owners: dict[str, str],
) -> dict[str, Any] | None:
    configured = rt["projects"][channel]
    session_checkouts = rt["session_checkouts"]
    project_auth = rt["project_auth"]
    targets = rt["targets"]
    eff_bot_user = rt.get("eff_bot_user")
    channel_main = rt["channel_main"]
    channel_tokens = rt["channel_tokens"]
    user = state.user

    recipients, from_user, sender_session, body = envelope
    authorized_projects = {p for p, o in bot_owners.items() if o == from_user}
    if not authorized_projects:
        return None
    sender = from_user
    is_broadcast = False
    track_explicit = False
    dropped_partial: str | None = None

    if recipients is None:
        is_broadcast = True
        sessions = [
            name for name in configured
            if session_checkouts.get((channel, name)) in authorized_projects
        ]
    else:
        matched_targets = [(t, s) for t, s in recipients if t in targets]
        if matched_targets:
            sessions = []
            for _target, sess_token in matched_targets:
                resolved = channel_main[channel] if sess_token is None else channel_tokens[channel].get(sess_token)
                if (resolved is not None
                        and session_checkouts.get((channel, resolved)) in authorized_projects
                        and resolved not in sessions):
                    sessions.append(resolved)
            has_unlisted_bot = slack_format.bot_recipients_hit_unlisted(
                matched_targets, eff_bot_user, channel_main[channel], channel_tokens[channel],
                session_checkouts=session_checkouts, channel=channel,
                authorized_projects=authorized_projects,
            )
            if not sessions:
                untrack_auth = (
                    authorized_projects
                    if (sender != user or any(s is not None for _, s in matched_targets))
                    else None
                )
                if has_unlisted_bot:
                    _drop_unlisted(state, channel, thread, ts_key, event_id, rt,
                                   f"bot {bot_id}", "[bots]/[slack.bots]", untrack_auth=untrack_auth)
                elif untrack_auth is not None:
                    _clear_tracked_if_authorized(state, channel, thread, ts_key, event_id, rt, untrack_auth)
                return None
            if has_unlisted_bot:
                dropped_partial = f"bot {bot_id}"
            track_explicit = True
        elif (sender != user
                and any(match.group(1) in targets for match in slack_format.HUMAN_MENTION.finditer(body))):
            main_target = channel_main[channel]
            if main_target is None or session_checkouts.get((channel, main_target)) not in authorized_projects:
                if main_target is not None and _mentions_bot(body, eff_bot_user):
                    _drop_unlisted(state, channel, thread, ts_key, event_id, rt,
                                   f"bot {bot_id}", "[bots]/[slack.bots]", untrack_auth=authorized_projects)
                else:
                    _clear_tracked_if_authorized(state, channel, thread, ts_key, event_id, rt, authorized_projects)
                return None
            sessions = [main_target]
            track_explicit = True
        else:
            first_target, first_session = recipients[0]
            sender_proj = session_checkouts.get((channel, sender_session))
            reply_auth = project_auth.get(sender_proj) if sender_proj in authorized_projects else None
            is_human_reply = (
                len(recipients) == 1
                and sender == user
                and first_session is None
                and reply_auth is not None
                and first_target not in reply_auth["other_bot_owners"]
                and first_target in reply_auth["people_uids"]
                and slack_format.parse_kind(body, default="ask")[0] != "handoff"
            )
            if not is_human_reply:
                _clear_tracked_if_authorized(state, channel, thread, ts_key, event_id, rt, authorized_projects)
            return None

    return {
        "sender": sender,
        "sender_session": sender_session,
        "body": body,
        "sessions": sessions,
        "deliveries": None,
        "is_broadcast": is_broadcast,
        "track_explicit": track_explicit,
        "dropped_partial": dropped_partial,
        "authorized_projects": authorized_projects,
    }


def route_bot_message(
    state: Any,
    message: dict,
    channel: str,
    text: str,
    thread: str,
    ts_key: tuple[str, str],
    event_id: str,
    rt: dict,
    *,
    is_thread_reply: bool,
    is_file_share: bool,
    has_files: bool,
) -> dict[str, Any] | None:
    """Resolve recipient sessions and metadata for an incoming Slack bot message."""
    project_auth = rt["project_auth"]
    ch_projects = rt["channel_projects"].get(channel, ())
    eff_bot_user = rt.get("eff_bot_user")
    channel_main = rt["channel_main"]
    channel_tokens = rt["channel_tokens"]
    user = state.user

    bot_id = message.get("bot_id")
    bot_owners = {p: o for p in ch_projects if (o := project_auth[p]["owners"].get(bot_id))}
    if not bot_owners:
        env = slack_format.parse_bot_envelope(text)
        if env is not None and env[0] is not None:
            hits_bot = (
                slack_format.bot_recipients_hit_unlisted(
                    env[0], eff_bot_user, channel_main[channel], channel_tokens[channel],
                )
                or (channel_main[channel] is not None and _mentions_bot(env[3], eff_bot_user))
            )
        else:
            hits_bot = _routable_bot(text, channel, rt)
        if hits_bot:
            _drop_unlisted(state, channel, thread, ts_key, event_id, rt,
                           f"bot {bot_id or 'unknown'}", "[bots]/[slack.bots]")
        return None
    lines = text.splitlines()
    if not lines and not (is_thread_reply and (is_file_share or has_files)):
        return None

    envelope = slack_format.parse_bot_envelope(text) if lines else None
    if envelope is None:
        routed = _route_unaddressed_bot_message(
            state, message, channel, text, thread, ts_key, event_id, rt,
            lines=lines, bot_id=bot_id, bot_owners=bot_owners, is_thread_reply=is_thread_reply,
        )
    else:
        routed = _route_enveloped_bot_message(
            state, channel, thread, ts_key, event_id, rt,
            envelope=envelope, bot_id=bot_id, bot_owners=bot_owners,
        )
    if routed is None:
        return None

    sender = routed["sender"]
    sender_session = routed["sender_session"]
    sessions = [name for name in routed["sessions"] if not (sender == user and name == sender_session)]
    deliveries = routed["deliveries"]
    if deliveries is not None:
        deliveries = [d for d in deliveries if not (d[4] == user and d[0] == sender_session)]
        sessions = [d[0] for d in deliveries]
    if not sessions:
        if routed["dropped_partial"]:
            _drop_unlisted(state, channel, thread, ts_key, event_id, rt, routed["dropped_partial"], "[bots]/[slack.bots]")
        elif routed["is_broadcast"] and _can_mark_ambiguous(state, channel, thread, rt, routed["authorized_projects"]):
            if state.record_event_once(event_id, ts_key):
                state.local.mark_thread_ambiguous(channel, thread)
        return None
    return {
        "sender": sender, "sender_session": sender_session, "body": routed["body"],
        "sessions": sessions, "deliveries": deliveries, "via": None,
        "is_broadcast": routed["is_broadcast"], "track_explicit": routed["track_explicit"],
        "dropped_partial": routed["dropped_partial"], "authorized_projects": routed["authorized_projects"],
    }


def route_human_message(
    state: Any,
    message: dict,
    channel: str,
    text: str,
    thread: str,
    ts_key: tuple[str, str],
    event_id: str,
    rt: dict,
    *,
    is_thread_reply: bool,
) -> dict[str, Any] | None:
    """Resolve recipient sessions and metadata for an incoming Slack human message."""
    configured = rt["projects"][channel]
    session_checkouts = rt["session_checkouts"]
    project_auth = rt["project_auth"]
    ch_projects = rt["channel_projects"].get(channel, ())
    targets = rt["targets"]
    eff_bot_user = rt.get("eff_bot_user")
    channel_main = rt["channel_main"]
    channel_tokens = rt["channel_tokens"]

    sender = message.get("user")
    if not sender:
        return None
    authorized_projects = {p for p in ch_projects if sender in project_auth[p]["humans"]}
    if not authorized_projects:
        if _routable_bot(text, channel, rt):
            _drop_unlisted(state, channel, thread, ts_key, event_id, rt,
                           f"user {sender}", "[people]/[slack.people]")
        return None

    via: str | None = None
    is_broadcast = False
    track_explicit = False
    deliveries: list[tuple[str, str | None, bool, bool, str]] | None = None
    is_builtin, broadcast_body = slack_format.match_builtin_broadcast(text)
    address = slack_format.HUMAN_ADDRESS.match(text)
    if (address and address.group(1) is None) or is_builtin:
        is_broadcast = True
        body = text[address.end():] if (address and address.group(1) is None) else broadcast_body
        sessions = [name for name in configured if session_checkouts.get((channel, name)) in authorized_projects]
    elif address:
        body = text[address.end():]
        target, session = address.groups()
        if target not in targets:
            if any(match.group(1) in targets for match in slack_format.HUMAN_MENTION.finditer(text)):
                main_target = channel_main[channel]
                if main_target is None or session_checkouts.get((channel, main_target)) not in authorized_projects:
                    if main_target is not None and _mentions_bot(text, eff_bot_user):
                        _drop_unlisted(state, channel, thread, ts_key, event_id, rt,
                                       f"user {sender}", "[people]/[slack.people]", untrack_auth=authorized_projects)
                    else:
                        _clear_tracked_if_authorized(state, channel, thread, ts_key, event_id, rt, authorized_projects)
                    return None
                body = text
                sessions = [main_target]
                track_explicit = True
            else:
                _clear_tracked_if_authorized(state, channel, thread, ts_key, event_id, rt, authorized_projects)
                return None
        else:
            if session is None:
                main_target = channel_main[channel]
                if main_target is None:
                    _clear_tracked_if_authorized(state, channel, thread, ts_key, event_id, rt, authorized_projects)
                    return None
                candidate_sessions = [main_target]
            else:
                resolved = channel_tokens[channel].get(session)
                if resolved is None:
                    _clear_tracked_if_authorized(state, channel, thread, ts_key, event_id, rt, authorized_projects)
                    return None
                candidate_sessions = [resolved]
            sessions = [name for name in candidate_sessions if session_checkouts.get((channel, name)) in authorized_projects]
            if not sessions:
                if target == eff_bot_user:
                    _drop_unlisted(state, channel, thread, ts_key, event_id, rt,
                                   f"user {sender}", "[people]/[slack.people]")
                return None
            track_explicit = True
    else:
        has_mention = any(match.group(1) in targets for match in slack_format.HUMAN_MENTION.finditer(text))
        starts_addr = slack_format.starts_with_address(text)
        tracked = state.local.tracked_thread_session(channel, thread) if is_thread_reply and not starts_addr else None
        if has_mention:
            if tracked is not None and session_checkouts.get((channel, tracked)) in authorized_projects:
                body = text
                sessions = [tracked]
                via = "thread_follow"
            else:
                main_target = channel_main[channel]
                if main_target is None or session_checkouts.get((channel, main_target)) not in authorized_projects:
                    if main_target is not None and _mentions_bot(text, eff_bot_user):
                        _drop_unlisted(state, channel, thread, ts_key, event_id, rt,
                                       f"user {sender}", "[people]/[slack.people]")
                    return None
                body = text
                sessions = [main_target]
                track_explicit = True
        elif starts_addr:
            return None
        else:
            body = text
            only_project = next(iter(ch_projects)) if len(ch_projects) == 1 else None
            if only_project is not None and sender == state.user and tracked is None:
                from forge.workflows import approval

                is_approve = approval.is_slack_approve(text, Path(only_project))
            else:
                is_approve = False
            if is_approve and only_project is not None:
                target = channel_main[channel] or project_auth[only_project]["primary"]
                if target is None or session_checkouts.get((channel, target)) != only_project:
                    return None
                sessions = [target]
                deliveries = [(target, None, True, True, sender)]
            else:
                deliveries = _ordinary_deliveries(
                    state, channel, rt, authorized_projects, tracked, is_thread_reply=is_thread_reply,
                    owner_of=lambda _p: sender, sender_session=None, skip_bot_self=False,
                )
                if not deliveries:
                    return None
                sessions = [d[0] for d in deliveries]
    return {
        "sender": sender, "sender_session": None, "body": body,
        "sessions": sessions, "deliveries": deliveries, "via": via,
        "is_broadcast": is_broadcast, "track_explicit": track_explicit,
        "dropped_partial": None, "authorized_projects": authorized_projects,
    }


def deliver_routed_message(
    state: Any,
    message: dict,
    channel: str,
    text: str,
    timestamp: str,
    thread: str,
    ts_key: tuple[str, str],
    event_id: str,
    rt: dict,
    routed: dict[str, Any],
    *,
    is_bot: bool,
    is_thread_reply: bool,
    is_file_share: bool,
    has_files: bool,
    from_history: bool = False,
) -> None:
    """Download any attachments and deliver a routed Slack message to each target session."""
    sender = routed["sender"]
    sender_session = routed["sender_session"]
    body = routed["body"]
    sessions = routed["sessions"]
    deliveries = routed["deliveries"]
    via = routed["via"]
    is_broadcast = routed["is_broadcast"]
    track_explicit = routed["track_explicit"]
    dropped_partial = routed["dropped_partial"]
    authorized_projects = routed["authorized_projects"]
    session_checkouts = rt["session_checkouts"]

    if deliveries is None:
        deliveries = [(name, via, True, True, sender) for name in sessions]
    tracked_reactions = sum(1 for d in deliveries if d[3])
    if not state.record_event_once(event_id, ts_key, init_reactions=tracked_reactions, count_unlisted=bool(dropped_partial)):
        return
    if dropped_partial:
        _warn_unlisted(state.logger, channel, dropped_partial, "[bots]/[slack.bots]")
    if is_broadcast:
        if _can_mark_ambiguous(state, channel, thread, rt, authorized_projects):
            state.local.mark_thread_ambiguous(channel, thread)
    elif track_explicit and len(sessions) == 1:
        prev_session = state.local.tracked_thread_session(channel, thread)
        if prev_session is not None and prev_session != sessions[0]:
            state.local.untrack_thread(channel, thread, session=prev_session)
    expected_checkouts = {name: session_checkouts.get((channel, name)) for name in sessions}
    kind, _ = slack_format.parse_kind(body, default="ask")
    receipt: dict[str, Any] = {
        "text": text, "channel": channel, "event_id": event_id,
        "sender": sender, "ts": timestamp, "thread_ts": thread, "kind": kind,
    }
    if sender_session is not None:
        receipt["sender_session"] = sender_session
    if via is not None:
        receipt["via"] = via
    if has_files or is_file_share:
        try:
            attachments, attachment_tip, saw_missing_scope = slack_files.process_message_files(
                message, directory=state.directory, bot_token=state.config["bot_token"],
                web_client=state.web_client, logger=state.logger,
            )
        except Exception:
            attachments, attachment_tip, saw_missing_scope = None, None, False
            state.logger.warning("Could not process Slack file attachments for a message.")
        if saw_missing_scope or attachment_tip:
            state.log_scope_tip_once("__files_read__", slack_files.MISSING_SCOPE_TIP)
        if attachments is not None:
            receipt["attachments"] = attachments
        elif attachment_tip is not None:
            receipt["attachment_tip"] = attachment_tip
        state.maybe_reload_config()
    saw_unarmed_warning = False
    approval_outcomes: dict[str, dict[str, Any] | None] = {}
    for name, item_via, buffer_unarmed, react, item_sender in deliveries:
        item_receipt = {**receipt, "sender": item_sender}
        if item_via is not None:
            item_receipt["via"] = item_via
        else:
            item_receipt.pop("via", None)
        checkout = expected_checkouts.get(name)
        if (not is_bot and item_sender == state.user and not is_broadcast
                and item_via != "channel_all" and checkout):
            if checkout not in approval_outcomes:
                from forge.workflows import approval

                outcome = approval.record_slack_approval(
                    Path(checkout), item_receipt, from_history=from_history,
                )
                approval_outcomes[checkout] = outcome
                if outcome is not None:
                    try:
                        state.web_client.chat_postMessage(
                            channel=channel, thread_ts=thread, text=outcome["message"],
                        )
                    except Exception:
                        state.logger.warning(
                            "Could not post Slack approval reply for %s on channel %s.",
                            outcome.get("key") or "story", channel,
                        )
            if approval_outcomes[checkout] is not None:
                item_receipt["approval"] = approval_outcomes[checkout]
        status, codex_thread = state.local.deliver(
            channel, name, item_receipt, buffer_unarmed=buffer_unarmed,
            expected_checkout=checkout,
        )
        if (not is_bot and item_sender == state.user and not is_broadcast and checkout
                and status in (
                    "delivered", "buffered", "overflow",
                    "unregistered_buffered", "unregistered_overflow", "queued_unresumed",
                )):
            ask_tool.record_slack_message(
                Path(checkout), item_receipt,
                thread_item=(state.local.tracked_thread_item(channel, thread) or "") if is_thread_reply else "",
            )
        if track_explicit and len(sessions) == 1 and status in (
            "delivered", "buffered", "overflow", "unregistered_buffered", "unregistered_overflow",
        ):
            state.local.track_thread(channel, thread, name, explicit=True)
        if not react:
            continue
        if _handle_delivery_reaction(state, channel, timestamp, name, status, codex_thread):
            saw_unarmed_warning = True
    if saw_unarmed_warning:
        state.mark_unarmed_warning(channel, timestamp)


def _handle_delivery_reaction(
    state: Any,
    channel: str,
    timestamp: str,
    name: str,
    status: str,
    codex_thread: str | None,
) -> bool:
    if status == "delivered":
        state.resolve_delivery(channel, timestamp, delivered=True)
    elif status == "checkout_changed":
        state.logger.warning(
            "Skipped Slack message delivery for session %s because its configured "
            "project checkout changed during processing.",
            name,
        )
        state.resolve_delivery(channel, timestamp, delivered=False)
    elif status == "overflow":
        state.logger.warning(
            "Slack re-arm queue overflowed for session %s; oldest undelivered message "
            "was dropped. Check the Slack channel for missed messages.",
            name,
        )
    elif status in ("unregistered", "unregistered_buffered", "unregistered_overflow"):
        state.logger.warning(
            "Slack message for session %s was not delivered because no coordinator is "
            "armed or bound; run forge-slack wait %s or forge-slack bind %s.",
            name, name, name,
        )
        if status == "unregistered_overflow":
            state.logger.warning(
                "Slack re-arm queue overflowed for session %s; oldest undelivered message "
                "was dropped. Check the Slack channel for missed messages.",
                name,
            )
        if status == "unregistered":
            state.resolve_delivery(channel, timestamp, delivered=False)
        else:
            return True
    elif status == "queued_unresumed":
        state.logger.warning(
            "Slack message was queued for Codex session %s (thread %s), but the thread "
            "did not resume. Start the local Codex daemon or run `codex resume %s` "
            "instead of resending.",
            name, codex_thread, codex_thread,
        )
        state.resolve_delivery(channel, timestamp, delivered=False)
    elif status == "failed":
        state.logger.warning(
            "Slack message could not be delivered to session %s. Check that the "
            "coordinator is running and retry.",
            name,
        )
        state.resolve_delivery(channel, timestamp, delivered=False)
    return False
