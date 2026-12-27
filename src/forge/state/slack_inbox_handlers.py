"""Cohesive request-validation and thread-tracking helpers for LocalInbox._handle."""
import socket
from typing import Callable

from forge.state import slack_platform


def handle_thread_action(
    inbox,
    connection: socket.socket,
    action: str,
    request: dict,
    send: Callable[[socket.socket, dict], None],
) -> None:
    """Validate and apply a track_thread, untrack_thread, or mark_thread_ambiguous request."""
    channel = request.get("channel")
    thread_ts = request.get("thread_ts")
    session = request.get("session")
    if not (isinstance(channel, str) and channel and isinstance(thread_ts, str) and thread_ts):
        send(connection, {"ok": False, "error": "Invalid Slack thread request."})
        return
    if action == "track_thread":
        if not (isinstance(session, str) and session):
            send(connection, {"ok": False, "error": "Invalid Slack thread request."})
            return
        raw_item = request.get("item")
        inbox.track_thread(
            channel,
            thread_ts,
            session,
            explicit=False,
            item=raw_item if isinstance(raw_item, str) and raw_item else None,
        )
    elif action == "mark_thread_ambiguous":
        inbox.mark_thread_ambiguous(channel, thread_ts)
    else:
        if session is not None and not (isinstance(session, str) and session):
            send(connection, {"ok": False, "error": "Invalid Slack thread request."})
            return
        inbox.untrack_thread(channel, thread_ts, session=session)
    send(connection, {"ok": True})


def validate_session_checkout(
    inbox,
    connection: socket.socket,
    action: str,
    key: tuple[str, str],
    request: dict,
    send: Callable[[socket.socket, dict], None],
) -> bool:
    """Verify the request's checkout matches configured routing, logging each mismatch once."""
    channel, session = key
    with inbox._lock:
        checkouts = inbox._session_checkouts
    if not checkouts:
        return True
    expected_checkout = checkouts.get(key)
    req_checkout = request.get("checkout")
    has_checkout = isinstance(req_checkout, str) and bool(req_checkout)
    if (expected_checkout is not None and has_checkout
            and slack_platform.same_checkout(req_checkout, expected_checkout)):
        return True
    mismatch_key = (
        action,
        channel,
        session,
        req_checkout if has_checkout else None,
        expected_checkout,
    )
    should_warn = False
    with inbox._lock:
        if mismatch_key not in inbox._warned_mismatches:
            inbox._warned_mismatches[mismatch_key] = None
            if len(inbox._warned_mismatches) > 256:
                inbox._warned_mismatches.popitem(last=False)
            should_warn = True
    if should_warn:
        if not has_checkout:
            inbox._logger.warning(
                "Rejected Slack %s registration for session %s on channel %s "
                "without a checkout path (likely a pre-upgrade client; further "
                "identical rejections will be suppressed). Restart forge-slack %s "
                "%s from %s.",
                action, session, channel, action, session,
                expected_checkout or "its configured project checkout",
            )
        else:
            inbox._logger.warning(
                "Rejected Slack %s registration for session %s on channel %s: "
                "checkout %r does not match configured project %r "
                "(further identical rejections will be suppressed).",
                action, session, channel, req_checkout, expected_checkout,
            )
    error_msg = (
        f"Slack {action} registration for session {session} on channel {channel} "
        "omitted its checkout path. Restart this session from the configured "
        "project checkout."
        if not has_checkout
        else inbox._checkout_mismatch_error(req_checkout, key)
    )
    send(connection, {
        "ok": False,
        "code": "checkout_mismatch",
        "error": error_msg,
    })
    return False
