"""forge-cloud: a person connects this machine to Symphony Cloud, checks it, and disconnects it.

The connection is off until a person runs forge-cloud connect in an interactive terminal, confirms
the privacy disclosure, and approves the request in their browser. Nothing in a repository, a
settings file, or the environment can turn it on or point it elsewhere.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import platform
import re
import subprocess
import sys
import time
import unicodedata
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from forge import __version__
from forge.adapters import cloud_http
from forge.git.settings import _pin
from forge.git.transport import _common_path, forge_dir, root, run
from forge.state import Refused, cloud_spool, event_log, refuse, slack_platform
from forge.state.item_records import now
from forge.workflows import ask_tool, lane_state

REFUSALS = {
    "cloud_unreachable": ("Symphony Cloud did not answer at {url}.", "forge-cloud connect"),
    "cloud_denied": ("The request was cancelled in the browser.", "forge-cloud connect"),
    "cloud_expired": ("The request was not approved within {minutes} minutes.", "forge-cloud connect"),
    "cloud_not_connected": ("This machine is not connected to Symphony Cloud.", "forge-cloud connect"),
    "cloud_bad_url": ("{url} must be an https:// origin (or a localhost http:// origin) with no path or query.",
                      f"forge-cloud connect --url {cloud_spool.DEFAULT_URL}"),
    "cloud_bad_verification_url": ("Symphony Cloud returned an unsafe approval URL. Nothing changed.",
                                   "forge-cloud connect"),
    "cloud_bad_user_code": ("Symphony Cloud returned an unsafe user code. Nothing changed.",
                            "forge-cloud connect"),
    "cloud_person_only": ("Only a person, in their own interactive terminal, connects, disconnects, "
                          "or enables Symphony Cloud.", "forge-cloud status"),
    "cloud_cancelled": ("Connection cancelled. Nothing changed.", "forge-cloud connect"),
    "cloud_host_not_confirmed": ("The host name typed did not match {host}, or there was no terminal "
                                 "to type it in.", "forge-cloud connect"),
    "cloud_busy": ("Too many connect requests came from this network. Try again in {wait}.",
                   "forge-cloud connect"),
    "cloud_enable_unavailable": ("Team reminder enablement is not available in this Forge build.",
                                 "forge-cloud status"),
    "cloud_token_rejected": ("Symphony Cloud rejected the new connection token.", "forge-cloud connect"),
    "cloud_cleanup_incomplete": ("Could not remove all local Symphony Cloud files: {paths}.",
                                 "forge-cloud disconnect"),
}
# Presence (even empty string) indicates an agent shell or worker subprocess.
_AGENT_MARKS = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_THREAD_ID",
    "CODEX_SANDBOX",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_AGENT",
    "FORGE_WORKER",
    "FORGE_RUNNER",
    "FORGE_BOX_GUEST",
)
CONSENT = """\
Forge's Cloud connector shows your work in progress to everyone in your workspace who can see the
repository, under your GitHub login: the step each item is in, how long it has waited and why,
review rounds, token counts, and validated model names.
It shows the members of your workspaces that this machine is connected, and since when.
{git}Forge's Cloud connector never sends code, prompts, plan text, findings, questions, or file paths.
Item names are sent only as connection-keyed hashes.
Only repositories your workspace has added to Symphony Cloud report. The rest stay on this machine.
To see what would be sent: forge-cloud show --preview
"""
CONSENT_GIT = """\
At connect, once, it also receives the name and email address from your git settings and shows them
to the members of your workspaces.
"""
REASONS = {
    "not_held": "This repository does not report: Symphony Cloud does not hold it.",
    "not_github": "This repository does not report: its origin remote is not on github.com.",
    "no_remote": "This repository does not report: it has no origin remote.",
    "pinned_older": (f"This repository does not report: forge.toml pins a Forge release older than "
                     f"{cloud_spool.CLOUD_SINCE}."),
}
ENDED = "The Symphony Cloud connection has ended. Next: forge-cloud connect"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_HOSTED = re.compile(r"hosted:github\.com/([^/]+)/([^/]+)")
_HASH = re.compile(r"[0-9a-f]{64}")
_RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}")
_USER_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_GIT_EMAIL = re.compile(r"[!-;=?A-~]+@[!-;=?A-~]+")
_BIDI = set("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_LIST_LIMIT = 5000


def _url_identity(raw: str) -> tuple[str, str, int]:
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port if parts.port is not None else (443 if scheme == "https" else 80)
    return scheme, host, port


def _base_url(raw: str) -> str:
    """Validate an origin-only server URL: https anywhere, or plain http on loopback only."""
    if not cloud_http.is_safe_url(raw):
        refuse(REFUSALS["cloud_bad_url"], url=raw)
    parts = urlsplit(raw)
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        refuse(REFUSALS["cloud_bad_url"], url=raw)
    return raw.rstrip("/")


def machine_name() -> str:
    """The host name up to its first dot, held to the pattern Cloud accepts."""
    name = re.sub(r"[^A-Za-z0-9 ._-]", "-", platform.node().split(".")[0])[:64]
    return name if re.match(r"[A-Za-z0-9]", name) else "machine"


def git_identity() -> dict[str, str]:
    """Read git user.name and user.email once for connect; invalid or unset values are omitted."""
    found: dict[str, str] = {}
    for field, key in (("git_name", "user.name"), ("git_email", "user.email")):
        try:
            value = run("git", "config", "--get", key, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            continue
        if field == "git_name":
            usable = (1 <= len(value) <= 100 and not _BIDI & set(value)
                      and not any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in value))
        else:
            usable = 3 <= len(value) <= 254 and _GIT_EMAIL.fullmatch(value) is not None
        if usable:
            found[field] = value
    return found


def _person_only(*, require_tty: bool = False) -> None:
    """Refuse agent shells (even when env markers are empty) and, for connect, non-TTY streams."""
    if any(name in os.environ for name in _AGENT_MARKS):
        refuse(REFUSALS["cloud_person_only"])
    if require_tty and (not sys.stdin.isatty() or not sys.stdout.isatty()):
        refuse(REFUSALS["cloud_person_only"])


def _checkout() -> tuple[Path, Path] | None:
    found = run("git", "rev-parse", "--show-toplevel")
    if found.returncode or not found.stdout.strip():
        return None
    top = Path(found.stdout.strip())
    return top, forge_dir(top)


def _day(text: Any) -> str:
    """Locale-independent English day format (e.g. '1 Jan 2027')."""
    try:
        at = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return "an unknown date"
    return f"{at.day} {_MONTHS[at.month - 1]} {at.year}"


def _pinned_older(top: Path, first: str = cloud_spool.CLOUD_SINCE) -> bool:
    try:
        pin = _pin((top / "forge.toml").read_text(encoding="utf-8"))
    except OSError:
        return False
    release, since = _RELEASE.match(pin), _RELEASE.match(first)
    return bool(release and since and pin != __version__
                and tuple(map(int, release.groups())) < tuple(map(int, since.groups())))


def _check_new_list(token: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Verify a newly issued token against GET /api/forge/repos without touching saved state."""
    answer = cloud_http.repos(token["base_url"], token["token"])
    entries = answer.data.get("repos")
    if answer.status == 200 and isinstance(entries, list) and len(entries) <= _LIST_LIMIT:
        repos = [{"id": entry["id"], "name_hash": entry["name_hash"]} for entry in entries
                 if isinstance(entry, dict) and isinstance(entry.get("id"), int)
                 and not isinstance(entry.get("id"), bool)
                 and isinstance(entry.get("name_hash"), str) and _HASH.fullmatch(entry["name_hash"])]
        after = answer.data.get("refresh_after")
        saved = {"fetched_at": now(), "token_id": token["token_id"], "repos": repos,
                 "refresh_after": after if isinstance(after, (int, float)) and not isinstance(after, bool) else 3600}
        return saved, ""
    if answer.status == 401:
        return None, "ended"
    problem = "sign_in_required" if answer.status == 503 and answer.error == "sign_in_required" else "unavailable"
    return None, problem


def _bind_checkout(top: Path, folder: Path, token: dict[str, Any], listing: dict[str, Any],
                   *, announced: bool = True) -> dict[str, Any]:
    found = run("git", "config", "--get", "remote.origin.url", cwd=top)
    url = found.stdout.strip() if found.returncode == 0 else ""
    hosted = _HOSTED.fullmatch(ask_tool._normalize_origin(url, base=top)) if url else None
    owner, name = hosted.groups() if hosted else ("", "")
    repo_id = None
    if not url:
        reason: str | None = "no_remote"
    elif not hosted:
        reason = "not_github"
    elif _pinned_older(top):
        reason = "pinned_older"
    else:
        wanted = cloud_spool.name_hash(token["token_id"], owner, name)
        repo_id = next((entry["id"] for entry in listing.get("repos") or ()
                        if entry["name_hash"] == wanted), None)
        reason = None if repo_id is not None else "not_held"
    bound = {
        "state": "tracked" if reason is None else "untracked",
        "repo_id": repo_id,
        "owner": owner or None,
        "name": name or None,
        "reason": reason,
        "origin": cloud_spool.origin_hash(url),
        "token_id": token["token_id"],
        "checked_at": now(),
        "recheck_at": None,
        "announced": announced,
    }
    cloud_spool.write_json_private(cloud_spool.binding_file(folder), bound)
    return bound


def _approved(base: str, device: dict[str, Any]) -> dict[str, Any]:
    """Poll until status is explicitly approved, denied, expired, or the request runs out."""
    minutes = max(1, round(device["expires_in"] / 60))
    interval = max(0.05, float(device["interval"]))
    deadline = time.monotonic() + float(device["expires_in"])
    pause = interval
    while time.monotonic() + pause < deadline:
        time.sleep(pause)
        answer = cloud_http.poll_device(base, device["device_code"])
        if answer.status == 200:
            state = answer.data.get("status")
            if state == "approved":
                return answer.data
            if state == "denied":
                refuse(REFUSALS["cloud_denied"])
            if state == "expired":
                break
            if state == "pending":
                pause = interval
                continue
            refuse(REFUSALS["cloud_unreachable"], url=base)
        pause = interval
        if answer.status == 429:
            interval += 1.0
            wait = min(answer.retry_after or 0, 600)
            pause = max(interval, wait)
        elif answer.error == "slow_down":
            interval += 5.0
            pause = interval
        elif answer.error == "access_denied":
            refuse(REFUSALS["cloud_denied"])
        elif answer.error == "expired_token":
            break
    refuse(REFUSALS["cloud_expired"], minutes=minutes)


def _display_host(scheme: str, host: str, port: int, default_port: int) -> str:
    return f"{host}:{port}" if (scheme == "https" and port != 443) or (scheme == "http" and port != 80) else host


def connect(args: argparse.Namespace) -> int:
    _person_only(require_tty=False)
    base = _base_url(args.url or cloud_spool.DEFAULT_URL)
    _person_only(require_tty=True)
    target = _url_identity(base)
    default = _url_identity(cloud_spool.DEFAULT_URL)
    is_default = target == default
    scheme, host, port = target
    default_host = default[1]
    shown_host = _display_host(scheme, host, port, default[2])
    warning = f"Warning: this connects to {shown_host}, not {default_host}."
    if not is_default:
        print(warning, flush=True)
        try:
            print(f"Type {shown_host} to go on: ", end="", flush=True)
            typed = input().strip()
        except (EOFError, KeyboardInterrupt):
            refuse(REFUSALS["cloud_host_not_confirmed"], host=shown_host)
        if typed != shown_host:
            refuse(REFUSALS["cloud_host_not_confirmed"], host=shown_host)

    name = machine_name()
    system = {"darwin": "macos", "linux": "linux", "win32": "windows"}.get(sys.platform, "other")
    claimed = {} if args.no_git_identity else git_identity()

    # Show full privacy disclosure and claimed identity BEFORE any HTTP request.
    print(CONSENT.format(git=CONSENT_GIT if claimed else ""))
    if not is_default:
        print(warning)
    print(f"Machine name: {name}")
    if args.no_git_identity:
        print("Git identity: (omitted)")
    elif claimed:
        print(f"Git name: {claimed.get('git_name', '(omitted)')}")
        print(f"Git email: {claimed.get('git_email', '(omitted)')}")
    else:
        print("Git identity: (omitted)")
    try:
        print("Press Enter to continue, or Ctrl-C to cancel: ", end="", flush=True)
        answer = input()
    except (EOFError, KeyboardInterrupt):
        refuse(REFUSALS["cloud_cancelled"])
    if answer != "":
        refuse(REFUSALS["cloud_cancelled"])

    started = cloud_http.start_device(
        base, {"device_name": name, "os": system, "forge_version": __version__, **claimed},
    )
    if started.status == 429:
        wait = started.retry_after
        minutes = max(1, round(wait / 60)) if wait and 0 < wait < 86400 else None
        refuse(REFUSALS["cloud_busy"], wait="a few minutes" if minutes is None else
               f"about {minutes} {'minute' if minutes == 1 else 'minutes'}")
    device = started.data
    page = device.get("verification_url")
    user_code = device.get("user_code")
    usable = (
        started.status == 200
        and isinstance(device.get("device_code"), str) and bool(device.get("device_code"))
        and all(isinstance(device.get(key), (int, float)) and not isinstance(device.get(key), bool)
                and device[key] > 0 for key in ("expires_in", "interval"))
    )
    if not usable:
        refuse(REFUSALS["cloud_unreachable"], url=base)
    if not isinstance(user_code, str) or not _USER_CODE.fullmatch(user_code):
        refuse(REFUSALS["cloud_bad_user_code"])
    if not isinstance(page, str) or not cloud_http.is_safe_url(page):
        refuse(REFUSALS["cloud_bad_verification_url"])

    print(f"Open this page and approve the request:\n  {page}\n"
          f"User code: {user_code}\n"
          f"Waiting for approval. This request lasts {max(1, round(device['expires_in'] / 60))} minutes.",
          flush=True)
    if not args.no_browser and is_default:
        webbrowser.open(page, new=2)

    granted = _approved(base, device)
    login = granted.get("github_login") or granted.get("login")
    if not (isinstance(granted.get("token"), str) and bool(granted["token"])
            and isinstance(login, str) and _LOGIN.fullmatch(login)
            and isinstance(granted.get("token_id"), str) and cloud_spool._UUID.fullmatch(granted["token_id"])):
        refuse(REFUSALS["cloud_unreachable"], url=base)

    old = cloud_spool.read_token()
    token = {
        "version": 1,
        "base_url": base,
        "token": granted["token"],
        "token_id": granted["token_id"],
        "github_login": login,
        "device_name": name,
        "connected_at": now(),
        "expires_at": granted.get("expires_at") if isinstance(granted.get("expires_at"), str) else None,
    }
    # Validate the new token against /api/forge/repos BEFORE retiring the previous connection or queues.
    listing, problem = _check_new_list(token)
    if problem == "ended":
        refuse(REFUSALS["cloud_token_rejected"])
    cloud_spool.write_json_private(cloud_spool.token_file(), token)
    for flag in (cloud_spool.ended_file(), cloud_spool.quiet_file()):
        flag.unlink(missing_ok=True)
    if listing is not None:
        cloud_spool.write_json_private(cloud_spool.repos_file(), listing)
    if old and old.get("token") != token["token"]:
        cloud_http.revoke(old["base_url"], old["token"])
    for checkout in _known_checkouts():
        try:
            repo_folder = _common_path(checkout) / "forge"
            cloud_spool.clear_stale_spools(repo_folder, keep_token_id=token["token_id"])
            fpath = cloud_spool.flush_file(repo_folder)
            if fpath.exists() and cloud_spool.read_json(fpath).get("token_id") != token["token_id"]:
                fpath.unlink(missing_ok=True)
        except Exception:
            continue
    here = _checkout()
    bound = _bind_checkout(here[0], here[1], token, listing, announced=True) if (
        here and listing is not None
    ) else None
    count = len((listing or {}).get("repos") or ())
    if problem:
        print(f"Connected as @{login}.\nSymphony Cloud could not check your repositories just now.")
    elif not count:
        print(f"Connected as @{login}. No repository of yours is in a Symphony Cloud workspace yet, "
              "so nothing is sent.")
    else:
        print(f"Connected as @{login}. {count} "
              f"{'repository of yours reports' if count == 1 else 'repositories of yours report'} "
              "to Symphony Cloud.")
        if bound and bound["state"] == "tracked":
            print(f"This repository reports as {bound['owner']}/{bound['name']}.")
    print("Work in any other repository stays on this machine.\nTo disconnect: forge-cloud disconnect")
    return 0


def status(args: argparse.Namespace) -> int:
    if not cloud_spool.token_file().exists():
        print("Not connected to Symphony Cloud.")
        return 0
    token = cloud_spool.read_token()
    if not token or cloud_spool.ended_file().exists():
        print(ENDED)
        return 0
    login = token.get("github_login") or token.get("login") or "unknown"
    print(f"Connected to {token['base_url']} as @{login} since {_day(token.get('connected_at'))}. "
          f"Machine name: {token.get('device_name')}.")
    here = _checkout()
    if here:
        top, folder = here
        bound = cloud_spool.binding(folder, token["token_id"])
        if bound and bound["state"] == "tracked":
            print(f"This repository reports to Symphony Cloud as {bound['owner']}/{bound['name']}.")
        elif bound and bound.get("reason") in REASONS:
            print(REASONS[bound["reason"]])
        else:
            print("This repository has not been matched against Symphony Cloud yet.")
        raw_flush = cloud_spool.read_json(cloud_spool.flush_file(folder))
        flush = raw_flush if raw_flush.get("token_id") == token["token_id"] else {}
        waiting = len(cloud_spool.waiting_rows(folder, token["token_id"]))
        last_sent = flush.get("last_sent_at")
        sent_text = "Nothing sent yet." if not last_sent else f"Last sent {_day(last_sent)}."
        print(f"{sent_text} {waiting} {'row waits' if waiting == 1 else 'rows wait'} to be sent.")
        fail_count = flush.get("fail_count") or 0
        last_error = flush.get("last_error")
        if fail_count or last_error:
            detail = f": {last_error}" if last_error else ""
            print(f"Delivery health: failing ({fail_count} recent {'failure' if fail_count == 1 else 'failures'}{detail}).")
        else:
            print("Delivery health: ok.")
    if token.get("expires_at"):
        print(f"This connection lasts until {_day(token.get('expires_at'))}.")
    return 0


def show(args: argparse.Namespace) -> int:
    top = root()
    folder = forge_dir(top)
    count = max(args.tail, 0)
    if args.preview:
        found = run("git", "config", "--get", "remote.origin.url", cwd=top)
        hosted = (_HOSTED.fullmatch(ask_tool._normalize_origin(found.stdout, base=top))
                  if found.returncode == 0 and found.stdout.strip() else None)
        would = {"state": "tracked", "owner": hosted[1], "name": hosted[2]} if hosted else None
        events = event_log._read(folder)
        scanned = events[-count:] if count else []
        preview_key = cloud_spool.read_token().get("token_id") or ""
        rows = cloud_spool.rows_for(scanned, would, key=preview_key)
        dropped = len(scanned) - len(rows)
        print(f"Preview: {len(scanned)} local events scanned -> {len(rows)} rows included, "
              f"{dropped} dropped; 0 free-text fields.")
        lines = [json.dumps(row, separators=(",", ":")) for row in rows]
    else:
        token = cloud_spool.read_token()
        if not token:
            refuse(REFUSALS["cloud_not_connected"])
        waiting = cloud_spool.waiting_rows(folder, token["token_id"])
        lines = waiting[-count:] if count else []
    for line in lines:
        print(line)
    return 0


def enable(args: argparse.Namespace) -> int:
    """Delegate team rollout marker creation to forge.workflows.cloud_notices (part ROLLOUT)."""
    try:
        cloud_notices = importlib.import_module("forge.workflows.cloud_notices")
    except ModuleNotFoundError:
        refuse(REFUSALS["cloud_enable_unavailable"])
    return cloud_notices.enable(args)


def _known_checkouts() -> list[Path]:
    checkouts: list[Path] = [Path.cwd()]
    seen = {str(Path.cwd())}
    for path in lane_state.remembered():
        key = str(path)
        if key not in seen:
            seen.add(key)
            checkouts.append(path)
    try:
        listed = (cloud_spool.config_dir() / "repos").read_text(encoding="utf-8").splitlines()
    except OSError:
        listed = []
    for line in listed:
        if line and line not in seen:
            seen.add(line)
            checkouts.append(Path(line))
    return checkouts


def disconnect(args: argparse.Namespace) -> int:
    _person_only()
    was_connected = cloud_spool.token_file().exists()
    slack_platform.ensure_private_dir(cloud_spool.config_dir(), allow_existing_posix=True)
    slack_platform.write_private_text(cloud_spool.quiet_file(), "cloud", "")
    token = cloud_spool.read_token() if was_connected else {}
    base = token.get("base_url") or cloud_spool.DEFAULT_URL
    reached = bool(token) and cloud_http.revoke(base, token["token"]).status in (200, 204, 401)
    for path in (cloud_spool.token_file(), cloud_spool.repos_file(), cloud_spool.ended_file()):
        path.unlink(missing_ok=True)
    remaining: list[Path] = []
    cwd = Path.cwd()
    for checkout in _known_checkouts():
        try:
            if not checkout.exists():
                continue
            repo_folder = _common_path(checkout) / "forge"
        except Exception:
            if checkout == cwd:
                try:
                    if not (checkout / ".git").exists():
                        continue
                except OSError:
                    pass
            remaining.append(checkout)
            continue
        remaining.extend(cloud_spool.forget_repo(repo_folder))
    if remaining:
        refuse(REFUSALS["cloud_cleanup_incomplete"], paths=", ".join(str(p) for p in remaining))
    if not was_connected:
        print("Not connected. Forge will not mention Symphony Cloud on this machine again.")
        return 0
    is_default = _url_identity(base) == _url_identity(cloud_spool.DEFAULT_URL)
    if reached:
        print("Disconnected. Nothing more is sent from this machine.")
    elif is_default:
        print(f"Disconnected on this machine, but could not reach Symphony Cloud.\n"
              f"Remove this machine at {base}/account")
    else:
        print("Disconnected on this machine, but could not reach the receiver.\n"
              "Remove this machine on that receiver if it supports revocation.")
    if is_default:
        print(f"Rows already in Symphony Cloud are deleted after 30 days, or now from your account page:\n"
              f"  {base}/account")
    else:
        print("Remote retention and account removal depend on that receiver.")
    return 0


def main(argv: list[str] | None = None) -> int:
    slack_platform.configure_stdio()
    parser = argparse.ArgumentParser(
        prog="forge-cloud",
        description="Connect this machine to Symphony Cloud, which shows work in progress. "
                    "Run by a person, never by an agent.",
    )
    commands = parser.add_subparsers(dest="command", required=True, title="commands")
    joining = commands.add_parser("connect", help="Connect this machine after you approve it in the browser")
    joining.add_argument("--url", metavar="BASE", help="Another Symphony Cloud server address")
    joining.add_argument("--no-browser", action="store_true", help="Print the page address without opening it")
    joining.add_argument("--no-git-identity", action="store_true",
                         help="Omit git user.name and user.email from the connect request")
    commands.add_parser("status", help="Say whether this machine is connected and delivery health")
    showing = commands.add_parser("show", help="Print queued rows; sends nothing")
    showing.add_argument("--tail", type=int, default=20, metavar="N", help="How many rows or events (default 20)")
    showing.add_argument("--preview", action="store_true",
                         help="Print what the last N local events would become, connected or not")
    commands.add_parser("enable", help="Commit plans/cloud.json to tell this repository's developers")
    commands.add_parser("disconnect", help="Revoke the connection and delete its files from this machine")
    args = parser.parse_args(argv)
    try:
        return {"connect": connect, "status": status, "show": show, "enable": enable,
                "disconnect": disconnect}[args.command](args)
    except Refused as refusal:
        print(refusal, file=sys.stderr)
        return refusal.code
    except KeyboardInterrupt:
        return 130
