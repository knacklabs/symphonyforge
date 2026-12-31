"""Tie a checkout to its Symphony Cloud repository and send its waiting rows, away from any run.

A run only appends to a local file (state/cloud_spool.py). This module starts the detached sender,
which is the one place that talks to Cloud after sign-in. Nothing here may fail or slow a command.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from forge import __version__
from forge.adapters import cloud_http
from forge.git.origin import _normalize_origin
from forge.git.settings import _pin
from forge.git.transport import forge_dir, run
from forge.state import cloud_spool, slack_platform
from forge.state.item_records import now
from forge.state.locks import _try_lock, _unlock

COMMANDS = [
    {"words": "hook cloud-flush", "run": "flush", "changes_state": False,
     "help": "Send rows that wait for Symphony Cloud", "position": 300,
     "args": [(("--stay",), {"action": "store_true"})],
     "listing": "| `forge hook cloud-flush` | Sends rows that wait for Symphony Cloud, after a person ran `forge-cloud connect` |\n"
                "| `forge-cloud connect` | Person only: connects this machine to Symphony Cloud after you approve it in the browser (`--no-browser` only prints the page address) |\n"
                "| `forge-cloud status` | Says whether this machine is connected, whether this repository reports, and how many rows wait |\n"
                "| `forge-cloud show` | Prints the exact rows that wait to be sent; `--preview` prints what recent local events would become, connected or not (`--tail <n>`) |\n"
                "| `forge-cloud enable` | Person only: commits `plans/cloud.json` on this fix or story branch, which tells this repository's developers they can connect |\n"
                "| `forge-cloud disconnect` | Person only: revokes the connection and deletes its files from this machine |"},
]

BATCH_ROWS, BATCH_BYTES = 200, 256 * 1024
SENDER_LIFE = 120.0
IDLE_WAIT, IDLE_LOOKS = 3.0, 5
SPAWN_GAP = 5.0
RUNNER_GAP = 15.0
LIST_KEPT = timedelta(hours=24)
LIST_LIMIT = 5000
_HOSTED = re.compile(r"hosted:github\.com/([^/]+)/([^/]+)")
_HASH = re.compile(r"[0-9a-f]{64}")
_RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
REASONS = {
    "not_held": "This repository does not report: Symphony Cloud does not hold it.",
    "not_github": "This repository does not report: its origin remote is not on github.com.",
    "no_remote": "This repository does not report: it has no origin remote.",
    "pinned_older": f"This repository does not report: forge.toml pins a Forge release older than {cloud_spool.CLOUD_SINCE}.",
}
ENDED = "The Symphony Cloud connection has ended. Next: forge-cloud connect"

_log = logging.getLogger("forge.cloud")
_last_runner_kick = 0.0


def _time(text: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def _write_json(path: Path, data: dict[str, Any]) -> None:
    temp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        temp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temp, path)
    except OSError:  # a full disk must not leave one stray file behind per process
        temp.unlink(missing_ok=True)
        raise


def _private(path: Path, text: str) -> None:
    slack_platform.ensure_private_dir(path.parent, allow_existing_posix=True)
    slack_platform.write_private_text(path, "cloud", text)


def _set_flush(folder: Path, **changes: Any) -> dict[str, Any]:
    state = {**cloud_spool.read_json(cloud_spool.flush_file(folder)), **changes}
    _write_json(cloud_spool.flush_file(folder), state)
    return state


def _mark_ended(token: dict[str, Any]) -> None:
    """Cloud refused this token. A token the person has since replaced or removed marks nothing."""
    if cloud_spool.read_token().get("token_id") == token["token_id"]:
        _private(cloud_spool.ended_file(), "")


def ended() -> bool:
    """Cloud refused the token. Forge says so only in forge-cloud status and forge doctor."""
    try:
        return cloud_spool.token_file().exists() and cloud_spool.ended_file().exists()
    except Exception:
        return False


# --- which repositories this sign-in reports for -------------------------------------------------

def saved_list(token: dict[str, Any]) -> dict[str, Any]:
    """The saved repository list for this sign-in; empty once it is a day old or belongs to another."""
    saved = cloud_spool.read_json(cloud_spool.repos_file())
    fetched = _time(saved.get("fetched_at"))
    if saved.get("token_id") != token["token_id"] or fetched is None or not isinstance(saved.get("repos"), list):
        return {}
    if _time(now()) - fetched > LIST_KEPT:  # type: ignore[operator]
        saved = {**saved, "repos": []}
    return saved


def _list_due(saved: dict[str, Any]) -> bool:
    fetched = _time(saved.get("fetched_at"))
    after = saved.get("refresh_after")
    seconds = after if isinstance(after, (int, float)) and not isinstance(after, bool) and after > 0 else 3600
    return fetched is None or _time(now()) - fetched >= timedelta(seconds=seconds)  # type: ignore[operator]


def fetch_list(token: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Ask Cloud for the list. Returns the list to use and "", "ended", "sign_in_required" or "unavailable"."""
    answer = cloud_http.repos(token["base_url"], token["token"])
    entries = answer.data.get("repos")
    if answer.status == 200 and isinstance(entries, list) and len(entries) <= LIST_LIMIT:
        repos = [{"id": entry["id"], "name_hash": entry["name_hash"]} for entry in entries
                 if isinstance(entry, dict) and isinstance(entry.get("id"), int)
                 and not isinstance(entry.get("id"), bool)
                 and isinstance(entry.get("name_hash"), str) and _HASH.fullmatch(entry["name_hash"])]
        after = answer.data.get("refresh_after")
        saved = {"fetched_at": now(), "token_id": token["token_id"], "repos": repos,
                 "refresh_after": after if isinstance(after, (int, float)) and not isinstance(after, bool) else 3600}
        _private(cloud_spool.repos_file(), json.dumps(saved))
        return saved, ""
    if answer.status == 401:
        _mark_ended(token)
        return {}, "ended"
    problem = "sign_in_required" if answer.status == 503 and answer.error == "sign_in_required" else "unavailable"
    return saved_list(token), problem


# --- which repository this checkout is ---------------------------------------------------------

def name_hash(token_id: str, owner: str, name: str) -> str:
    return hashlib.sha256(f"{token_id}:{owner}/{name}".lower().encode("utf-8")).hexdigest()


def _pinned_older(top: Path, first: str = cloud_spool.CLOUD_SINCE) -> bool:
    """A pin below the first release with a feature runs state-changing commands without that feature."""
    try:
        pin = _pin((top / "forge.toml").read_text(encoding="utf-8"))
    except OSError:
        return False
    release, since = _RELEASE.match(pin), _RELEASE.match(first)
    return bool(release and since and pin != __version__
                and tuple(map(int, release.groups())) < tuple(map(int, since.groups())))


def bind(top: Path, folder: Path, token: dict[str, Any], listing: dict[str, Any], *,
         announced: bool | None = None) -> dict[str, Any]:
    """Match this checkout's origin against the list, save the result and return it."""
    old = cloud_spool.binding(folder, token["token_id"]) or {}
    found = run("git", "config", "--get", "remote.origin.url", cwd=top)
    url = found.stdout.strip() if found.returncode == 0 else ""
    hosted = _HOSTED.fullmatch(_normalize_origin(url, base=top)) if url else None
    owner, name = hosted.groups() if hosted else ("", "")
    repo_id = None
    if not url:
        reason = "no_remote"
    elif not hosted:
        reason = "not_github"
    elif _pinned_older(top):
        reason = "pinned_older"
    else:
        wanted = name_hash(token["token_id"], owner, name)
        repo_id = next((entry["id"] for entry in listing.get("repos") or () if entry["name_hash"] == wanted), None)
        reason = None if repo_id is not None else "not_held"
    origin = hashlib.sha256(url.encode("utf-8")).hexdigest()
    same = old.get("origin") == origin and old.get("repo_id") == repo_id and old.get("reason") == reason
    checked = now()
    recheck = ((_time(checked) + timedelta(hours=1)).isoformat()  # type: ignore[operator]
               if reason in ("not_held", "pinned_older") else None)
    bound = {"state": "tracked" if reason is None else "untracked", "repo_id": repo_id, "owner": owner or None,
             "name": name or None, "reason": reason, "origin": origin, "token_id": token["token_id"],
             "checked_at": checked, "recheck_at": recheck,
             "announced": bool(old.get("announced")) and same if announced is None else announced}
    _write_json(cloud_spool.binding_file(folder), bound)
    return bound


def _recheck_due(bound: dict[str, Any] | None) -> bool:
    if bound is None:
        return True
    at = _time(bound.get("recheck_at"))
    return at is not None and _time(now()) >= at  # type: ignore[operator]


def forget(folder: Path, *, keep: str = "") -> None:
    """Delete spooled rows. With keep, only those written under another sign-in."""
    for path in [*folder.glob("cloud-spool-*.jsonl"), *folder.glob("cloud-sending-*.jsonl")]:
        if not keep or not path.name.endswith(f"-{keep[:8]}.jsonl"):
            path.unlink(missing_ok=True)


# --- starting the sender -----------------------------------------------------------------------

def _sender_command() -> list[str]:
    # The same shape as runner_env._child_cmd, which this module cannot import without a cycle.
    source = str(Path(__file__).resolve().parents[2])
    code = f"import sys; sys.path.insert(0, {source!r}); from forge.cli import main; raise SystemExit(main())"
    return [sys.executable, "-c", code, "hook", "cloud-flush", "--stay"]


def kick(top: Path, folder: Path | None = None) -> None:
    """Start the detached sender when rows wait or the checkout needs matching. Never raises."""
    try:
        if os.environ.get("FORGE_WORKER"):
            return  # a sandboxed worker may have no network; its rows leave with the next sender
        token_id = cloud_spool.connected()
        if token_id is None:
            return
        folder = forge_dir(top) if folder is None else folder
        state = cloud_spool.read_json(cloud_spool.flush_file(folder))
        current = _time(now())
        retry, spawned = _time(state.get("next_try_at")), _time(state.get("last_spawn_at"))
        # No wait is longer than an hour, so a time further off came from a clock that has since moved.
        if (retry and timedelta(0) < retry - current <= timedelta(hours=1)) or (  # type: ignore[operator]
                spawned and 0 <= (current - spawned).total_seconds() < SPAWN_GAP):  # type: ignore[operator]
            return
        waiting = (cloud_spool.spool_file(folder, token_id).exists()
                   or cloud_spool.sending_file(folder, token_id).exists())
        if not waiting and not _recheck_due(cloud_spool.binding(folder, token_id)):
            return
        with (folder / "cloud-flush.lock").open("ab") as lock:
            if not _try_lock(lock):
                return  # a sender is alive and takes these rows; steady work starts no second process
            _unlock(lock)
        _set_flush(folder, last_spawn_at=now())
        if os.environ.get("FORGE_NO_RUNNER"):
            return  # this shell asked for no background process; the rows wait for the next sender
        detached: dict[str, Any] = (
            {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}  # type: ignore[attr-defined]
            if os.name == "nt" else {"start_new_session": True})
        # The main checkout outlives an item's worktree, which a merge removes.
        home = folder.parent.parent if folder.parent.name == ".git" else top
        subprocess.Popen(_sender_command(), cwd=home, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detached)
    except Exception:
        _log.debug("Symphony Cloud sender not started", exc_info=True)


def kick_all(checkouts: list[Path]) -> None:
    """The runner's pass: every remembered checkout, at most once per RUNNER_GAP seconds."""
    global _last_runner_kick
    try:
        if cloud_spool.connected() is None or time.monotonic() - _last_runner_kick < RUNNER_GAP:
            return
        _last_runner_kick = time.monotonic()
        for top in checkouts:
            kick(top)
    except Exception:
        _log.debug("Symphony Cloud sender not started", exc_info=True)


def after_command(top: Path) -> None:
    """A person's command ended: start the sender, and say once that this checkout now reports."""
    try:
        token_id = cloud_spool.connected()
        if token_id is None:
            return
        folder = forge_dir(top)
        kick(top, folder)
        bound = cloud_spool.binding(folder, token_id)
        if (bound and bound["state"] == "tracked" and not bound.get("announced")
                and sys.stderr.isatty() and not os.environ.get("FORGE_WORKER")):
            print(f"Now reporting {bound['owner']}/{bound['name']} to Symphony Cloud. "
                  "To stop: forge-cloud disconnect", file=sys.stderr)
            _write_json(cloud_spool.binding_file(folder), {**bound, "announced": True})
    except Exception:
        _log.debug("Symphony Cloud first-report line skipped", exc_info=True)


# --- the sender --------------------------------------------------------------------------------

def _head(sending: Path) -> tuple[list[dict[str, Any]], int]:
    """The first batch of the file being sent, and how many of its lines that batch covers."""
    try:
        lines = sending.read_bytes().splitlines(keepends=True)
    except OSError:
        return [], 0
    rows, taken, size = [], 0, 0
    for line in lines:
        if rows and (len(rows) >= BATCH_ROWS or size + len(line) > BATCH_BYTES):
            break
        taken, size = taken + 1, size + len(line)
        try:
            row = json.loads(line)
        except ValueError:
            continue  # a torn line can never be sent, so it leaves with this batch
        # Checked again on the way out: a file edited on disk still cannot add a key or a free text.
        if (row := cloud_spool.checked(row) if isinstance(row, dict) else None) is not None:
            rows.append(row)
    return rows, taken


def _drop(sending: Path, count: int) -> None:
    rest = sending.read_bytes().splitlines(keepends=True)[count:]
    if not rest:
        sending.unlink(missing_ok=True)
        return
    temp = sending.with_suffix(".tmp")
    temp.write_bytes(b"".join(rest))
    os.replace(temp, sending)


def _failed(folder: Path, retry_after: float | None = None, **changes: Any) -> None:
    count = int(cloud_spool.read_json(cloud_spool.flush_file(folder)).get("fail_count") or 0) + 1
    wait = min(30 * 2 ** (count - 1), 15 * 60)
    if retry_after is not None:
        wait = max(wait, min(retry_after, 3600))
    _set_flush(folder, fail_count=count,
               next_try_at=(_time(now()) + timedelta(seconds=wait)).isoformat(), **changes)  # type: ignore[operator]


def _drain(top: Path, folder: Path, token: dict[str, Any], stay: bool) -> None:
    began = time.monotonic()
    token_id = token["token_id"]
    forget(folder, keep=token_id)
    spool, sending = cloud_spool.spool_file(folder, token_id), cloud_spool.sending_file(folder, token_id)
    listing = saved_list(token)
    old = cloud_spool.binding(folder, token_id)
    fetched, matched = _time(listing.get("fetched_at")), _time((old or {}).get("checked_at"))
    # The list is one per machine: a copy fetched since this checkout was last matched is new enough,
    # so many checkouts that Cloud does not hold ask once an hour between them, not once each.
    newer = bool(fetched and matched and fetched > matched)
    if (_recheck_due(old) and not newer) or (_list_due(listing) and (spool.exists() or sending.exists())):
        listing, problem = fetch_list(token)
        if problem == "ended":
            return
        if problem and "repos" not in listing:
            _failed(folder)  # Cloud has never answered for this sign-in: the rows wait, unmatched
            return
    bound = bind(top, folder, token, listing)
    refused = False
    empty_looks = 0
    while bound["state"] == "tracked" and time.monotonic() - began < SENDER_LIFE:
        if cloud_spool.read_token().get("token_id") != token_id:
            return  # the person disconnected or connected again while this sender was alive
        if not sending.exists():
            with cloud_spool.spool_lock(folder, wait=2.0) as taken:  # held for the rename only
                if taken and spool.exists():
                    os.replace(spool, sending)
        rows, taken_lines = _head(sending)
        if not taken_lines:
            sending.unlink(missing_ok=True)
            empty_looks += 1
            if not stay or empty_looks >= IDLE_LOOKS:
                return
            time.sleep(IDLE_WAIT)
            continue
        empty_looks = 0
        if not rows:
            _drop(sending, taken_lines)
            continue
        answer = cloud_http.send_events(token["base_url"], token["token"], {
            "v": 1, "repo_id": bound["repo_id"], "forge_version": __version__, "sent_at": now(), "events": rows})
        if answer.status == 200:
            _drop(sending, taken_lines)
            _set_flush(folder, fail_count=0, head_fails=0, last_sent_at=now())
            refused = False
        elif answer.status in (400, 413):
            _drop(sending, taken_lines)  # a batch Cloud cannot accept is never retried
        elif answer.status == 401:
            _mark_ended(token)
            return
        elif answer.status == 403 and not refused:
            refused = True  # the grant may only be stale: refresh it once, then try this batch again
            listing, problem = fetch_list(token)
            if problem == "ended":
                return
            bound = bind(top, folder, token, listing)
        elif answer.status >= 500:
            state = cloud_spool.read_json(cloud_spool.flush_file(folder))
            head = rows[0].get("id")
            fails = int(state.get("head_fails") or 0) + 1 if state.get("head_id") == head else 1
            if fails >= 5:  # Cloud cannot store this batch; it must not block the rows behind it
                _drop(sending, taken_lines)
                _set_flush(folder, head_id=None, head_fails=0)
                continue
            _failed(folder, head_id=head, head_fails=fails)
            return
        else:  # no answer, a redirect, a rate limit, or a second refusal in a row
            _failed(folder, answer.retry_after if answer.status == 429 else None)
            return
    if bound["state"] != "tracked":
        forget(folder)


def flush(args: Any) -> int:
    """forge hook cloud-flush: send what waits for this checkout. Always exits 0 and prints nothing."""
    try:
        token = cloud_spool.read_token()
        if os.environ.get("FORGE_WORKER") or not token or cloud_spool.ended_file().exists():
            return 0
        top = Path.cwd()
        folder = forge_dir(top)
        with (folder / "cloud-flush.lock").open("ab") as lock:
            if not _try_lock(lock):
                return 0  # one sender per checkout
            try:
                _drain(top, folder, token, bool(getattr(args, "stay", False)))
            finally:
                _unlock(lock)
    except Exception:
        _log.debug("Symphony Cloud sender stopped", exc_info=True)
    return 0
