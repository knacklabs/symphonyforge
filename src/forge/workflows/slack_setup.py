"""Guided, credential-safe setup for ~/.config/forge/slack.toml."""
from __future__ import annotations

from contextlib import contextmanager
import copy
from dataclasses import dataclass
import datetime
import getpass
import http.client
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import tomllib
from typing import Any
import warnings

from forge.state import slack_format, slack_platform
from forge.workflows import slack_post

_CHANNEL_ID = re.compile(r"^[CG][A-Za-z0-9]+$")
_TOKEN_SAFE = re.compile(r"^[\x21-\x7e]+$")


def _validate_token(value: str, *, prefix: str, name: str) -> None:
    if not value.startswith(prefix) or not _TOKEN_SAFE.fullmatch(value):
        raise ValueError(
            f"Provide a valid Slack {name} starting with {prefix} "
            "with no whitespace or control characters."
        )


def _read_tokens_from_stdin() -> tuple[str, str]:
    if sys.stdin.isatty():
        raise ValueError(
            "Refusing to read --tokens-stdin from an interactive terminal where tokens would be visible. "
            "Pipe or redirect the JSON payload into stdin, set FORGE_SLACK_APP_TOKEN and "
            "FORGE_SLACK_BOT_TOKEN, or run forge-slack setup interactively in a TTY."
        )
    raw = sys.stdin.read()
    if not raw.strip():
        raise ValueError("Provide a JSON object with app_token and bot_token on stdin.")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise ValueError("Provide valid JSON with app_token and bot_token on stdin.") from None
    if not isinstance(payload, dict):
        raise ValueError("Provide a JSON object with app_token and bot_token on stdin.")
    app_token = payload.get("app_token")
    bot_token = payload.get("bot_token")
    if not isinstance(app_token, str) or not isinstance(bot_token, str):
        raise ValueError("Provide string app_token and bot_token fields on stdin.")
    return app_token.strip(), bot_token.strip()


def _collect_tokens(*, non_interactive: bool, tokens_stdin: bool) -> tuple[str, str]:
    if tokens_stdin:
        if not non_interactive:
            raise ValueError(
                "Pass --non-interactive together with --tokens-stdin "
                "(stdin cannot supply both token JSON and interactive prompts)."
            )
        return _read_tokens_from_stdin()
    if non_interactive:
        app_token = (os.environ.get("FORGE_SLACK_APP_TOKEN") or "").strip()
        bot_token = (os.environ.get("FORGE_SLACK_BOT_TOKEN") or "").strip()
        if not app_token or not bot_token:
            raise ValueError(
                "Set FORGE_SLACK_APP_TOKEN and FORGE_SLACK_BOT_TOKEN, or pass --tokens-stdin, "
                "in --non-interactive mode."
            )
        return app_token, bot_token
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            app_token = getpass.getpass("Slack app-level token (xapp-...): ").strip()
            bot_token = getpass.getpass("Slack bot OAuth token (xoxb-...): ").strip()
    except (getpass.GetPassWarning, OSError, EOFError):
        raise ValueError(
            "Cannot hide terminal input for Slack tokens in this environment. "
            "Re-run in a terminal that supports hidden input, or use --non-interactive with "
            "FORGE_SLACK_APP_TOKEN and FORGE_SLACK_BOT_TOKEN or piped --tokens-stdin."
        ) from None
    if not app_token or not bot_token:
        raise ValueError("Provide both app_token (xapp-...) and bot_token (xoxb-...).")
    return app_token, bot_token


def _prompt_optional(label: str, default: str | None = None) -> str | None:
    suffix = f" [{default}]" if default else ""
    raw = input(f"{label}{suffix}: ").strip()
    if not raw:
        return default
    return raw


def _load_existing(path: Path) -> dict[str, Any] | None:
    if os.name == "nt" and slack_platform.lstat_if_exists(path.parent) is not None:
        slack_platform.verify_windows_dir(path.parent)
    if slack_platform.lstat_if_exists(path) is None:
        return None
    with slack_platform.open_private_read(path, binary=True) as stream:
        try:
            data = tomllib.load(stream)
        except (tomllib.TOMLDecodeError, UnicodeError):
            raise ValueError("Fix the TOML syntax in existing slack.toml before running setup.") from None
    return data if isinstance(data, dict) else {}


def _response_field(obj: Any, key: str) -> Any:
    if hasattr(obj, "get"):
        return obj.get(key)
    return None


def _auth_test(client: Any) -> tuple[str, str, str | None, str]:
    from slack_sdk.errors import SlackApiError, SlackClientError

    try:
        response = client.auth_test()
    except SlackApiError as error:
        code = _response_field(getattr(error, "response", None), "error")
        detail = f" ({code})" if isinstance(code, str) and code else ""
        raise ValueError(
            f"Slack auth.test failed{detail}. Check bot_token and reinstall the app if needed."
        ) from None
    except (SlackClientError, OSError, http.client.HTTPException, ValueError):
        raise ValueError(
            "Could not verify bot_token with Slack. Check bot_token and your network connection, then retry."
        ) from None
    if not _response_field(response, "ok"):
        code = _response_field(response, "error")
        detail = f" ({code})" if isinstance(code, str) and code else ""
        raise ValueError(
            f"Slack auth.test failed{detail}. Check bot_token and reinstall the app if needed."
        )
    team_id = _response_field(response, "team_id")
    bot_id = _response_field(response, "bot_id")
    bot_user_id = _response_field(response, "user_id")
    bot_name = _response_field(response, "user") or "your-bot"
    if not isinstance(team_id, str) or not team_id.startswith("T"):
        raise ValueError("Slack auth.test did not return a valid team_id.")
    if not isinstance(bot_id, str) or not bot_id:
        raise ValueError("Slack auth.test did not return a valid bot_id.")
    clean_bot_user = bot_user_id if isinstance(bot_user_id, str) and bot_user_id else None
    clean_bot_name = bot_name if isinstance(bot_name, str) and bot_name else "your-bot"
    return team_id, bot_id, clean_bot_user, clean_bot_name


def _channel_error(channel: str, bot_name: str, code: Any, needed: Any) -> ValueError:
    if code == "not_in_channel":
        return ValueError(
            f"Your Slack bot is not in channel {channel}. "
            f"Run /invite @{bot_name} in that channel, then retry forge-slack setup."
        )
    if code == "missing_scope":
        scope_detail = f" ({needed})" if isinstance(needed, str) and needed else ""
        return ValueError(
            f"Your Slack app is missing a required scope{scope_detail} to read channel {channel}. "
            "Add the scope in Slack app settings, reinstall the app to your workspace, and retry."
        )
    detail = f" ({code})" if isinstance(code, str) and code else ""
    return ValueError(
        f"Slack rejected channel check for {channel}{detail}. "
        "Check the channel ID and bot permissions, then retry."
    )


def _verify_channel(client: Any, channel: str, bot_name: str) -> None:
    from slack_sdk.errors import SlackApiError, SlackClientError

    try:
        response = client.conversations_history(channel=channel, limit=1)
    except SlackApiError as error:
        resp = getattr(error, "response", None)
        raise _channel_error(
            channel, bot_name, _response_field(resp, "error"), _response_field(resp, "needed"),
        ) from None
    except (SlackClientError, OSError, http.client.HTTPException, ValueError):
        raise ValueError(
            "Could not reach Slack to verify channel access. Check your network connection and retry."
        ) from None
    if not _response_field(response, "ok"):
        raise _channel_error(
            channel, bot_name,
            _response_field(response, "error"), _response_field(response, "needed"),
        )


def _toml_key(key: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    return json.dumps(key)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "nan"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, dict):
        pairs = ", ".join(f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in value.items())
        return "{" + pairs + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    raise ValueError(f"Unsupported value type in slack.toml: {type(value).__name__}")


def _is_array_of_tables(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(item, dict) for item in value)


def _render_table_entries(
    prefix: list[str],
    table: dict[str, Any],
    lines: list[str],
    *,
    preferred_order: tuple[str, ...] = (),
    skip_keys: frozenset[str] = frozenset(),
) -> None:
    subtables: list[tuple[str, dict[str, Any]]] = []
    arrays: list[tuple[str, list[dict[str, Any]]]] = []
    ordered_keys = [key for key in preferred_order if key in table and key not in skip_keys]
    ordered_keys.extend(key for key in table if key not in preferred_order and key not in skip_keys)
    for key in ordered_keys:
        value = table[key]
        if isinstance(value, dict):
            subtables.append((key, value))
        elif _is_array_of_tables(value):
            arrays.append((key, value))
        else:
            lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
    for key, subtable in subtables:
        sub_prefix = [*prefix, _toml_key(key)]
        lines.append("")
        lines.append(f"[{'.'.join(sub_prefix)}]")
        _render_table_entries(sub_prefix, subtable, lines)
    for key, items in arrays:
        arr_prefix = [*prefix, _toml_key(key)]
        for item in items:
            lines.append("")
            lines.append(f"[[{'.'.join(arr_prefix)}]]")
            _render_table_entries(arr_prefix, item, lines)


def _render_toml(data: dict[str, Any]) -> str:
    lines: list[str] = []
    top_order = (
        "app_token", "bot_token", "team_id", "user_id",
        "bot_user_id", "machine", "coordinator_name",
    )
    reserved_tables = frozenset({"bots", "people", "projects"})
    extra_tables: list[tuple[str, dict[str, Any]]] = []
    extra_arrays: list[tuple[str, list[dict[str, Any]]]] = []
    for key in top_order:
        if key in data:
            lines.append(f"{key} = {_toml_value(data[key])}")
    for key, value in data.items():
        if key in top_order or key in reserved_tables:
            continue
        if isinstance(value, dict):
            extra_tables.append((key, value))
        elif _is_array_of_tables(value):
            extra_arrays.append((key, value))
        else:
            lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
    lines.append("")
    lines.append("[bots]")
    for bot_id, owner in data.get("bots", {}).items():
        lines.append(f"{_toml_key(bot_id)} = {_toml_value(owner)}")
    people = data.get("people")
    if people:
        lines.append("")
        lines.append("[people]")
        for person_name, uid in people.items():
            lines.append(f"{_toml_key(person_name)} = {_toml_value(uid)}")
    for project_path, project in data.get("projects", {}).items():
        proj_prefix = ["projects", json.dumps(project_path)]
        lines.append("")
        lines.append(f"[{'.'.join(proj_prefix)}]")
        _render_table_entries(
            proj_prefix,
            project,
            lines,
            preferred_order=("channel", "sessions", "alias", "main"),
            skip_keys=frozenset({"names"}) if isinstance(project.get("names"), dict) else frozenset(),
        )
        names = project.get("names")
        if isinstance(names, dict) and names:
            lines.append("")
            lines.append(f"[{'.'.join([*proj_prefix, 'names'])}]")
            for sess, label in names.items():
                lines.append(f"{_toml_key(sess)} = {_toml_value(label)}")
    for key, table in extra_tables:
        table_prefix = [_toml_key(key)]
        lines.append("")
        lines.append(f"[{'.'.join(table_prefix)}]")
        _render_table_entries(table_prefix, table, lines)
    for key, items in extra_arrays:
        arr_prefix = [_toml_key(key)]
        for item in items:
            lines.append("")
            lines.append(f"[[{'.'.join(arr_prefix)}]]")
            _render_table_entries(arr_prefix, item, lines)
    return "\n".join(lines) + "\n"


@contextmanager
def _setup_lock(directory: Path):
    slack_platform.ensure_private_dir(directory, allow_existing_posix=True)
    lock_path = directory / "slack.toml.lock"
    with slack_platform.exclusive_lock(lock_path, blocking=True):
        yield


def _write_validated(directory: Path, candidate: dict[str, Any]) -> Path:
    rendered = _render_toml(candidate)
    slack_platform.ensure_private_dir(directory, allow_existing_posix=True)
    target = directory / "slack.toml"
    if os.name == "nt":
        slack_platform.reject_reparse_point(target)
    with tempfile.TemporaryDirectory(dir=directory, prefix=".slack-setup-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        slack_platform.restrict_private_path(tmp_root, is_dir=True)
        candidate_path = tmp_root / "slack.toml"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(candidate_path, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            if os.name == "nt":
                slack_platform.restrict_private_path(candidate_path, is_dir=False)
            slack_platform.private(candidate_path, os.fstat(handle.fileno()), stat.S_IFREG, 0o600)
            handle.write(rendered)
        slack_format.config(tmp_root)
        slack_platform.replace_file(candidate_path, target)
    return target


def _check_workspace(existing: dict[str, Any] | None, team_id: str) -> None:
    if existing is None:
        return
    existing_team = existing.get("team_id")
    if not isinstance(existing_team, str) or not existing_team.startswith("T"):
        raise ValueError(
            "Existing slack.toml is missing a valid team_id, so its workspace cannot be verified. "
            "Fix or remove it before running forge-slack setup; existing slack.toml was left untouched."
        )
    if existing_team != team_id:
        raise ValueError(
            f"Workspace mismatch: existing slack.toml belongs to team {existing_team}, "
            f"but this bot token belongs to team {team_id}. "
            "Existing slack.toml was left untouched."
        )


@dataclass
class _SetupInputs:
    user_id: str
    channel: str
    sessions: list[str]
    name: str | None
    alias: str | None
    machine: str | None
    secondary: bool | None


def _resolve_non_interactive_inputs(
    *,
    user_id: str | None,
    channel: str | None,
    repo_channel: str | None,
    sessions: list[str] | None,
    existing_sessions: list[str] | None,
    name: str | None,
    alias: str | None,
    repo_alias: str | None,
    existing_project: dict[str, Any] | None,
    machine_label: str | None,
    secondary: bool,
) -> _SetupInputs:
    resolved_user_id = (user_id or "").strip()
    if not resolved_user_id:
        raise ValueError("Pass --user-id (U... or W...) in --non-interactive mode.")
    resolved_channel = (channel if channel is not None else (repo_channel or "")).strip()
    if not resolved_channel:
        raise ValueError("Pass --channel (C... or G...) in --non-interactive mode.")
    if sessions is not None:
        resolved_sessions = [item.strip() for item in sessions]
    elif existing_sessions:
        resolved_sessions = list(existing_sessions)
    else:
        resolved_sessions = ["main"]
    resolved_name = name.strip() if name is not None else None
    if name is not None and not resolved_name:
        raise ValueError("Pass a non-empty name for --name.")
    if alias is not None:
        resolved_alias = alias.strip()
        if not resolved_alias:
            raise ValueError("Pass a non-empty alias for --alias.")
    elif existing_project and isinstance(existing_project.get("alias"), str) and existing_project.get("alias"):
        resolved_alias = None
    else:
        resolved_alias = repo_alias
    resolved_machine = machine_label.strip() if machine_label is not None else None
    if machine_label is not None and not resolved_machine:
        raise ValueError("Pass a non-empty value for --machine.")
    return _SetupInputs(
        user_id=resolved_user_id, channel=resolved_channel, sessions=resolved_sessions,
        name=resolved_name, alias=resolved_alias, machine=resolved_machine,
        secondary=True if secondary else None,
    )


def _resolve_interactive_inputs(
    *,
    checkout: Path,
    checkout_key: str,
    existing_uid: str | None,
    existing_projects: dict[str, Any] | None,
    existing_project: dict[str, Any] | None,
    existing_sessions: list[str] | None,
    repo_channel: str | None,
    repo_alias: str | None,
    user_id: str | None,
    channel: str | None,
    sessions: list[str] | None,
    name: str | None,
    alias: str | None,
    machine_label: str | None,
    secondary: bool,
) -> _SetupInputs:
    resolved_user_id = (
        user_id.strip() if user_id is not None
        else (_prompt_optional("Your Slack user ID (U... or W...)", existing_uid) or "")
    )
    default_channel = (
        existing_project.get("channel")
        if existing_project and isinstance(existing_project.get("channel"), str)
        else repo_channel
    )
    resolved_channel = (
        channel.strip() if channel is not None
        else (_prompt_optional("Slack channel ID (C... or G...)", default_channel) or "")
    )
    shared_peers = []
    for path_str, proj in (existing_projects or {}).items():
        if slack_platform.same_checkout(path_str, checkout_key) or not isinstance(proj, dict):
            continue
        peer_repo = slack_format.repo_slack_config(Path(path_str))
        peer_channel = proj.get("channel") or peer_repo.get("channel")
        if peer_channel == resolved_channel:
            eff_peer = dict(proj)
            if "alias" not in eff_peer and "alias" in peer_repo:
                eff_peer["alias"] = peer_repo["alias"]
            shared_peers.append(eff_peer)
    peer_tokens = {
        tok
        for peer in shared_peers
        for tok in (
            *(s for s in (peer.get("sessions") or []) if isinstance(s, str)),
            *([peer["alias"]] if isinstance(peer.get("alias"), str) and peer["alias"] else []),
        )
    }
    peer_has_main = any(peer.get("main", True) for peer in shared_peers)
    existing_alias = (
        existing_project.get("alias")
        if existing_project and isinstance(existing_project.get("alias"), str)
        else None
    )
    preferred_alias = existing_alias or repo_alias
    default_alias = (
        preferred_alias
        if preferred_alias and not (shared_peers and preferred_alias in peer_tokens)
        else None
    )
    if not default_alias and shared_peers:
        candidate_alias = checkout.name
        if (candidate_alias and candidate_alias.split() == [candidate_alias]
                and ":" not in candidate_alias and candidate_alias not in peer_tokens):
            default_alias = candidate_alias
    if sessions is not None:
        resolved_sessions = [item.strip() for item in sessions]
    else:
        if existing_sessions and not (shared_peers and any(s in peer_tokens for s in existing_sessions)):
            default_sessions = ", ".join(existing_sessions)
        elif shared_peers and "main" in peer_tokens:
            default_sessions = f"{default_alias}-main" if default_alias else "project-main"
        else:
            default_sessions = "main"
        sess_label = (
            "Session names (comma-separated, distinct on shared channel)"
            if shared_peers
            else "Session names (comma-separated)"
        )
        raw_sessions = _prompt_optional(sess_label, default_sessions) or default_sessions
        resolved_sessions = [part.strip() for part in re.split(r"[,\s]+", raw_sessions) if part.strip()]
    resolved_name = (
        name.strip() if name is not None
        else _prompt_optional("Your friendly name for [people] (optional)")
    )
    alias_label = (
        "Project alias (required for shared channel)"
        if shared_peers
        else "Project alias (optional)"
    )
    resolved_alias = (
        alias.strip() if alias is not None
        else _prompt_optional(alias_label, default_alias)
    )
    resolved_machine = (
        machine_label.strip() if machine_label is not None
        else _prompt_optional("Machine label (optional)")
    )
    if secondary:
        resolved_secondary: bool | None = True
    else:
        default_secondary = bool(
            (existing_project and existing_project.get("main") is False)
            or peer_has_main
        )
        prompt = (
            "Secondary machine/project (main = false)? [Y/n]: "
            if default_secondary
            else "Secondary machine/project (main = false)? [y/N]: "
        )
        raw_sec = input(prompt).strip().lower()
        if not raw_sec:
            resolved_secondary = True if default_secondary else None
        elif raw_sec in ("y", "yes"):
            resolved_secondary = True
        else:
            resolved_secondary = False
    return _SetupInputs(
        user_id=resolved_user_id, channel=resolved_channel, sessions=resolved_sessions,
        name=resolved_name, alias=resolved_alias, machine=resolved_machine,
        secondary=resolved_secondary,
    )


def _verify_retained_channels(
    client: Any,
    latest: dict[str, Any] | None,
    latest_projects: dict[str, Any] | None,
    *,
    bot_token: str,
    bot_name: str,
    checkout_key: str,
    verified_channels: set[str],
) -> None:
    if latest is None or latest.get("bot_token") == bot_token or not isinstance(latest_projects, dict):
        return
    for proj_path, proj in latest_projects.items():
        if slack_platform.same_checkout(proj_path, checkout_key) or not isinstance(proj, dict):
            continue
        retained_channel = proj.get("channel")
        if not (isinstance(retained_channel, str) and retained_channel):
            retained_channel = slack_format.repo_slack_config(Path(proj_path)).get("channel")
        if (isinstance(retained_channel, str) and retained_channel
                and retained_channel not in verified_channels):
            _verify_channel(client, retained_channel, bot_name)
            verified_channels.add(retained_channel)


def _merge_setup_config(
    *,
    latest: dict[str, Any] | None,
    latest_project: dict[str, Any] | None,
    target_project_key: str,
    app_token: str,
    bot_token: str,
    team_id: str,
    bot_id: str,
    bot_user_id: str,
    inputs: _SetupInputs,
    channel: str | None,
    alias: str | None,
    repo_channel: str | None,
    repo_alias: str | None,
    repo_slack: dict[str, Any],
    discovered_people: dict[str, str],
) -> tuple[dict[str, Any], dict[str, str], dict[str, str], str | None, list[tuple[str, str]]]:
    candidate: dict[str, Any] = copy.deepcopy(latest) if latest is not None else {}
    candidate["app_token"] = app_token
    candidate["bot_token"] = bot_token
    candidate["team_id"] = team_id
    candidate["user_id"] = inputs.user_id
    if "bot_user_id" in candidate:
        if bot_user_id:
            candidate["bot_user_id"] = bot_user_id
        else:
            candidate.pop("bot_user_id", None)
    if inputs.machine:
        candidate["machine"] = inputs.machine

    bots = dict(candidate.get("bots") or {}) if isinstance(candidate.get("bots"), dict) else {}
    existing_bot_owner = bots.get(bot_id)
    if existing_bot_owner is not None and existing_bot_owner != inputs.user_id:
        raise ValueError(
            f"Bot {bot_id} is already mapped to {existing_bot_owner} in [bots] "
            f"(refusing to reassign it to {inputs.user_id}). Existing slack.toml was left untouched."
        )
    bots[bot_id] = inputs.user_id
    candidate["bots"] = bots

    canonical_name: str | None = None
    people = dict(candidate.get("people") or {}) if isinstance(candidate.get("people"), dict) else {}
    if inputs.name:
        matched_key = next(
            (key for key in people if isinstance(key, str) and key.lower() == inputs.name.lower()),
            None,
        )
        if matched_key is not None:
            if people[matched_key] != inputs.user_id:
                raise ValueError(
                    f"Teammate name '{matched_key}' is already mapped to {people[matched_key]} in [people] "
                    f"(refusing to reassign it to {inputs.user_id}). Existing slack.toml was left untouched."
                )
            canonical_name = matched_key
        else:
            people[inputs.name] = inputs.user_id
            canonical_name = inputs.name
    repo_people = repo_slack.get("people") if isinstance(repo_slack.get("people"), dict) else {}
    explicit_lower = {
        key.lower() for key in (*people.keys(), *repo_people.keys()) if isinstance(key, str)
    }
    explicit_uids = {
        uid for uid in (*people.values(), *repo_people.values()) if isinstance(uid, str)
    }
    unlisted_people = [
        (disc_name, disc_uid)
        for disc_name, disc_uid in discovered_people.items()
        if disc_name.lower() not in explicit_lower and disc_uid not in explicit_uids
    ]
    if people:
        candidate["people"] = people

    projects = (
        dict(candidate.get("projects") or {})
        if isinstance(candidate.get("projects"), dict)
        else {}
    )
    project_entry = dict(latest_project) if latest_project is not None else {}
    inherit_channel = (
        channel is None
        and repo_channel is not None
        and inputs.channel == repo_channel
        and not (isinstance(project_entry.get("channel"), str) and project_entry.get("channel"))
    )
    inherit_alias = (
        alias is None
        and repo_alias is not None
        and inputs.alias == repo_alias
        and not (isinstance(project_entry.get("alias"), str) and project_entry.get("alias"))
    )
    if not inherit_channel:
        project_entry["channel"] = inputs.channel
    project_entry["sessions"] = inputs.sessions
    if inputs.secondary is True:
        project_entry["main"] = False
    elif inputs.secondary is False and "main" in project_entry:
        project_entry["main"] = True
    if inputs.alias and not inherit_alias:
        project_entry["alias"] = inputs.alias
    projects[target_project_key] = project_entry
    candidate["projects"] = projects
    return candidate, bots, people, canonical_name, unlisted_people


def _format_setup_summary(
    *,
    saved: Path,
    team_id: str,
    bot_id: str,
    bot_user_id: str,
    target_project_key: str,
    inputs: _SetupInputs,
    canonical_name: str | None,
    candidate: dict[str, Any],
    bots: dict[str, str],
    people: dict[str, str],
    unlisted_people: list[tuple[str, str]],
    discovered_bots: list[dict[str, Any]],
    repo_slack: dict[str, Any],
    discovery_tip: str | None,
) -> str:
    bot_user_note = f", bot_user_id {bot_user_id}" if bot_user_id else ""
    perm_note = "owner-only Windows permissions" if os.name == "nt" else "mode 0600"
    output = [
        f"Saved private Slack configuration to {saved} ({perm_note}).",
        f"Verified workspace {team_id}, bot {bot_id}{bot_user_note}, and channel {inputs.channel}.",
        f"Registered project {target_project_key} with sessions {', '.join(inputs.sessions)}.",
        "",
        "Share with teammates (add these lines to their slack.toml):",
        "  Under [bots]:",
        f"    {_toml_key(bot_id)} = {_toml_value(inputs.user_id)}",
    ]
    share_name = canonical_name or slack_post.slack_format.resolve_person_name(candidate, inputs.user_id)
    if share_name:
        output.append("  Under [people]:")
        output.append(f"    {_toml_key(share_name)} = {_toml_value(inputs.user_id)}")
    output.extend([
        "",
        "Or share once in this repo's forge.toml (token-free):",
        "  [slack.bots]",
        f"  {_toml_key(bot_id)} = {_toml_value(inputs.user_id)}",
    ])
    if share_name:
        output.extend([
            "  [slack.people]",
            f"  {_toml_key(share_name)} = {_toml_value(inputs.user_id)}",
        ])
    if unlisted_people:
        output.append("")
        output.append(
            "Discovered channel members (not auto-authorized; add approved entries to [people] or [slack.people]):"
        )
        for disc_name, disc_uid in unlisted_people:
            output.append(f"  {_toml_key(disc_name)} = {_toml_value(disc_uid)}")
    if candidate.get("people_confirmed") is not True and any(
        isinstance(uid, str) and uid != inputs.user_id for uid in people.values()
    ):
        output.extend([
            "",
            "Legacy [people] entries in slack.toml are ignored by forge-slack listen until confirmed: "
            "review [people], remove unwanted or guest entries, and add people_confirmed = true.",
        ])
    other_bots = [item for item in discovered_bots if item["bot_id"] != bot_id]
    if other_bots:
        repo_bots = repo_slack.get("bots") if isinstance(repo_slack.get("bots"), dict) else {}
        all_known_bots = {**repo_bots, **bots}
        output.append("")
        output.append(
            "Discovered channel bots (not auto-authorized; add approved entries to [bots] or [slack.bots]):"
        )
        for entry in other_bots:
            bid = entry["bot_id"]
            bname = entry["name"]
            buid = entry["user_id"]
            existing_owner = all_known_bots.get(bid)
            if isinstance(existing_owner, str) and existing_owner:
                output.append(
                    f"  {_toml_key(bid)} = {_toml_value(existing_owner)}  "
                    f"# {bname} ({buid}; already authorized)"
                )
            else:
                output.append(f'  {_toml_key(bid)} = "<OWNER_USER_ID>"  # {bname} ({buid})')
    if discovery_tip:
        output.extend(["", discovery_tip])
    return "\n".join(output)


def run_setup(
    directory: Path,
    *,
    checkout: Path,
    non_interactive: bool = False,
    tokens_stdin: bool = False,
    user_id: str | None = None,
    channel: str | None = None,
    sessions: list[str] | None = None,
    name: str | None = None,
    alias: str | None = None,
    machine_label: str | None = None,
    secondary: bool = False,
) -> str:
    existing_path = directory / "slack.toml"
    existing = _load_existing(existing_path)
    repo_slack = slack_format.repo_slack_config(checkout)
    repo_channel = repo_slack.get("channel") if isinstance(repo_slack.get("channel"), str) else None
    repo_alias = repo_slack.get("alias") if isinstance(repo_slack.get("alias"), str) else None

    app_token, bot_token = _collect_tokens(non_interactive=non_interactive, tokens_stdin=tokens_stdin)
    _validate_token(app_token, prefix="xapp-", name="app_token")
    _validate_token(bot_token, prefix="xoxb-", name="bot_token")

    checkout_key = str(checkout)
    existing_projects = existing.get("projects") if isinstance(existing, dict) else None
    matched_existing = (
        slack_platform.find_project(existing_projects, checkout)
        if isinstance(existing_projects, dict)
        else None
    )
    existing_project = matched_existing[1] if matched_existing is not None else None
    existing_sessions = (
        [item for item in existing_project["sessions"] if isinstance(item, str) and item]
        if existing_project and isinstance(existing_project.get("sessions"), list) and existing_project.get("sessions")
        else None
    )
    if non_interactive:
        inputs = _resolve_non_interactive_inputs(
            user_id=user_id, channel=channel, repo_channel=repo_channel,
            sessions=sessions, existing_sessions=existing_sessions,
            name=name, alias=alias, repo_alias=repo_alias,
            existing_project=existing_project, machine_label=machine_label, secondary=secondary,
        )
    else:
        inputs = _resolve_interactive_inputs(
            checkout=checkout, checkout_key=checkout_key,
            existing_uid=existing.get("user_id") if existing else None,
            existing_projects=existing_projects, existing_project=existing_project,
            existing_sessions=existing_sessions, repo_channel=repo_channel, repo_alias=repo_alias,
            user_id=user_id, channel=channel, sessions=sessions,
            name=name, alias=alias, machine_label=machine_label, secondary=secondary,
        )

    if not slack_format.USER_ID_PATTERN.fullmatch(inputs.user_id):
        raise ValueError("Provide a valid Slack user ID starting with U or W.")
    if not _CHANNEL_ID.fullmatch(inputs.channel):
        raise ValueError("Provide a valid Slack channel ID starting with C or G.")

    client = slack_post._web_client(bot_token)
    team_id, bot_id, bot_user_id, bot_name = _auth_test(client)
    _check_workspace(existing, team_id)
    _verify_channel(client, inputs.channel, bot_name)
    discovered_people, discovered_bots, discovery_tip = slack_post.discover_channel_roster(client, inputs.channel)
    verified_channels = {inputs.channel}

    with _setup_lock(directory):
        latest = _load_existing(existing_path)
        latest_projects = latest.get("projects") if isinstance(latest, dict) else None
        matched_latest = (
            slack_platform.find_project(latest_projects, checkout)
            if isinstance(latest_projects, dict)
            else None
        )
        target_project_key = matched_latest[0] if matched_latest is not None else checkout_key
        latest_project = matched_latest[1] if matched_latest is not None else None
        _check_workspace(latest, team_id)
        _verify_retained_channels(
            client, latest, latest_projects,
            bot_token=bot_token, bot_name=bot_name,
            checkout_key=checkout_key, verified_channels=verified_channels,
        )
        if non_interactive and sessions is None and latest_project is not None:
            latest_sessions = (
                [item for item in latest_project["sessions"] if isinstance(item, str) and item]
                if isinstance(latest_project.get("sessions"), list) and latest_project.get("sessions")
                else None
            )
            if latest_sessions:
                inputs.sessions = list(latest_sessions)
        candidate, bots, people, canonical_name, unlisted_people = _merge_setup_config(
            latest=latest, latest_project=latest_project, target_project_key=target_project_key,
            app_token=app_token, bot_token=bot_token, team_id=team_id,
            bot_id=bot_id, bot_user_id=bot_user_id, inputs=inputs,
            channel=channel, alias=alias, repo_channel=repo_channel, repo_alias=repo_alias,
            repo_slack=repo_slack, discovered_people=discovered_people,
        )
        try:
            saved = _write_validated(directory, candidate)
        except ValueError as error:
            if latest is not None and "left untouched" not in str(error):
                raise ValueError(f"{error} Existing slack.toml was left untouched.") from None
            raise

    return _format_setup_summary(
        saved=saved, team_id=team_id, bot_id=bot_id, bot_user_id=bot_user_id,
        target_project_key=target_project_key, inputs=inputs, canonical_name=canonical_name,
        candidate=candidate, bots=bots, people=people, unlisted_people=unlisted_people,
        discovered_bots=discovered_bots, repo_slack=repo_slack, discovery_tip=discovery_tip,
    )
