"""Post project updates, threaded replies and confirmed Git claim notices to Slack."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import re
import subprocess
import sys
import types
from typing import Any
from urllib.parse import urlsplit

from forge.git import item_records as git_item_records, transport
from forge.state import Refused, item_records as state_item_records, slack_format, slack_inbox, slack_platform
from forge.workflows import run_records, slack_post_api
from forge.workflows.slack_post_api import (
    AUTH_ERRORS as AUTH_ERRORS,
    CHANNEL_ERRORS as CHANNEL_ERRORS,
    Iterable as Iterable,
    REACTION_TIMEOUT as REACTION_TIMEOUT,
    _DISCOVERY_MAX_PAGES as _DISCOVERY_MAX_PAGES,
    _VALID_PERSON_ID as _VALID_PERSON_ID,
    _candidate_person_names as _candidate_person_names,
    _error_code as _error_code,
    _rejection_message as _rejection_message,
    _scope_tip as _scope_tip,
    _try_remove_reaction as _try_remove_reaction,
    _valid_person_name as _valid_person_name,
    _web_client as _web_client,
    acknowledge_reply as acknowledge_reply,
    add_reaction as add_reaction,
    discover_channel_roster as discover_channel_roster,
    excluded_guest_ids as excluded_guest_ids,
    http as http,
    logging as logging,
    merge_discovered_people as merge_discovered_people,
    post_message as post_message,
    reaction_client as reaction_client,
    remove_reaction as remove_reaction,
    restricted_user_ids as restricted_user_ids,
)

ADDRESS = re.compile(r"^(?:forge-all|<@[UW][A-Za-z0-9]+>(?:[ \t]+[^\s:]+:)?)$")
_NAME_ADDRESS = re.compile(r"^@?([^\s:]+)(?: ([^\s:]+):)?$")
_TARGET_ADDRESS = re.compile(r"^<@([UW][A-Za-z0-9]+)>(?: ([^\s:]+):)?$")


def _validate_single_address(
    raw: str,
    people: Mapping[str, str] | None = None,
) -> str:
    address = re.sub(r"[ \t]+", " ", raw.strip())
    if ADDRESS.fullmatch(address):
        return address
    if not address.startswith("<@"):
        match = _NAME_ADDRESS.fullmatch(address)
        if match:
            raw_name, session = match.groups()
            lookup = {
                key.lower(): uid
                for key, uid in (people or {}).items()
                if isinstance(key, str) and isinstance(uid, str)
            }
            uid = lookup.get(raw_name.lower())
            if uid is not None:
                return f"<@{uid}> {session}:" if session else f"<@{uid}>"
            if people:
                configured = ", ".join(sorted(str(key) for key in people))
                raise ValueError(
                    f"Unknown Slack person '{raw_name}'. Configured [people]: {configured}. "
                    "Use one of those names, <@USER_ID>, <@USER_ID> <session>:, or forge-all."
                )
            raise ValueError(
                f"Unknown Slack person '{raw_name}'. Add names under [people] in slack.toml, "
                "or use <@USER_ID>, <@USER_ID> <session>:, or forge-all."
            )
    raise ValueError(
        "Address Slack sends with <@USER_ID>, <@USER_ID> <session>:, "
        "a configured [people] name, or forge-all."
    )


def _validate_address(
    to: str | Sequence[str] | None,
    people: Mapping[str, str] | None = None,
) -> str | None:
    if to is None:
        return None
    raw_items = [to] if isinstance(to, str) else list(to)
    if not raw_items:
        return None
    parts: list[str] = []
    for item in raw_items:
        if not isinstance(item, str):
            raise ValueError(
                "Address Slack sends with <@USER_ID>, <@USER_ID> <session>:, "
                "a configured [people] name, or forge-all."
            )
        for piece in item.split(","):
            if not piece.strip():
                raise ValueError(
                    "Address Slack sends with <@USER_ID>, <@USER_ID> <session>:, "
                    "a configured [people] name, or forge-all."
                )
            parts.append(piece)
    resolved: list[str] = []
    seen: set[str] = set()
    for part in parts:
        addr = _validate_single_address(part, people)
        if addr not in seen:
            seen.add(addr)
            resolved.append(addr)
    if "forge-all" in seen and len(resolved) > 1:
        raise ValueError(
            "Use forge-all by itself rather than combining it with other --to recipients."
        )
    return " ".join(resolved)


def _resolve_send_kind(kind: str | None, text: str) -> tuple[str, str]:
    if kind is not None:
        return slack_format.normalize_kind(kind), text
    default_kind = slack_format.normalize_kind(None)
    parsed, stripped = slack_format.parse_kind(text, default=default_kind)
    if parsed == "ask":
        return parsed, stripped if stripped.strip() else text
    return default_kind, text


def format_send(
    user_id: str,
    session: str,
    text: str,
    *,
    to: str | Sequence[str] | None = None,
    kind: str | None = None,
    people: Mapping[str, str] | None = None,
) -> str:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Provide a non-empty message to send.")
    address = _validate_address(to, people)
    normalized_kind, message_text = _resolve_send_kind(kind, text)
    return slack_format.format_envelope(
        user_id, session, message_text, kind=normalized_kind, address=address,
    )


def _clean_optional(value: str | None, flag: str, label: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"Pass a non-empty {label} for {flag}.")
    return cleaned


def _project_bots(data: dict[str, Any], project: dict[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(project, dict) and isinstance(project.get("bots"), dict):
        return project["bots"]
    return data.get("bots") if isinstance(data.get("bots"), dict) else {}


def _project_people(data: dict[str, Any], project: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if isinstance(project, dict) and isinstance(project.get("people"), dict):
        return project["people"]
    return data.get("people") if isinstance(data.get("people"), dict) else None


def _resolve_person(
    data: dict[str, Any],
    *,
    project: dict[str, Any] | None = None,
    cwd: Path | None = None,
    person: str | None = None,
) -> str:
    if isinstance(person, str) and person.strip():
        return person.strip()
    people = _project_people(data, project)
    mapped = slack_format.resolve_person_name(
        {"user_id": data.get("user_id"), "people": people} if people is not None else data,
    )
    if mapped:
        return mapped
    try:
        proc = subprocess.run(
            ["git", "config", "user.name"],
            cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
    except OSError:
        proc = None
    if proc is not None and proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return str(data["user_id"]).strip()


def _should_track_outgoing(
    data: dict[str, Any],
    project: dict[str, Any],
    chosen_session: str,
    address: str | None,
    normalized_kind: str,
) -> bool:
    if address is None:
        return True
    if address == "forge-all":
        return False
    match = _TARGET_ADDRESS.fullmatch(address)
    if not match:
        return False
    target_id, target_token = match.groups()
    my_user = data["user_id"]
    my_bot_user = data.get("bot_user_id")
    my_targets = {my_user, my_bot_user} if isinstance(my_bot_user, str) and my_bot_user else {my_user}
    if target_id in my_targets:
        _, channel_tokens, channel_main, _ = slack_format.channel_routing(data)
        channel = project["channel"]
        if target_token is None:
            main_session = channel_main.get(channel)
            return main_session is None or main_session == chosen_session
        resolved = channel_tokens.get(channel, {}).get(target_token)
        return resolved == chosen_session
    if target_token is not None or normalized_kind == "handoff":
        return False
    other_bot_owners = {
        owner for owner in _project_bots(data, project).values()
        if isinstance(owner, str) and owner != my_user
    }
    if target_id in other_bot_owners:
        return False
    people_uids = {
        uid for uid in (_project_people(data, project) or {}).values()
        if isinstance(uid, str)
    }
    return target_id in people_uids


def _sync_thread_tracking(
    data: dict[str, Any],
    project: dict[str, Any],
    chosen_session: str,
    address: str | None,
    normalized_kind: str,
    clean_thread: str | None,
    thread_ts: str,
    item: str | None = None,
) -> None:
    directory = slack_platform.config_dir()
    if not (directory / "slack").exists():
        return
    try:
        inbox_path = slack_inbox.inbox(directory, data["user_id"])
    except (OSError, ValueError):
        return
    if address == "forge-all":
        slack_inbox.notify_thread(
            inbox_path, "mark_thread_ambiguous", project["channel"], thread_ts,
        )
    elif _should_track_outgoing(data, project, chosen_session, address, normalized_kind):
        slack_inbox.notify_thread(
            inbox_path, "track_thread", project["channel"], thread_ts,
            session=chosen_session, item=item if normalized_kind == "ask" else None,
        )
    elif clean_thread is not None:
        slack_inbox.notify_thread(
            inbox_path, "untrack_thread", project["channel"], clean_thread, session=chosen_session,
        )


def _origin_pr_url(top: Path, number: int) -> str | None:
    done = run_records.run("git", "remote", "get-url", "origin", cwd=top)
    if done.returncode != 0:
        return None
    origin = done.stdout.strip()
    if not origin or Path(origin).is_absolute():
        return None
    if "://" not in origin:
        host, colon, path = origin.partition(":")
        if not colon:
            return None
        origin = f"ssh://{host}/{path}"
    parsed = urlsplit(origin)
    if parsed.scheme not in ("https", "http", "ssh", "git"):
        return None
    host = parsed.hostname or ""
    if not host:
        return None
    parts = [part for part in parsed.path.strip("/").removesuffix(".git").split("/") if part]
    if len(parts) < 2:
        return None
    scheme = "http" if parsed.scheme == "http" else "https"
    port = f":{parsed.port}" if parsed.port and parsed.port not in (80, 443, 22, 9418) else ""
    return f"{scheme}://{host}{port}/{'/'.join(parts)}/pull/{number}"


def _cached_pr_records(top: Path) -> list[dict[str, Any]]:
    from forge.workflows import board_facts

    records: list[dict[str, Any]] = []

    def extend_valid(rows: Any) -> None:
        if isinstance(rows, list):
            records.extend(row for row in rows if isinstance(row, dict))

    extend_valid(board_facts.cached_open_prs(top))
    cache = transport._common_path(top) / "forge" / "prs-cache.json"
    try:
        saved = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = None
    if isinstance(saved, dict):
        data = saved.get("data")
        if isinstance(data, dict):
            extend_valid(data.get("open"))
            weeks = data.get("weeks")
            if isinstance(weeks, list):
                for week in weeks:
                    if isinstance(week, dict):
                        extend_valid(week.get("prs"))
    return records


def _local_pr_link(cwd: Path | None, item: str | None) -> tuple[int, str | None] | None:
    if cwd is None or not item:
        return None
    from forge.workflows import time_records

    match = state_item_records.ITEM.fullmatch(item)
    if not match:
        return None
    try:
        top = transport.root(cwd)
    except (OSError, ValueError, Refused, subprocess.CalledProcessError):
        return None

    published_number: int | None = None
    try:
        events = time_records.read(top, "events")
    except (OSError, ValueError, Refused, subprocess.CalledProcessError):
        events = []
    for event in reversed(events):
        num = event.get("number")
        if (
            event.get("item") == item
            and event.get("event") == "pull request published"
            and isinstance(num, int)
            and not isinstance(num, bool)
            and num > 0
        ):
            published_number = num
            break

    try:
        records = _cached_pr_records(top)
    except (OSError, ValueError, Refused, subprocess.CalledProcessError):
        records = []

    if published_number is not None:
        for row in records:
            if row.get("number") == published_number and slack_format._valid_pr_url(row.get("url")):
                return published_number, str(row["url"])
        return published_number, _origin_pr_url(top, published_number)

    if match["task"]:
        branches = {f"task/{match['key']}-{match['task']}"}
    elif match["fix"]:
        branches = {f"fix/{item}", f"forge/{item}"}
    else:
        branches = {f"story/{item}"}
    try:
        state = git_item_records.read_state(item, top)
    except (OSError, ValueError, Refused):
        state = None
    if isinstance(state, dict) and isinstance(state.get("branch"), str) and state["branch"].strip():
        branches.add(state["branch"].strip())

    best_num: int | None = None
    best_url: str | None = None
    for row in records:
        if row.get("headRefName") not in branches:
            continue
        num = row.get("number")
        if not isinstance(num, int) or isinstance(num, bool) or num <= 0:
            continue
        url = str(row["url"]) if slack_format._valid_pr_url(row.get("url")) else None
        if best_num is None or num > best_num or (num == best_num and url and not best_url):
            best_num = num
            best_url = url
    if best_num is not None:
        return best_num, best_url or _origin_pr_url(top, best_num)
    return None


def _verified_unblocks(cwd: Path | None, item: str | None) -> list[str]:
    if cwd is None or not item:
        return []
    from forge.workflows import plan_records as story

    match = state_item_records.ITEM.fullmatch(item)
    if not match or not match["task"]:
        return []
    key = match["key"]
    try:
        top = transport.root(cwd)
        ref = story.landed_ref(top)
    except (OSError, ValueError, Refused, subprocess.CalledProcessError):
        return []
    if run_records.run("git", "rev-parse", "-q", "--verify", f"{ref}^{{commit}}", cwd=top).returncode != 0:
        return []
    try:
        if not git_item_records.merged(ref, item, top):
            return []
        shipped_path = state_item_records.state_path(item)
        shipped_at = story.merged_at(top, ref, shipped_path)
        if not shipped_at:
            return []
        shipped_commit = transport.git(
            "log", "--first-parent", "--diff-filter=A", "-1", "--format=%H", ref, "--", shipped_path,
            cwd=top,
        ).strip()
        own_plan = story.show(top, ref, f"plans/{key}.md")
        if not own_plan:
            return []
        own_parsed = story.parse(own_plan, top=top, ref=ref, key=key)
    except (OSError, ValueError, Refused, subprocess.CalledProcessError):
        return []

    candidate_stories: list[tuple[str, list[dict[str, Any]]]] = [(key, own_parsed["tasks"])]
    ls_plans = run_records.run("git", "ls-tree", "--name-only", ref, "plans/", cwd=top)
    if ls_plans.returncode == 0:
        for entry in sorted(ls_plans.stdout.splitlines()):
            name = entry.strip().removeprefix("plans/")
            if not name.endswith(".md"):
                continue
            other_key = name.removesuffix(".md")
            if other_key == key or not story.KEY.fullmatch(other_key):
                continue
            other_text = story.show(top, ref, f"plans/{other_key}.md")
            if not other_text or key not in other_text:
                continue
            try:
                other_parsed = story.parse(other_text, top=top, ref=ref, key=other_key)
            except (OSError, ValueError, Refused, subprocess.CalledProcessError):
                continue
            candidate_stories.append((other_key, other_parsed["tasks"]))

    merged_cache: dict[str, bool] = {item: True}
    merged_at_cache: dict[str, str] = {item: shipped_at}
    commit_cache: dict[str, str] = {item: shipped_commit}

    def is_merged(target: str) -> bool:
        if target not in merged_cache:
            try:
                merged_cache[target] = git_item_records.merged(ref, target, top)
            except (OSError, ValueError, Refused, subprocess.CalledProcessError):
                merged_cache[target] = False
        return merged_cache[target]

    def merged_after_shipped(dep: str) -> bool:
        if dep == item:
            return False
        if dep not in merged_at_cache:
            try:
                dep_path = state_item_records.state_path(dep)
                merged_at_cache[dep] = story.merged_at(top, ref, dep_path)
            except (OSError, ValueError, Refused, subprocess.CalledProcessError):
                merged_at_cache[dep] = ""
        dep_at = merged_at_cache[dep]
        if not dep_at:
            return True
        if dep_at > shipped_at:
            return True
        if dep_at < shipped_at:
            return False
        if dep not in commit_cache:
            try:
                dep_path = state_item_records.state_path(dep)
                commit_cache[dep] = transport.git(
                    "log", "--first-parent", "--diff-filter=A", "-1", "--format=%H", ref, "--", dep_path,
                    cwd=top,
                ).strip()
            except (OSError, ValueError, Refused, subprocess.CalledProcessError):
                commit_cache[dep] = ""
        dep_commit = commit_cache[dep]
        if not dep_commit or not shipped_commit:
            return True
        if dep_commit == shipped_commit:
            return False
        return run_records.run(
            "git", "merge-base", "--is-ancestor", shipped_commit, dep_commit, cwd=top,
        ).returncode == 0

    unblocked: list[str] = []
    seen: set[str] = set()
    for story_key, tasks in candidate_stories:
        for row in tasks:
            downstream = f"{story_key}/{row['id']}"
            if downstream in seen:
                continue
            after = row["after"]
            if item not in after:
                continue
            if is_merged(downstream):
                continue
            if not all(is_merged(dep) for dep in after):
                continue
            if any(merged_after_shipped(dep) for dep in after):
                continue
            seen.add(downstream)
            unblocked.append(downstream)
    return unblocked


def send(data: dict[str, Any], project: dict[str, Any], text: str, *,
         to: str | Sequence[str] | None = None, session: str | None = None,
         thread_ts: str | None = None, ack_ts: str | None = None,
         kind: str | None = None, item: str | None = None,
         host: str | None = None, name: str | None = None,
         person: str | None = None, cwd: Path | None = None) -> dict[str, Any]:
    chosen_session = session or project["sessions"][0]
    if chosen_session not in project["sessions"]:
        raise ValueError("Choose a session listed for this project in slack.toml.")
    clean_thread = _clean_optional(thread_ts, "--thread", "Slack timestamp")
    clean_ack = _clean_optional(ack_ts, "--ack-ts", "Slack timestamp")
    clean_item = _clean_optional(item, "--item", "item key")
    clean_host = _clean_optional(host, "--host", "host label")
    clean_name = _clean_optional(name, "--name", "coordinator name")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Provide a non-empty message to send.")
    explicit_people = _project_people(data, project)
    discovery_client = _web_client(data["bot_token"], timeout=REACTION_TIMEOUT)
    discovered_people, _discovered_bots, scope_tip = discover_channel_roster(
        discovery_client, project["channel"],
    )
    if scope_tip:
        print(scope_tip, file=sys.stderr)
    effective_people = merge_discovered_people(explicit_people, discovered_people)
    effective_project = {**project, "people": effective_people} if effective_people else project
    address = _validate_address(to, effective_people or None)
    normalized_kind, message_text = _resolve_send_kind(kind, text)
    body = slack_format.format_envelope(
        data["user_id"], chosen_session, message_text, kind=normalized_kind, address=address,
    )
    resolved_host = clean_host if clean_host is not None else slack_format.detect_host()
    resolved_machine = slack_format.resolve_machine(data)
    resolved_name = slack_format.resolve_coordinator_name(
        data, project, chosen_session, override=clean_name,
    )
    resolved_person = _resolve_person(data, project=effective_project, cwd=cwd, person=person)
    signature = slack_format.format_signature(
        app_name=slack_format.resolve_app_name(project),
        person=resolved_person,
        session=chosen_session,
        coordinator_name=resolved_name,
        host=resolved_host,
        machine=resolved_machine,
        item=clean_item,
        body=message_text,
    )
    pr_link = _local_pr_link(cwd, clean_item) if clean_item else None
    unblocks = (
        _verified_unblocks(cwd, clean_item)
        if clean_item and normalized_kind == "shipped"
        else []
    )
    meta = slack_format.format_item_meta(
        message_text,
        pr_number=pr_link[0] if pr_link else None,
        pr_url=pr_link[1] if pr_link else None,
        unblocks=unblocks,
    )
    blocks = slack_format.format_blocks(
        message_text,
        kind=normalized_kind,
        address=address,
        signature=signature,
        meta=meta,
        sender_user=data["user_id"],
        sender_session=chosen_session,
    )
    result = post_message(
        data["bot_token"], project["channel"], body, thread_ts=clean_thread, blocks=blocks,
    )
    _sync_thread_tracking(
        data, effective_project, chosen_session, address, normalized_kind, clean_thread, result["thread_ts"],
        item=clean_item,
    )
    result["kind"] = normalized_kind
    if clean_ack is not None:
        result["ack_ts"] = clean_ack
        acknowledge_reply(data["bot_token"], project["channel"], clean_ack)
    return result


def branch_created(porcelain: str, branch: str) -> bool:
    """True when `git push --porcelain` confirmed creating refs/heads/<branch>."""
    target = f"refs/heads/{branch}"
    for line in porcelain.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0] == "*":
            dest = parts[1].partition(":")[2] or parts[1]
            if dest == target:
                return True
    return False


def _starters(top: Path, ref: str = "--all") -> dict[str, str]:
    log = transport.git(
        "log", ref, "--reverse", "--diff-filter=A", "--no-renames", "--grep=^Start ",
        "--format=%x00%an%x00", "--name-only", "--", ".factory/stories", ".factory/fixes",
        cwd=top,
    ).split("\0")[1:]
    found: dict[str, str] = {}
    for name, paths in zip(log[::2], log[1::2]):
        for rel in paths.splitlines():
            if rel.endswith(".json"):
                found.setdefault(rel, name)
    return found


def _claim_details(top: Path, branch: str) -> tuple[str, str, str | None] | None:
    if not branch.startswith("task/"):
        return None
    from forge.workflows import review_records as review

    found = review.branch_item(branch, top)
    if found is None:
        return None
    item, _ = found
    state_rel = state_item_records.state_path(item)
    starter = _starters(top, branch).get(state_rel)
    if not starter:
        tag = f"refs/tags/forge-start/{branch}"
        if run_records.run("git", "show-ref", "--verify", "--quiet", tag, cwd=top).returncode == 0:
            starter = _starters(top, tag).get(state_rel)
    notice = slack_format.format_claim_text(item, branch, starter)
    return item, notice, starter


def claim_notice(top: Path, branch: str) -> tuple[str, str] | None:
    details = _claim_details(top, branch)
    if details is None:
        return None
    item, notice, _starter = details
    return item, notice


def announce_claim(top: Path, branch: str) -> None:
    details = _claim_details(top, branch)
    if details is None:
        return
    item, notice, starter = details
    directory = slack_platform.config_dir()
    if not (directory / "slack.toml").exists():
        return
    from forge.workflows import lane_state as machine

    try:
        data = slack_format.config(directory)
        checkout = machine.main_checkout(top)
        matched = slack_platform.find_project(data["projects"], checkout)
        if matched is None:
            return
        _key, project = matched
        send(data, project, notice, kind="claimed", item=item, person=starter, cwd=top)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        manual = f"forge-slack send --kind claimed --item {transport.quote(item)} {transport.quote(notice)}"
        print(
            f"Git claimed {item} on {branch}, but Slack did not accept the claim notice ({error}). "
            f"Share it manually with: {manual}",
            file=sys.stderr,
        )


def announce_if_created(top: Path, branch: str, porcelain: str) -> None:
    if branch.startswith("task/") and branch_created(porcelain, branch):
        announce_claim(top, branch)


def publish_start(top: Path, branch: str) -> None:
    """Create the remote claim only if nobody else has made it."""
    # Keep the original commit reachable after squash merges and branch cleanup.
    tag = f"refs/tags/forge-start/{branch}"
    transport.git("update-ref", tag, "HEAD", "", cwd=top)
    pushed = transport.run("git", "push", "--no-progress", "--porcelain", "--atomic", "--set-upstream",
                           f"--force-with-lease=refs/heads/{branch}:", f"--force-with-lease={tag}:",
                           "origin", branch, tag, cwd=top)
    if pushed.returncode:
        detail = "\n".join(part for part in (pushed.stdout.strip(), pushed.stderr.strip()) if part)
        print(f"Could not push {branch} to GitHub; the work stays local.\n{detail}", file=sys.stderr)
    else:
        announce_if_created(top, branch, pushed.stdout)


_SLACK_POST_API_SEAMS = frozenset(
    name for name, value in vars(slack_post_api).items()
    if not name.startswith("__") and name not in {"Any", "Iterable", "Mapping", "annotations"}
    and globals().get(name) is value
)


class _SlackPostModule(types.ModuleType):
    def __setattr__(self, name: str, value: Any) -> None:
        if name in _SLACK_POST_API_SEAMS:
            setattr(slack_post_api, name, value)
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        if name in _SLACK_POST_API_SEAMS:
            delattr(slack_post_api, name)
        super().__delattr__(name)


sys.modules[__name__].__class__ = _SlackPostModule
