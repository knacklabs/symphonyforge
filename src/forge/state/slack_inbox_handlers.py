"""Cohesive persistence, request-handling, and delivery helpers for LocalInbox."""
from collections import deque
import json
from pathlib import Path
import queue
import select
import socket
from collections.abc import Callable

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


def load_bindings(
    inbox,
    allowed_sessions: dict[str, list[str]],
    validate_thread_uuid: Callable[[str], str],
) -> None:
    if slack_platform.lstat_if_exists(inbox._bindings_path) is None:
        return
    with slack_platform.open_private_read(inbox._bindings_path, binary=True) as stream:
        try:
            raw = json.load(stream)
        except ValueError:
            return
    if not isinstance(raw, dict):
        return
    dropped_mismatch = False
    for channel, entries in raw.items():
        if channel not in allowed_sessions or not isinstance(entries, dict):
            continue
        for session, target in entries.items():
            if session not in allowed_sessions[channel] or not isinstance(target, dict):
                continue
            thread, checkout = target.get("thread"), target.get("checkout")
            if not (isinstance(thread, str) and isinstance(checkout, str) and checkout):
                continue
            try:
                canonical = validate_thread_uuid(thread)
            except ValueError:
                continue
            expected_checkout = inbox._session_checkouts.get((channel, session))
            if expected_checkout is not None and not slack_platform.same_checkout(checkout, expected_checkout):
                inbox._logger.warning(
                    "Dropped persisted Codex binding for session %s on channel %s: "
                    "saved checkout %s no longer matches configured project %s. "
                    "Re-bind from %s with forge-slack bind %s.",
                    session, channel, checkout, expected_checkout, expected_checkout, session,
                )
                dropped_mismatch = True
                continue
            inbox._codex[(channel, session)] = (canonical, checkout)
    if dropped_mismatch:
        try:
            inbox._save_bindings_locked(inbox._codex)
        except (OSError, ValueError):
            pass


def save_bindings_locked(
    inbox,
    bindings: dict[tuple[str, str], tuple[str, str]],
    write_private_text: Callable[[Path, str, str], None],
) -> None:
    data: dict[str, dict[str, dict[str, str]]] = {}
    for (channel, session), (thread, checkout) in bindings.items():
        data.setdefault(channel, {})[session] = {"thread": thread, "checkout": checkout}
    write_private_text(inbox._bindings_path, ".bindings", json.dumps(data, indent=2) + "\n")


def load_pending(
    inbox,
    allowed_sessions: dict[str, list[str]],
    rearm_queue_limit: int,
) -> None:
    if slack_platform.lstat_if_exists(inbox._pending_path) is None:
        return
    try:
        with slack_platform.open_private_read(inbox._pending_path, binary=True) as stream:
            raw = json.load(stream)
    except (OSError, ValueError):
        inbox._logger.warning("Could not read Slack pending wakes file; starting with empty queues.")
        return
    if not isinstance(raw, dict):
        return
    changed = False
    for channel, entries in raw.items():
        if channel not in allowed_sessions or not isinstance(entries, dict):
            changed = True
            continue
        for session, entry in entries.items():
            if session not in allowed_sessions[channel] or not isinstance(entry, dict):
                changed = True
                continue
            saved_checkout = entry.get("checkout")
            expected_checkout = inbox._session_checkouts.get((channel, session))
            if (expected_checkout is not None and isinstance(saved_checkout, str)
                    and saved_checkout and not slack_platform.same_checkout(saved_checkout, expected_checkout)):
                changed = True
                continue
            raw_msgs = entry.get("messages")
            items = [m for m in raw_msgs if isinstance(m, dict)] if isinstance(raw_msgs, list) else []
            if len(items) > rearm_queue_limit:
                items = items[-rearm_queue_limit:]
            if items:
                inbox._queues[(channel, session)] = deque(items)
            dropped = entry.get("dropped")
            if isinstance(dropped, int) and dropped > 0:
                inbox._dropped[(channel, session)] = dropped
    if changed:
        inbox._save_pending_locked()


def save_pending_locked(
    inbox,
    write_private_text: Callable[[Path, str, str], None],
) -> None:
    data: dict[str, dict[str, dict[str, object]]] = {}
    for channel, session in set(inbox._queues) | set(inbox._dropped):
        items = list(inbox._queues.get((channel, session), ()))
        dropped = inbox._dropped.get((channel, session), 0)
        if not items and not dropped:
            continue
        entry: dict[str, object] = {"messages": items, "dropped": dropped}
        checkout = inbox._session_checkouts.get((channel, session))
        if checkout:
            entry["checkout"] = checkout
        data.setdefault(channel, {})[session] = entry
    if not data and not inbox._pending_path.exists():
        return
    try:
        write_private_text(inbox._pending_path, ".pending", json.dumps(data, indent=2) + "\n")
    except (OSError, ValueError):
        inbox._logger.warning("Could not save Slack pending wakes file.")


def drain_failed_outbox(inbox, outbox: queue.Queue) -> None:
    while True:
        try:
            entry = outbox.get_nowait()
        except queue.Empty:
            return
        if entry is None:
            continue
        _, notify_item = entry
        if notify_item is not None:
            inbox._notify_failed(notify_item)


def write_channel(inbox, key: tuple[str, str], waiter: dict, write_timeout: float) -> None:
    connection = waiter["conn"]
    outbox = waiter["outbox"]
    current_item = None
    try:
        while not waiter["closed"].is_set():
            try:
                entry = outbox.get(timeout=0.25)
            except queue.Empty:
                continue
            if entry is None:
                break
            chunk, current_item = entry
            connection.settimeout(write_timeout)
            connection.sendall(chunk)
            if current_item is not None:
                inbox._notify_delivered(current_item)
                current_item = None
    except (OSError, TimeoutError):
        waiter["closed"].set()
        with inbox._lock:
            if inbox._waiters.get(key) is waiter:
                del inbox._waiters[key]
        inbox._logger.warning(
            "Slack local channel for session %s stalled and was disconnected.", key[1],
        )
        try:
            connection.close()
        except OSError:
            pass
        if current_item is not None:
            inbox._notify_failed(current_item)
            current_item = None
    finally:
        inbox._drain_failed_outbox(outbox)


def wait_disconnect(inbox, connection: socket.socket, waiter: dict) -> None:
    while not inbox._stop.is_set() and not waiter["closed"].is_set():
        try:
            readable, _, _ = select.select([connection], [], [], 0.25)
        except (OSError, ValueError):
            return
        if not readable:
            continue
        try:
            if not connection.recv(1):
                return
        except (OSError, TimeoutError):
            return


def handle_bind(
    inbox,
    connection: socket.socket,
    key: tuple[str, str],
    request: dict,
    *,
    validate_thread_uuid: Callable[[str], str],
    send: Callable[[socket.socket, dict], None],
    deliver_codex: Callable[..., str],
) -> None:
    thread = request.get("thread")
    checkout = request.get("checkout")
    replace = bool(request.get("replace"))
    if not (isinstance(thread, str) and isinstance(checkout, str) and checkout):
        send(connection, {"ok": False, "error": "Set a Codex thread UUID to bind."})
        return
    try:
        canonical = validate_thread_uuid(thread)
    except ValueError as error:
        send(connection, {"ok": False, "error": str(error)})
        return
    error = None
    with inbox._lock:
        expected_checkout = inbox._session_checkouts.get(key)
        if inbox._session_checkouts and (
            expected_checkout is None or not slack_platform.same_checkout(checkout, expected_checkout)
        ):
            error = inbox._checkout_mismatch_error(checkout, key)
        elif key in inbox._waiters:
            error = "That Slack session is already waiting in Claude. Close it before binding Codex."
        elif key in inbox._rearming and not replace:
            error = "That Slack session is waiting for Claude to re-arm. Pass --replace to hand it over to Codex."
        else:
            existing = inbox._codex.get(key)
            if existing is not None and existing[0] != canonical and not replace:
                error = "That Slack session is already bound to another Codex thread. Pass --replace to switch threads."
            else:
                proposed = dict(inbox._codex)
                proposed[key] = (canonical, checkout)
                try:
                    inbox._save_bindings_locked(proposed)
                except (OSError, ValueError):
                    error = (
                        "Could not save the Codex binding file. "
                        "Pending messages were kept; check permissions and retry."
                    )
                else:
                    pending = list(inbox._queues.pop(key, ()))
                    dropped = inbox._dropped.pop(key, 0)
                    inbox._rearming.discard(key)
                    inbox._codex = proposed
                    if pending or dropped:
                        inbox._save_pending_locked()
    if error is not None:
        send(connection, {"ok": False, "error": error})
        return
    delivered_pending = 0
    queued_unresumed = 0
    for index, item in enumerate(pending):
        with inbox._lock:
            owned = inbox._owns_checkout_locked(key, checkout)
            extra = tuple(inbox._session_checkouts.values())
        status = (
            deliver_codex(inbox._directory, key[1], canonical, item, checkout, extra_checkouts=extra)
            if owned else "checkout_changed"
        )
        if status == "delivered":
            delivered_pending += 1
            inbox._notify_delivered(item)
        elif status == "queued_unresumed":
            queued_unresumed += 1
            inbox._notify_failed(item)
        else:
            with inbox._lock:
                still_owned = inbox._owns_checkout_locked(key, checkout)
                if still_owned:
                    restored = deque(pending[index:])
                    if key in inbox._queues:
                        restored.extend(inbox._queues[key])
                    inbox._queues[key] = restored
                    inbox._save_pending_locked()
            for failed_item in (item,) if still_owned else pending[index:]:
                inbox._notify_failed(failed_item)
            msg = (
                f"Bound Codex thread {canonical}, but delivering a pending message failed. "
                "Pending messages were kept; check Codex and retry."
                if still_owned
                else inbox._checkout_mismatch_error(checkout, key)
            )
            send(connection, {"ok": False, "error": msg})
            return
    send(connection, {
        "ok": True,
        "delivered_pending": delivered_pending,
        "queued_unresumed": queued_unresumed,
        "dropped_before": dropped,
        "thread": canonical,
    })


def deliver_message(
    inbox,
    channel: str,
    session: str,
    message: dict,
    *,
    buffer_unarmed: bool = False,
    expected_checkout: str | None = None,
    rearm_queue_limit: int,
    write_timeout: float,
    encode: Callable[[dict], bytes],
    send: Callable[[socket.socket, dict], None],
    deliver_codex: Callable[..., str],
) -> tuple[str, str | None]:
    key = (channel, session)
    wait_target = None
    codex_target = None
    stale_conn = None
    dropped_overflow = None
    unarmed_overflow = False
    with inbox._lock:
        if expected_checkout is not None and not inbox._owns_checkout_locked(key, expected_checkout):
            return "checkout_changed", None
        waiter = inbox._waiters.get(key)
        if waiter is not None:
            if waiter["mode"] == "wait":
                inbox._waiters.pop(key, None)
                waiter["delivered"] = True
                inbox._rearming.add(key)
                wait_target = waiter
            else:
                try:
                    waiter["outbox"].put_nowait((encode({"message": message}), None))
                    return "delivered", None
                except queue.Full:
                    inbox._waiters.pop(key, None)
                    waiter["closed"].set()
                    stale_conn = waiter["conn"]
        elif key in inbox._codex:
            codex_target = inbox._codex[key]
        elif key in inbox._rearming or buffer_unarmed:
            unarmed_overflow = key not in inbox._rearming
            buffered = inbox._queues.setdefault(key, deque())
            if len(buffered) >= rearm_queue_limit:
                dropped_overflow = buffered.popleft()
                inbox._dropped[key] = inbox._dropped.get(key, 0) + 1
            buffered.append(message)
            inbox._save_pending_locked()
            if dropped_overflow is None:
                return ("unregistered_buffered" if unarmed_overflow else "buffered"), None
        else:
            return "unregistered", None
    if dropped_overflow is not None:
        inbox._notify_failed(dropped_overflow)
        return ("unregistered_overflow" if unarmed_overflow else "overflow"), None
    if stale_conn is not None:
        try:
            stale_conn.close()
        except OSError:
            pass
        return "failed", None
    if wait_target is not None:
        wait_target["ready"].wait(timeout=write_timeout)
        conn = wait_target["conn"]
        try:
            send(conn, {"message": message})
        except (OSError, TimeoutError):
            with inbox._lock:
                if inbox._owns_checkout_locked(key, expected_checkout or wait_target.get("checkout")):
                    inbox._queues.setdefault(key, deque()).appendleft(message)
                    inbox._save_pending_locked()
            try:
                conn.close()
            except OSError:
                pass
            return "failed", None
        try:
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        return "delivered", None
    thread, checkout = codex_target
    with inbox._lock:
        extra = tuple(inbox._session_checkouts.values())
    return deliver_codex(inbox._directory, session, thread, message, checkout, extra_checkouts=extra), thread
