"""forge-cloud: a person connects this machine to Symphony Cloud, checks it, and disconnects it.

The connection is off until a person runs forge-cloud connect and approves it in their browser.
Nothing in a repository, a settings file or the environment can turn it on or point it elsewhere.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import sys
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from forge import __version__
from forge.adapters import cloud_http
from forge.git.origin import _normalize_origin
from forge.git.transport import _common_path, forge_dir, root, run
from forge.state import Refused, cloud_spool, event_log, refuse
from forge.state.item_records import now
from forge.workflows import cloud_send

REFUSALS = {
    "cloud_unreachable": ("Symphony Cloud did not answer at {url}.", "forge-cloud connect"),
    "cloud_denied": ("The request was cancelled in the browser.", "forge-cloud connect"),
    "cloud_expired": ("The request was not approved within {minutes} minutes.", "forge-cloud connect"),
    "cloud_not_connected": ("This machine is not connected to Symphony Cloud.", "forge-cloud connect"),
    "cloud_bad_url": ("{url} must start with https://, or be a localhost address.",
                      f"forge-cloud connect --url {cloud_spool.DEFAULT_URL}"),
    "cloud_person_only": ("Only a person connects or disconnects Symphony Cloud.", "forge-cloud status"),
}
CONSENT = """\
Symphony Cloud shows your work in progress to everyone in your workspace who can see the
repository, under your GitHub login: the step each item is in, how long it has waited and why,
review rounds, tokens, and the model.
It never receives code, prompts, plan text, findings, questions, file paths, or emails.
Item names are sent only as an unsalted hash. A short name could be guessed from it.
Only repositories your workspace has added to Symphony Cloud report. The rest stay on this machine.
To see exactly what would be sent: forge-cloud show --preview
"""
_TOKEN = re.compile(r"sfc_[A-Za-z0-9_-]{43}")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
_CODE = re.compile(r"[A-Z]{4}(?:-[A-Z]{4})?")
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def _base_url(raw: str) -> str:
    """The address to connect to: https anywhere, or plain http on this machine only."""
    try:
        parts = urlsplit(raw)
        host, _ = parts.hostname, parts.port  # reading the port checks it
    except ValueError:
        refuse(REFUSALS["cloud_bad_url"], url=raw)
    allowed = host and (parts.scheme == "https" or parts.scheme == "http" and host in _LOCAL_HOSTS)
    if not allowed or parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        refuse(REFUSALS["cloud_bad_url"], url=raw)
    return raw.rstrip("/")


def machine_name() -> str:
    """The host name up to its first dot, held to the pattern Cloud accepts. Never typed."""
    name = re.sub(r"[^A-Za-z0-9 ._-]", "-", platform.node().split(".")[0])[:64]
    return name if re.match(r"[A-Za-z0-9]", name) else "machine"


def _person_only() -> None:
    if os.environ.get("FORGE_WORKER"):
        refuse(REFUSALS["cloud_person_only"])


def _checkout() -> tuple[Path, Path] | None:
    """This checkout and its Forge directory, or None outside a git repository."""
    found = run("git", "rev-parse", "--show-toplevel")
    if found.returncode or not found.stdout.strip():
        return None
    top = Path(found.stdout.strip())
    return top, forge_dir(top)


def _day(text: Any) -> str:
    try:
        at = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return "an unknown date"
    return f"{at.day} {at:%b %Y}"


def _approved(base: str, device: dict[str, Any]) -> dict[str, Any]:
    """Poll until the person approves, cancels, or the request runs out."""
    minutes = max(1, round(device["expires_in"] / 60))
    interval = max(0.2, float(device["interval"]))
    deadline = time.monotonic() + device["expires_in"]
    while time.monotonic() + interval < deadline:
        time.sleep(interval)
        answer = cloud_http.poll_device(base, device["device_code"])
        if answer.status == 200:
            return answer.data
        if answer.status == 429 or answer.error == "slow_down":
            interval += 5
        elif answer.error == "access_denied":
            refuse(REFUSALS["cloud_denied"])
        elif answer.error == "expired_token":
            break
    refuse(REFUSALS["cloud_expired"], minutes=minutes)


def connect(args: argparse.Namespace) -> int:
    _person_only()
    base = _base_url(args.url or cloud_spool.DEFAULT_URL)
    host = urlsplit(base).hostname
    name = machine_name()
    system = {"darwin": "macos", "linux": "linux", "win32": "windows"}.get(sys.platform, "other")
    started = cloud_http.start_device(base, {"device_name": name, "os": system, "forge_version": __version__})
    device = started.data
    page = device.get("verification_uri_complete")
    shown = urlsplit(page) if isinstance(page, str) else None
    usable = (started.status == 200 and shown is not None and isinstance(device.get("device_code"), str)
              and (shown.scheme, shown.hostname, shown.port) == (urlsplit(base).scheme, host, urlsplit(base).port)
              and isinstance(device.get("confirm_code"), str) and _CODE.fullmatch(device["confirm_code"])
              and all(isinstance(device.get(key), (int, float)) and not isinstance(device.get(key), bool)
                      and device[key] > 0 for key in ("expires_in", "interval")))
    if not usable or not isinstance(page, str) or re.search(r"\s", page):
        refuse(REFUSALS["cloud_unreachable"], url=base)
    if host != urlsplit(cloud_spool.DEFAULT_URL).hostname:
        print(f"Warning: this connects to {host}, not {urlsplit(cloud_spool.DEFAULT_URL).hostname}.")
    print(CONSENT)
    print(f"Open this page and approve the request:\n  {page}\n"
          f"The page will ask for this confirmation code: {device['confirm_code']}\n"
          f'Check that the page shows the machine name "{name}".\n'
          f"Waiting for approval. This request lasts {max(1, round(device['expires_in'] / 60))} minutes.",
          flush=True)
    if sys.stdout.isatty() and not args.no_browser:  # for a person at a terminal; never in a pipe or a test
        webbrowser.open(page, new=2)
    granted = _approved(base, device)
    login = granted.get("login")
    if not (isinstance(granted.get("token"), str) and _TOKEN.fullmatch(granted["token"])
            and isinstance(login, str) and _LOGIN.fullmatch(login)
            and isinstance(granted.get("token_id"), str) and cloud_spool._UUID.fullmatch(granted["token_id"])):
        refuse(REFUSALS["cloud_unreachable"], url=base)
    old = cloud_spool.read_token()
    token = {"version": 1, "base_url": base, "token": granted["token"], "token_id": granted["token_id"],
             "login": login, "device_name": name, "connected_at": now(),
             "expires_at": granted.get("expires_at") if isinstance(granted.get("expires_at"), str) else None}
    cloud_send._private(cloud_spool.token_file(), json.dumps(token, indent=2) + "\n")
    cloud_spool.ended_file().unlink(missing_ok=True)
    if old:
        cloud_http.revoke(old["base_url"], old["token"])  # the earlier sign-in; a failure changes nothing
    listing, problem = cloud_send.fetch_list(token)
    here = _checkout()
    bound = cloud_send.bind(here[0], here[1], token, listing, announced=True) if here else None
    count = len(listing.get("repos") or ())
    if problem:
        print(f"Connected as @{login}.\nSymphony Cloud could not check your repositories just now.")
    elif not count:
        print(f"Connected as @{login}. No repository of yours is in a Symphony Cloud workspace yet, "
              "so nothing is sent.")
    else:
        print(f"Connected as @{login}. {count} {'repository of yours reports' if count == 1 else 'repositories of yours report'} "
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
    listing, problem = cloud_send.fetch_list(token) if token and not cloud_send.ended() else ({}, "ended")
    if problem == "ended":
        print(cloud_send.ENDED)
        return 0
    print(f"Connected to {token['base_url']} as @{token.get('login')} since {_day(token.get('connected_at'))}. "
          f"Machine name: {token.get('device_name')}.")
    if here := _checkout():
        top, folder = here
        bound = cloud_send.bind(top, folder, token, listing, announced=True)
        if bound["state"] == "tracked":
            print(f"This repository reports to Symphony Cloud as {bound['owner']}/{bound['name']}.")
            sent = cloud_send._time(cloud_spool.read_json(cloud_spool.flush_file(folder)).get("last_sent_at"))
            waiting = len(cloud_spool.waiting_rows(folder, token["token_id"]))
            spool = cloud_spool.spool_file(folder, token["token_id"])
            minutes = int((datetime.fromisoformat(now()) - sent).total_seconds() // 60) if sent else None
            print(("Nothing sent yet." if minutes is None else
                   f"Last sent {minutes} {'minute' if minutes == 1 else 'minutes'} ago.")
                  + f" {waiting} {'row waits' if waiting == 1 else 'rows wait'} to be sent."
                  + (" The spool is full, so new rows are being dropped."
                     if spool.exists() and spool.stat().st_size >= cloud_spool.SPOOL_CAP else ""))
        else:
            print(cloud_send.REASONS[bound["reason"]])
    print(f"This connection lasts until {_day(token.get('expires_at'))}.")
    if problem == "sign_in_required":
        print(f"Sign in at {token['base_url']} once so Symphony Cloud can check your repositories.")
    elif problem:
        print("Symphony Cloud could not check your repositories just now.")
    return 0


def show(args: argparse.Namespace) -> int:
    top = root()
    folder = forge_dir(top)
    count = max(args.tail, 0)
    if args.preview:
        # As if this checkout reported: a pull request row needs the repository its origin names.
        found = run("git", "config", "--get", "remote.origin.url", cwd=top)
        hosted = (cloud_send._HOSTED.fullmatch(_normalize_origin(found.stdout, base=top))
                  if found.returncode == 0 and found.stdout.strip() else None)
        would = {"state": "tracked", "owner": hosted[1], "name": hosted[2]} if hosted else None
        events = event_log._read(folder)
        lines = [json.dumps(row, separators=(",", ":"))
                 for row in cloud_spool.rows_for(events[-count:] if count else [], would)]
    else:
        token = cloud_spool.read_token()
        if not token:
            refuse(REFUSALS["cloud_not_connected"])
        waiting = cloud_spool.waiting_rows(folder, token["token_id"])
        lines = waiting[-count:] if count else []
    for line in lines:
        print(line)
    return 0


def disconnect(args: argparse.Namespace) -> int:
    _person_only()
    if not cloud_spool.token_file().exists():
        refuse(REFUSALS["cloud_not_connected"])
    token = cloud_spool.read_token()
    base = token.get("base_url") or cloud_spool.DEFAULT_URL
    reached = bool(token) and cloud_http.revoke(base, token["token"]).status in (204, 401)
    for path in (cloud_spool.token_file(), cloud_spool.repos_file(), cloud_spool.ended_file()):
        path.unlink(missing_ok=True)
    try:
        listed = (cloud_spool.config_dir() / "repos").read_text(encoding="utf-8").splitlines()
    except OSError:
        listed = []
    for checkout in [Path.cwd(), *(Path(line) for line in listed if line)]:
        try:
            for path in (_common_path(checkout) / "forge").glob("cloud-*"):
                path.unlink(missing_ok=True)
        except Exception:  # a checkout that is gone or is no repository holds nothing to delete
            continue
    if reached:
        print("Disconnected. Nothing more is sent from this machine.")
    else:
        print(f"Disconnected on this machine, but could not reach Symphony Cloud.\nRemove this machine at {base}/account")
    print(f"Rows already in Symphony Cloud are deleted after 30 days, or now from your account page:\n  {base}/account")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    parser = argparse.ArgumentParser(
        prog="forge-cloud", description="Connect this machine to Symphony Cloud, which shows work in progress. "
                                        "Run by a person, never by an agent.")
    commands = parser.add_subparsers(dest="command", required=True, title="commands")
    joining = commands.add_parser("connect", help="Connect this machine after you approve it in the browser")
    joining.add_argument("--url", metavar="BASE", help="Another Symphony Cloud address, for development and tests")
    joining.add_argument("--no-browser", action="store_true", help="Print the page address without opening it")
    commands.add_parser("status", help="Say whether this machine is connected and whether this repository reports")
    showing = commands.add_parser("show", help="Print the exact rows that wait to be sent; sends nothing")
    showing.add_argument("--tail", type=int, default=20, metavar="N", help="How many rows or events (default 20)")
    showing.add_argument("--preview", action="store_true",
                         help="Print what the last N local events would become, connected or not")
    commands.add_parser("disconnect", help="Revoke the connection and delete its files from this machine")
    args = parser.parse_args(argv)
    try:
        return {"connect": connect, "status": status, "show": show, "disconnect": disconnect}[args.command](args)
    except Refused as refusal:
        print(refusal, file=sys.stderr)
        return refusal.code
    except KeyboardInterrupt:  # the person stopped the wait on purpose
        return 130
