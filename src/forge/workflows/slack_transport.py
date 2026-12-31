"""Receive Slack Socket Mode events on one connection per person."""
from collections import OrderedDict
from decimal import Decimal, InvalidOperation
import json
import logging
import os
from pathlib import Path
import signal
import threading
from threading import Event, Lock, Thread
import time

from slack_sdk import WebClient
from slack_sdk.socket_mode import SocketModeClient
from slack_sdk.socket_mode.response import SocketModeResponse

from forge.adapters import slack_files
from forge.state import slack_format, slack_inbox, slack_platform
from forge.workflows import slack_catchup, slack_post, slack_routing

HISTORY_CATCHUP_LIMIT = 100
CONFIG_POLL_INTERVAL = 0.25


def _file_stamp(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_ino, info.st_mtime_ns, info.st_size)


def _watched_stamps(
    directory: Path, project_paths: tuple[str, ...],
) -> tuple[tuple[str, tuple[int, int, int] | None], ...]:
    paths = [directory / "slack.toml", *(Path(p) / "forge.toml" for p in project_paths)]
    return tuple((str(p), _file_stamp(p)) for p in paths)


def _build_routing_state(
    cfg: dict,
    auto_bot_user: str | None,
    excluded_guests: set[str] | None = None,
) -> dict:
    projects, channel_tokens, channel_main, session_checkouts = slack_format.channel_routing(cfg)
    user_id = cfg["user_id"]
    guests = excluded_guests or set()
    people_confirmed = cfg.get("people_confirmed") is True
    fallback_bots = dict(cfg["bots"])
    fallback_people = dict(cfg.get("people") or {}) if people_confirmed else {}
    project_auth: dict[str, dict] = {}
    channel_projects: dict[str, list[str]] = {}
    for project_path, project in cfg["projects"].items():
        ch = project["channel"]
        channel_projects.setdefault(ch, []).append(project_path)
        proj_bots = dict(project["bots"]) if isinstance(project.get("bots"), dict) else fallback_bots
        if people_confirmed:
            explicit_people = dict(project["people"]) if isinstance(project.get("people"), dict) else fallback_people
        else:
            repo_people = slack_format.repo_slack_config(Path(project_path)).get("people")
            explicit_people = dict(repo_people) if isinstance(repo_people, dict) else {}
        proj_people_uids = {uid for uid in explicit_people.values() if uid == user_id or uid not in guests}
        project_auth[project_path] = {
            "owners": proj_bots,
            "people_uids": proj_people_uids,
            "humans": {user_id, *proj_bots.values(), *proj_people_uids},
            "other_bot_owners": {owner for owner in proj_bots.values() if owner != user_id},
            "deliver": project.get("deliver", "addressed"),
            "primary": project["sessions"][0],
        }
    eff_bot_user = cfg.get("bot_user_id") or auto_bot_user
    targets = {user_id, eff_bot_user} if eff_bot_user else {user_id}
    return {
        "projects": projects,
        "channel_tokens": channel_tokens,
        "channel_main": channel_main,
        "session_checkouts": session_checkouts,
        "project_auth": project_auth,
        "channel_projects": channel_projects,
        "targets": targets,
        "eff_bot_user": eff_bot_user,
        "project_paths": tuple(cfg["projects"].keys()),
    }


def _cursor_file(directory: Path, user: str) -> Path:
    return slack_inbox.pid_file(directory, user).with_name(f"cursor-{user}.json")


def _read_cursors(path: Path) -> dict[str, str]:
    if slack_platform.lstat_if_exists(path) is None:
        return {}
    with slack_platform.open_private_read(path, binary=True) as stream:
        try:
            raw = json.load(stream)
        except ValueError:
            return {}
    if not isinstance(raw, dict):
        return {}
    return {
        ch: ts for ch, ts in raw.items()
        if isinstance(ch, str) and ch and isinstance(ts, str) and ts
    }


def _write_cursors(path: Path, cursors: dict[str, str]) -> None:
    slack_inbox.write_private_text(path, ".cursor", json.dumps(cursors, indent=2, sort_keys=True) + "\n")


def _parse_ts(value: str) -> Decimal | None:
    if not isinstance(value, str) or not value or not value[0].isdigit():
        return None
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() and parsed >= 0 else None


def _client_session_id(client) -> str | None:
    getter = getattr(client, "session_id", None)
    if callable(getter):
        try:
            sid = getter()
            return sid if isinstance(sid, str) and sid else None
        except Exception:
            return None
    return None


def _socket_connected(client) -> bool:
    check = getattr(client, "is_connected", None)
    if callable(check):
        try:
            return bool(check())
        except Exception:
            return False
    return True


def _probe_auth_test(
    web_client: WebClient, config: dict, logger: logging.Logger,
) -> tuple[str | None, list[str]]:
    needs_bot_user = not config.get("bot_user_id")
    try:
        auth = web_client.auth_test()
    except Exception:
        if needs_bot_user:
            logger.warning(
                "Could not resolve Slack bot user ID via auth.test; "
                "set bot_user_id in slack.toml to accept bot mentions."
            )
        return None, []
    auto_bot_user = None
    if needs_bot_user:
        resolved = auth.get("user_id") if hasattr(auth, "get") and auth.get("ok", True) else None
        auto_bot_user = resolved if isinstance(resolved, str) and resolved.startswith(("U", "W")) else None
    missing = ["files:read"] if slack_files._headers_missing_files_read(getattr(auth, "headers", None)) else []
    return auto_bot_user, missing


class _ListenerState:
    """Mutable state and event callbacks for one active Slack Socket Mode listener."""

    def __init__(self, directory: Path, config: dict) -> None:
        self.directory = directory
        self.config = config
        self.user = config["user_id"]
        init_projects, _, _, _ = slack_format.channel_routing(config)
        self.outcomes: OrderedDict[tuple[str, str], dict] = OrderedDict()
        self.dropped_unlisted = 0
        self.lock = Lock()
        self.reload_lock = Lock()
        self.catchup_lock = Lock()
        self.catchup_needed: set[str] = set(init_projects)
        self.live_high_water: dict[str, tuple[int, str]] = {}
        self.conn_gen = 0
        self.last_seen_session: str | None = None
        self.initial_catchup_started = False
        self.connect_ts = f"{time.time():.6f}"
        self.logger = logging.getLogger("forge.slack")
        self.cursor_path = _cursor_file(directory, self.user)
        self.delivered_path = self.cursor_path.with_name(f"delivered-{self.user}.json")
        (
            self.cursors,
            self.startup_cursors,
            self.outstanding_seen,
            self.seen,
            self.seen_ts,
        ) = slack_catchup.load_startup_state(
            self.cursor_path, self.delivered_path, init_projects,
            read_cursors=_read_cursors, parse_ts=_parse_ts, logger=self.logger,
        )
        self.sdk_log = logging.Logger("forge.slack.sdk")
        self.sdk_log.disabled = True
        self.stop = Event()
        self.web_client = WebClient(token=config["bot_token"], logger=self.sdk_log)
        self.react_client = slack_post.reaction_client(config["bot_token"])
        self.scope_tip_logged: set[str] = set()
        self.auto_bot_user, init_missing_scopes = _probe_auth_test(self.web_client, config, self.logger)
        self.missing_scopes: set[str] = set(init_missing_scopes)
        if "files:read" in self.missing_scopes:
            self.log_scope_tip_once("__files_read__", slack_files.MISSING_SCOPE_TIP)
        self.routing = _build_routing_state(config, self.auto_bot_user, self._guest_exclusions(config))
        self.last_stamps = _watched_stamps(directory, self.routing["project_paths"])
        self.local = slack_inbox.LocalInbox(
            directory, self.user, self.routing["projects"],
            session_checkouts=self.routing["session_checkouts"],
            on_delivered=lambda ch, ts: self.resolve_delivery(ch, ts, delivered=True),
            on_failed=lambda ch, ts: self.resolve_delivery(ch, ts, delivered=False),
            on_before_request=self.maybe_reload_config,
            status_extra=lambda: {
                "dropped_unlisted_mentions": self._dropped_unlisted_count(),
                "missing_scopes": self._missing_scopes(),
            },
        )
        self._seed_pending_receipts()

    def _seed_pending_receipts(self) -> None:
        for pending in self.local.pending_receipts():
            p_ch, p_ts, p_id = pending.get("channel"), pending.get("ts"), pending.get("event_id")
            if isinstance(p_id, str) and p_id:
                self.seen[p_id] = None
            if isinstance(p_ch, str) and p_ch and isinstance(p_ts, str) and p_ts:
                p_key = (p_ch, p_ts)
                self.seen_ts[p_key] = None
                if pending.get("via") == "channel_all":
                    continue
                entry = self.outcomes.get(p_key)
                if entry is None:
                    self.outcomes[p_key] = {"remaining": 1, "delivered": False, "reacted": False, "warned": True}
                else:
                    entry["remaining"] += 1

    def _guest_exclusions(self, cfg: dict) -> set[str]:
        if cfg.get("people_confirmed") is not True and any(
            isinstance(uid, str) and uid != self.user for uid in (cfg.get("people") or {}).values()
        ):
            self.logger.warning(
                "Ignoring unconfirmed slack.toml [people] entries; review [people], "
                "remove unwanted or guest entries, and add people_confirmed = true to slack.toml."
            )
        return slack_post.excluded_guest_ids(self.web_client, cfg, self.user, self.logger)

    def _dropped_unlisted_count(self) -> int:
        with self.lock:
            return self.dropped_unlisted

    def _missing_scopes(self) -> list[str]:
        with self.lock:
            scopes = set(self.missing_scopes)
            if "__files_read__" in self.scope_tip_logged:
                scopes.add("files:read")
            return sorted(scopes)

    def parse_ts(self, value: str) -> Decimal | None:
        return _parse_ts(value)

    def newer_ts(self, first: str | None, second: str | None) -> str | None:
        p1 = _parse_ts(first) if first is not None else None
        p2 = _parse_ts(second) if second is not None else None
        if p1 is None:
            return second if p2 is not None else None
        if p2 is None:
            return first
        return second if p2 > p1 else first

    def maybe_reload_config(self) -> None:
        with self.reload_lock:
            stamps = _watched_stamps(self.directory, self.routing["project_paths"])
            if stamps == self.last_stamps:
                return
            self.last_stamps = stamps
            try:
                reloaded = slack_format.config(self.directory)
            except (ValueError, OSError) as err:
                detail = slack_format._sanitize_log_text(str(err), self.config)
                self.logger.warning(
                    "Ignoring invalid Slack config reload (%s); keeping previous active routing.", detail,
                )
                return
            if reloaded["user_id"] != self.user or reloaded["team_id"] != self.config["team_id"]:
                self.logger.warning(
                    "Ignoring Slack config reload because user_id or team_id changed; "
                    "restart forge-slack listen to apply.",
                )
                return
            if reloaded["app_token"] != self.config["app_token"] or reloaded["bot_token"] != self.config["bot_token"]:
                self.logger.warning(
                    "Slack token changed on disk; restart forge-slack listen to reconnect with new tokens. "
                    "Applying updated routing rules.",
                )
            new_rt = _build_routing_state(reloaded, self.auto_bot_user, self._guest_exclusions(reloaded))
            self.routing = new_rt
            self.last_stamps = _watched_stamps(self.directory, new_rt["project_paths"])
            self.local.update_routing(new_rt["projects"], new_rt["session_checkouts"])
            self.logger.info("Reloaded Slack configuration.")

    def log_scope_tip_once(self, key: str, tip: str) -> None:
        should_log = False
        with self.lock:
            if key not in self.scope_tip_logged:
                self.scope_tip_logged.add(key)
                should_log = True
        if should_log:
            self.logger.warning("%s", tip)

    def resolve_delivery(self, channel: str, ts: str, *, delivered: bool) -> None:
        reaction = None
        key = (channel, ts)
        with self.lock:
            entry = self.outcomes.get(key)
            if entry is None:
                return
            entry["remaining"] -= 1
            if delivered:
                entry["delivered"] = True
                if not entry["reacted"]:
                    entry["reacted"] = True
                    reaction = "eyes"
            elif (entry["remaining"] <= 0 and not entry["delivered"]
                  and not entry["reacted"] and not entry["warned"]):
                entry["warned"] = True
                reaction = "warning"
            if entry["remaining"] <= 0:
                self.outcomes.pop(key, None)
        if reaction is not None:
            slack_post.add_reaction(self.react_client, channel, ts, reaction, self.logger)

    def mark_unarmed_warning(self, channel: str, ts: str) -> None:
        key = (channel, ts)
        should_warn = False
        with self.lock:
            entry = self.outcomes.get(key)
            if entry is None:
                return
            if not entry["delivered"] and not entry["warned"]:
                entry["warned"] = True
                should_warn = True
        if should_warn:
            slack_post.add_reaction(self.react_client, channel, ts, "warning", self.logger)

    def record_event_once(
        self, event_id: str, ts_key: tuple[str, str], *, init_reactions: int = 0, count_unlisted: bool = False,
    ) -> bool:
        with self.lock:
            if event_id in self.seen or ts_key in self.seen_ts:
                return False
            self.seen[event_id] = None
            # shortcut: recent IDs only, expand if Slack retries outlive this window.
            if len(self.seen) > 4096:
                self.seen.popitem(last=False)
            self.seen_ts[ts_key] = None
            if len(self.seen_ts) > 4096:
                self.seen_ts.popitem(last=False)
            if init_reactions:
                self.outcomes[ts_key] = {"remaining": init_reactions, "delivered": False, "reacted": False, "warned": False}
                if len(self.outcomes) > 4096:
                    self.outcomes.popitem(last=False)
            if count_unlisted:
                self.dropped_unlisted += 1
        return True

    def persist_cursors(self, snapshot: dict[str, str]) -> None:
        try:
            _write_cursors(self.cursor_path, snapshot)
        except (OSError, ValueError):
            self.logger.warning("Could not save Slack cursor file.")

    def persist_delivered(self, snapshot: dict[str, dict[str, str]]) -> None:
        if not snapshot and not self.delivered_path.exists():
            return
        try:
            slack_inbox.write_private_text(
                self.delivered_path, ".delivered", json.dumps(snapshot, indent=2, sort_keys=True) + "\n",
            )
        except (OSError, ValueError):
            self.logger.warning("Could not save Slack delivered-wake file.")

    def prune_outstanding_locked(self, channel: str, cutoff_ts: str | None) -> bool:
        cutoff = _parse_ts(cutoff_ts) if cutoff_ts is not None else None
        entries = self.outstanding_seen.get(channel)
        if cutoff is None or not entries:
            return False
        remaining = {ts: ev_id for ts, ev_id in entries.items() if (p := _parse_ts(ts)) is not None and p > cutoff}
        if len(remaining) == len(entries):
            return False
        if remaining:
            self.outstanding_seen[channel] = remaining
        else:
            self.outstanding_seen.pop(channel, None)
        return True

    def record_live_ts(self, channel: str, ts: str, event_id: str) -> None:
        parsed = _parse_ts(ts)
        if parsed is None:
            return
        cursor_snapshot = None
        delivered_snapshot = None
        with self.lock:
            cur_gen = self.conn_gen
            prev_hw = self.live_high_water.get(channel)
            prev_ts = prev_hw[1] if prev_hw is not None and prev_hw[0] == cur_gen else None
            self.live_high_water[channel] = (cur_gen, self.newer_ts(prev_ts, ts) or ts)
            if channel in self.catchup_needed:
                if (channel, ts) in self.seen_ts:
                    ch_seen = self.outstanding_seen.setdefault(channel, {})
                    if ch_seen.get(ts) != event_id:
                        ch_seen[ts] = event_id
                        while len(ch_seen) > 4096:
                            ch_seen.pop(next(iter(ch_seen)))
                        delivered_snapshot = {c: dict(v) for c, v in self.outstanding_seen.items() if v}
            else:
                current = self.cursors.get(channel)
                current_parsed = _parse_ts(current) if current is not None else None
                if current_parsed is None or parsed > current_parsed:
                    self.cursors[channel] = ts
                    cursor_snapshot = dict(self.cursors)
                    if self.prune_outstanding_locked(channel, ts):
                        delivered_snapshot = {c: dict(v) for c, v in self.outstanding_seen.items() if v}
        if cursor_snapshot is not None:
            self.persist_cursors(cursor_snapshot)
        if delivered_snapshot is not None:
            self.persist_delivered(delivered_snapshot)

    def process_message(self, message: dict, event_id: str, *, from_history: bool = False) -> None:
        rt = self.routing
        channel = message.get("channel")
        if (message.get("type") != "message" or channel not in rt["projects"]
                or message.get("subtype") not in (None, "bot_message", "file_share", "thread_broadcast")):
            return
        text, timestamp = message.get("text"), message.get("ts")
        parsed_ts = _parse_ts(timestamp) if isinstance(timestamp, str) and timestamp else None
        startup_floor = self.startup_cursors.get(channel)
        if parsed_ts is not None and startup_floor is not None and parsed_ts <= startup_floor:
            return
        try:
            self._route_message(message, channel, text, timestamp, event_id, rt, from_history=from_history)
        finally:
            if not from_history and isinstance(timestamp, str) and timestamp:
                self.record_live_ts(channel, timestamp, event_id)

    def _route_message(
        self, message: dict, channel: str, text: object, timestamp: object, event_id: str, rt: dict,
        *, from_history: bool = False,
    ) -> None:
        raw_thread = message.get("thread_ts")
        if raw_thread is None:
            thread, is_thread_reply = timestamp, False
        else:
            thread = raw_thread
            is_thread_reply = isinstance(raw_thread, str) and bool(raw_thread) and raw_thread != timestamp
        is_file_share = message.get("subtype") == "file_share"
        has_files = isinstance(message.get("files"), list) and any(isinstance(item, dict) for item in message["files"])
        if text is None and (is_file_share or has_files):
            text = ""
        if not all(isinstance(value, str) and value for value in (timestamp, event_id, thread)):
            return
        if not isinstance(text, str) or (not text and not (is_file_share or has_files)):
            return
        is_bot = bool(message.get("bot_id") or message.get("subtype") == "bot_message")
        ts_key = (channel, timestamp)
        if is_bot:
            routed = slack_routing.route_bot_message(
                self, message, channel, text, thread, ts_key, event_id, rt,
                is_thread_reply=is_thread_reply, is_file_share=is_file_share, has_files=has_files,
            )
        else:
            routed = slack_routing.route_human_message(
                self, message, channel, text, thread, ts_key, event_id, rt, is_thread_reply=is_thread_reply,
            )
        if routed is None:
            return
        slack_routing.deliver_routed_message(
            self, message, channel, text, timestamp, thread, ts_key, event_id, rt, routed,
            is_bot=is_bot, is_thread_reply=is_thread_reply, is_file_share=is_file_share,
            has_files=has_files, from_history=from_history,
        )

    def on_event(self, client, request) -> None:
        if request.envelope_id:
            client.send_socket_mode_response(SocketModeResponse(envelope_id=request.envelope_id))
        if request.type != "events_api":
            return
        payload = request.payload
        if payload.get("team_id") != self.config["team_id"]:
            return
        message = payload.get("event", {})
        event_id = payload.get("event_id")
        if not isinstance(message, dict) or not isinstance(event_id, str) or not event_id:
            return
        self.maybe_reload_config()
        self.process_message(message, event_id, from_history=False)

    def run_catchup(self, *, session_id: str | None = None, from_hello: bool = False) -> None:
        with self.lock:
            if self.stop.is_set():
                return
            if from_hello:
                if self.initial_catchup_started and session_id is not None and session_id == self.last_seen_session:
                    return
                self.initial_catchup_started = True
                self.last_seen_session = session_id
                self.conn_gen += 1
                self.catchup_needed.update(self.routing["projects"])
                self.live_high_water.clear()
                pass_gen = self.conn_gen
            else:
                if self.initial_catchup_started:
                    return
                self.initial_catchup_started = True
                self.last_seen_session = session_id
                pass_gen = self.conn_gen
        with self.catchup_lock:
            if self.stop.is_set():
                return
            with self.lock:
                if self.conn_gen != pass_gen:
                    return
            slack_catchup.catchup_channels(self, pass_gen, limit=HISTORY_CATCHUP_LIMIT)

    def on_socket_message(self, sock_client, message, _raw_message=None) -> None:
        if isinstance(message, dict) and message.get("type") == "hello":
            self.run_catchup(session_id=_client_session_id(sock_client), from_hello=True)

    def on_socket_close(self, _code=None, _reason=None) -> None:
        with self.lock:
            self.conn_gen += 1
            self.catchup_needed.update(self.routing["projects"])
            self.live_high_water.clear()


def listen(directory: Path, config: dict) -> None:
    state = _ListenerState(directory, config)
    inbox_path = slack_inbox.inbox(directory, state.user)
    pid_path = slack_inbox.pid_file(directory, state.user)
    with slack_inbox.open_inbox(inbox_path) as server:
        slack_inbox.write_pid_file(pid_path, os.getpid())
        inbox_thread = Thread(target=state.local.serve, args=(server, state.stop), daemon=True)
        inbox_thread.start()
        client = SocketModeClient(
            app_token=config["app_token"],
            auto_reconnect_enabled=True,
            logger=state.sdk_log,
            web_client=state.web_client,
        )
        state.local.set_is_connected(lambda: _socket_connected(client))

        def _handle_sigterm(_signum, _frame) -> None:
            state.stop.set()

        previous_handlers: list[tuple[int, object]] = []
        if threading.current_thread() is threading.main_thread():
            for sig_name in ("SIGTERM", "SIGBREAK"):
                sig = getattr(signal, sig_name, None)
                if sig is not None:
                    previous_handlers.append((sig, signal.signal(sig, _handle_sigterm)))
        close_error: Exception | None = None
        try:
            client.socket_mode_request_listeners.append(state.on_event)
            msg_listeners = getattr(client, "message_listeners", None)
            if isinstance(msg_listeners, list):
                msg_listeners.append(state.on_socket_message)
            close_listeners = getattr(client, "on_close_listeners", None)
            if isinstance(close_listeners, list):
                close_listeners.append(state.on_socket_close)
            state.connect_ts = f"{time.time():.6f}"
            client.connect()
            if not state.stop.is_set():
                state.local.set_connected(True)
                state.run_catchup(session_id=_client_session_id(client), from_hello=False)
                while not state.stop.wait(CONFIG_POLL_INTERVAL):
                    state.maybe_reload_config()
        except Exception:
            raise ValueError("Slack Socket Mode failed. Check the app token and the connection.") from None
        finally:
            state.local.set_connected(False)
            state.stop.set()
            for sig, prev in previous_handlers:
                signal.signal(sig, prev)
            try:
                client.close()
            except Exception as err:
                close_error = err
                state.logger.warning("Slack Socket Mode close failed (%s).", type(err).__name__)
            inbox_thread.join(timeout=2)
            slack_inbox.remove_pid_file(pid_path, os.getpid())
        if close_error is not None:
            raise ValueError(
                f"Slack Socket Mode did not close cleanly ({type(close_error).__name__})."
            ) from None
