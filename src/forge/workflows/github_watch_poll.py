"""GitHub watch payload polling, normalization, open-PR sync, and shared watch cache readers."""
from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from forge.git import github
from forge.state import locks, run_files

_FIELDS = "mergeable,headRefOid,number,headRefName"
_OPEN_PULLS_ARGS = ("repos/{owner}/{repo}/pulls", "--method", "GET",
                    "--raw-field", "state=open", "--raw-field", "per_page=100")
_OPEN_PULLS_KEY = json.dumps(["open-pulls"])
_OPEN_PULLS_NAME = json.dumps([".", _OPEN_PULLS_ARGS[0], list(_OPEN_PULLS_ARGS[1:]), True])


class ReadError(Exception):
    def __init__(self, message: str, *, connection: bool = False, retry_at: float = 0):
        super().__init__(message)
        self.connection = connection
        self.retry_at = retry_at


def _limit_due(limit, now):
    # The wall deadline survives a reboot. Within one clock epoch, either clock
    # can expire the delay, including after a suspend or a wall-clock adjustment.
    until = limit.get("until")
    if until is None:
        return 0
    due = now + (until - time.time())
    if limit.get("at", float("inf")) <= now:
        due = min(due, limit["due"])
    return due


def _problem(done):
    said = (done.stderr.strip() or done.stdout.strip() or "no readable answer").splitlines()[-1]
    return said if said.startswith("GitHub did not answer.") else f"GitHub did not answer: {said.rstrip('.')}"


def _normalize_rest_pr(pr: dict) -> dict:
    if "headRefName" in pr:
        return pr
    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    user = pr.get("user") if isinstance(pr.get("user"), dict) else {}
    head_repo = (head.get("repo") or {}).get("full_name") if isinstance(head.get("repo"), dict) else None
    base_repo = (base.get("repo") or {}).get("full_name") if isinstance(base.get("repo"), dict) else None
    normalized = {
        "number": pr.get("number"),
        "headRefName": head.get("ref", ""),
        "headRefOid": head.get("sha", ""),
        "baseRefName": base.get("ref", ""),
        "state": (pr.get("state") or "open").upper(),
        "isCrossRepository": bool(head_repo and base_repo and head_repo != base_repo),
        "body": pr.get("body") or "",
        "url": pr.get("html_url") or pr.get("url") or "",
        "isDraft": bool(pr.get("draft", False)),
        "createdAt": pr.get("created_at", ""),
        "updatedAt": pr.get("updated_at", ""),
    }
    if isinstance(user.get("login"), str) and user["login"].strip():
        normalized["author"] = {"login": user["login"].strip()}
    return normalized


def rest_fetch(sub: Any, field, endpoint, *options, paginate: bool = True):
    """Return all pages of one list, using a validator only for single-page answers."""
    name = json.dumps([field, endpoint, options, paginate])
    lock_name = "rest-" + hashlib.sha256(f"{sub.commit_key}:{name}".encode()).hexdigest()[:16]

    def request(*headers, pages):
        return github.watched_request(
            sub.top, "api", *(["--paginate"] if pages else []),
            "--jq", f"{field}[]", *options, "--include", *headers, endpoint)

    def fetch(state, old):
        headers = ["-H", "If-None-Match: " + old["etag"]] if old.get("etag") else []

        def run_remote():
            done, status, text, etag, retry, more = request(*headers, pages=paginate and not headers)
            if retry is None and headers and paginate and more and status == 200:
                # A formerly single-page result grew. Fetch the whole list without the old tag.
                done, status, text, etag, retry, _ = request(pages=True)

            def apply_result(latest_state):
                sub._limit(latest_state, retry)
                entries = latest_state["targets"].setdefault(sub.commit_key, {})
                current_old = entries.get(name, old)
                body = None
                final_etag = etag
                if status == 304 and headers:
                    body, final_etag = current_old["body"], current_old["etag"]
                elif done.returncode == 0 and status in (None, 200):
                    try:
                        # gh emits a JSON object per line, including across page boundaries.
                        stripped = text.strip()
                        body = json.loads(stripped) if stripped.startswith("[") else [
                            json.loads(line) for line in stripped.splitlines() if line.strip()]
                    except ValueError:
                        pass
                good = isinstance(body, list) and all(isinstance(value, dict) for value in body)
                sub._record(entries, name, current_old, body if good else current_old.get("body"),
                            final_etag if good else current_old.get("etag"),
                            "" if good else _problem(done),
                            connection=done.returncode == github.CONNECTION_FAILED)

            return apply_result

        return run_remote

    return sub._read(sub.commit_key, name, fetch, lock_name)


def pull_fetch(sub: Any):
    """Read PR state for this target. Group due numbered PRs in the same query."""
    name = sub.pull_name

    def fetch(state, old):
        targets = state["targets"]
        # Close deadlines often differ by a fraction of the interval.
        soon = time.monotonic() + min(2, sub.poll / 4)
        due = {(key, field): (branch, number, row)
               for key, field, branch, number, row in sub._active_pulls(targets)
               if (key, field) == (sub.key, name) or not sub._current(row, soon)}
        # Always include the requesting target in its batch, even with many active PRs.
        batch = sorted(due, key=lambda target: target != (sub.key, name))[:20]
        numbers = sorted({due[target][1] for target in batch})
        if len(numbers) > 1 and (sub.key, name) in due:
            def run_batch():
                done, _, text, _, retry, _ = github.pull_batch(sub.top, numbers)

                def apply_batch(latest_state):
                    sub._limit(latest_state, retry)
                    latest_targets = latest_state["targets"]
                    try:
                        pulls = json.loads(text)["data"]["repository"]
                    except (ValueError, KeyError, TypeError):
                        pulls = None
                    by_number = {}
                    if isinstance(pulls, dict):
                        nodes = (pulls.get("pullRequests") or {}).get("nodes")
                        if isinstance(nodes, list):
                            by_number = {node["number"]: node for node in nodes
                                         if isinstance(node, dict) and isinstance(node.get("number"), int)}
                    for key, field in batch:
                        branch, number, previous = due[key, field]
                        previous = latest_targets.get(key, {}).get(field, previous)
                        body = pulls.get(f"p{number}") if isinstance(pulls, dict) else None
                        if body is None:
                            body = by_number.get(number)
                        good = (isinstance(body, dict) and body.get("number") == number
                                and body.get("headRefName") == branch and bool(body.get("headRefOid")))
                        if good and field == "pull":
                            body = {field_name: body[field_name] for field_name in _FIELDS.split(",")
                                    if field_name in body}
                        sub._record(latest_targets.setdefault(key, {}), field, previous,
                                    body if good else previous.get("body"), None,
                                    "" if good else _problem(done),
                                    connection=done.returncode == github.CONNECTION_FAILED)

                return apply_batch

            return run_batch

        if not sub.number and sub.include_state:
            from forge.workflows import release

            production = release.setting(sub.top)
            fields = _FIELDS + ",state,mergeCommit,baseRefName"

            def run_branch_list():
                done, _, text, _, retry, _ = github.watched_request(
                    sub.top, "pr", "list", "--head", sub.branch, "--state", "all", "--json", fields)

                def apply_branch_list(latest_state):
                    sub._limit(latest_state, retry)
                    entries = latest_state["targets"].setdefault(sub.key, {})
                    current_old = entries.get(name, old)
                    try:
                        raw = json.loads(text) if done.returncode == 0 else None
                    except ValueError:
                        raw = None
                    good = isinstance(raw, list)
                    chosen = None
                    if good:
                        eligible = [
                            pr for pr in raw if isinstance(pr, dict)
                            and pr.get("headRefName", sub.branch) == sub.branch
                            and (production is None or pr.get("baseRefName") != production)
                        ]
                        rank = {"OPEN": 0, "MERGED": 1, "CLOSED": 2}
                        if eligible:
                            chosen = min(
                                eligible,
                                key=lambda pr: (rank.get(pr.get("state"), 3), -(pr.get("number") or 0)),
                            )
                        else:
                            chosen = {"headRefName": sub.branch, "state": ""}
                    sub._record(entries, name, current_old,
                                chosen if good else current_old.get("body"), None,
                                "" if good else _problem(done),
                                connection=done.returncode == github.CONNECTION_FAILED)

                return apply_branch_list

            return run_branch_list

        selector = str(sub.number) if sub.number else sub.branch
        fields = _FIELDS + ",state,mergeCommit,baseRefName" if (sub.number or sub.include_state) else _FIELDS

        def run_single():
            done, _, text, _, retry, _ = github.watched_request(
                sub.top, "pr", "view", selector, "--json", fields)

            def apply_single(latest_state):
                sub._limit(latest_state, retry)
                latest_targets = latest_state["targets"]
                entries = latest_targets.setdefault(sub.key, {})
                current_old = entries.get(name, old)
                try:
                    body = json.loads(text) if done.returncode == 0 else None
                except ValueError:
                    body = None
                good = (isinstance(body, dict)
                        and body.get("headRefName", sub.branch) == sub.branch
                        and (not sub.number or body.get("number") == sub.number))
                sub._record(entries, name, current_old,
                            body if good else current_old.get("body"), None,
                            "" if good else _problem(done),
                            connection=done.returncode == github.CONNECTION_FAILED)
                if good:
                    for other_key, other_field in batch:
                        if (other_key, other_field) == (sub.key, name):
                            continue
                        other_branch, other_number, other_prev = due[other_key, other_field]
                        if (other_branch != body.get("headRefName")
                                or other_number != body.get("number")
                                or (other_field != "pull" and "state" not in body)):
                            continue
                        other_body = ({field_name: body[field_name] for field_name in _FIELDS.split(",")
                                       if field_name in body} if other_field == "pull" else body)
                        other_entries = latest_targets.setdefault(other_key, {})
                        sub._record(other_entries, other_field,
                                    other_entries.get(other_field, other_prev), other_body, None, "")

            return apply_single

        return run_single

    return sub._read(sub.key, name, fetch, "pull")


def open_pulls_sync(sub: Any, subscribe_fn: Callable[..., Any], *,
                    remote_branches: tuple[str, ...] = ()) -> list[dict]:
    """Read open pull requests with ETag support, track remote PR identities, and confirm merges."""
    from forge.workflows import board_facts, release, repo_runtime as repo, work_queue

    production = release.setting(sub.top)
    cached_before = board_facts.cached_open_prs(sub.top)
    raw = sub.rest(".", *_OPEN_PULLS_ARGS)
    normalized = [_normalize_rest_pr(pr) for pr in raw if isinstance(pr, dict)]
    list_changed = sub.changed

    current_open: dict[str, dict] = {}
    for pr in normalized:
        branch = pr.get("headRefName", "")
        if (isinstance(branch, str) and branch.startswith(work_queue._PREFIXES)
                and type(pr.get("number")) is int and pr["number"] > 0
                and pr.get("isCrossRepository") is not True
                and (production is None or pr.get("baseRefName") != production)):
            current_open[branch] = pr

    newly_pending: set[str] = set()
    pending: list[tuple[str, int]] = []
    with sub._reader() as state:
        remote_prs = state.setdefault("remote_prs", {})
        state_dirty = False
        for pr in cached_before:
            if not isinstance(pr, dict):
                continue
            branch = pr.get("headRefName", "")
            if (isinstance(branch, str) and branch not in remote_prs
                    and branch.startswith(work_queue._PREFIXES)
                    and type(pr.get("number")) is int and pr["number"] > 0
                    and pr.get("isCrossRepository") is not True
                    and (production is None or pr.get("baseRefName") != production)):
                remote_prs[branch] = {
                    "number": pr["number"], "head": pr.get("headRefOid", ""),
                    "state": "OPEN", "pending_confirm": False,
                }
                state_dirty = True
        for branch, pr in current_open.items():
            updated = {
                "number": pr["number"], "head": pr.get("headRefOid", ""),
                "state": "OPEN", "pending_confirm": False,
            }
            if remote_prs.get(branch) != updated:
                remote_prs[branch] = updated
                state_dirty = True
        for branch, info in list(remote_prs.items()):
            if not isinstance(info, dict) or branch in current_open:
                continue
            if info.get("state") == "OPEN" and not info.get("pending_confirm"):
                info["pending_confirm"] = True
                newly_pending.add(branch)
                state_dirty = True
            if info.get("pending_confirm") and type(info.get("number")) is int and info["number"] > 0:
                pending.append((branch, info["number"]))
        if state_dirty:
            sub._save(state)

    confirmed_any = False
    pending_branches = {branch for branch, _ in pending}
    for branch, number in pending:
        with subscribe_fn(sub.top, branch, "", sub.poll, number=number,
                          max_poll=sub.max_poll, include_state=True) as pr_watch:
            now = time.monotonic()
            if branch not in newly_pending and now < pr_watch.next_due():
                continue
            pr_watch.begin_pass(fresh_since=now if branch in newly_pending else None)
            try:
                body = pr_watch.pull()
            except ReadError:
                continue
        if not isinstance(body, dict) or body.get("headRefName") != branch or body.get("number") != number:
            continue
        pr_state = body.get("state", "")
        base = body.get("baseRefName", "")
        head = body.get("headRefOid", "")
        tip = repo.run("git", "rev-parse", "--verify", f"origin/{branch}", cwd=sub.top)
        local_tip = tip.stdout.strip() if tip.returncode == 0 else ""
        with sub._reader() as state:
            remote_prs = state.setdefault("remote_prs", {})
            current = remote_prs.get(branch)
            if not isinstance(current, dict) or current.get("number") != number or not current.get("pending_confirm"):
                continue
            if pr_state == "MERGED" and (production is None or (base and base != production)):
                remote_prs[branch] = {
                    "number": number, "head": head, "state": "MERGED",
                    "pending_confirm": False, "local_tip": local_tip,
                }
                confirmed_any = True
            elif pr_state == "OPEN":
                remote_prs[branch] = {
                    "number": number, "head": head, "state": "OPEN", "pending_confirm": False,
                }
            else:
                remote_prs[branch] = {
                    "number": number, "head": head, "state": pr_state or "CLOSED",
                    "pending_confirm": False,
                }
            sub._save(state)

    # Resolve outstanding remote-tracking branches that have no open snapshot or known PR identity.
    for branch in remote_branches:
        if branch in current_open or branch in pending_branches:
            continue
        with subscribe_fn(sub.top, branch, "", sub.poll, number=None,
                          max_poll=sub.max_poll, include_state=True) as pr_watch:
            if time.monotonic() < pr_watch.next_due():
                continue
            pr_watch.begin_pass()
            try:
                body = pr_watch.pull()
            except ReadError:
                continue
        if not isinstance(body, dict) or body.get("headRefName") != branch:
            continue
        pr_state = body.get("state", "")
        base = body.get("baseRefName", "")
        head = body.get("headRefOid", "")
        number = body.get("number")
        if pr_state == "MERGED" and (production is None or (base and base != production)):
            tip = repo.run("git", "rev-parse", "--verify", f"origin/{branch}", cwd=sub.top)
            local_tip = tip.stdout.strip() if tip.returncode == 0 else ""
            with sub._reader() as state:
                remote_prs = state.setdefault("remote_prs", {})
                remote_prs[branch] = {
                    "number": number, "head": head, "state": "MERGED",
                    "pending_confirm": False, "local_tip": local_tip,
                }
                sub._save(state)
            confirmed_any = True
        elif pr_state == "OPEN" and type(number) is int and number > 0 and (production is None or base != production):
            with sub._reader() as state:
                remote_prs = state.setdefault("remote_prs", {})
                remote_prs[branch] = {
                    "number": number, "head": head, "state": "OPEN", "pending_confirm": False,
                }
                sub._save(state)

    sub.changed = list_changed or confirmed_any
    if sub.changed:
        board_facts.save_open_snapshot(sub.top, normalized)
    return normalized


def open_pulls_due(path: Path, remote_branches: tuple[str, ...] = ()) -> float:
    now = time.monotonic()
    state = run_files.read_record(path)
    limited = _limit_due(state.get("limit", {}), now)
    targets = state.get("targets", {})
    row = targets.get(_OPEN_PULLS_KEY, {}).get(_OPEN_PULLS_NAME, {})
    due = row.get("due", 0.0) if isinstance(row, dict) else 0.0
    dues = [max(limited, due)]
    remote_prs = state.get("remote_prs", {})
    for branch, info in remote_prs.items():
        if isinstance(info, dict) and info.get("pending_confirm") and type(info.get("number")) is int:
            p_row = targets.get(json.dumps([branch, ""]), {}).get(f"pull:{info['number']}", {})
            p_due = p_row.get("due", 0.0) if isinstance(p_row, dict) else 0.0
            dues.append(max(limited, p_due))
    for branch in remote_branches:
        info = remote_prs.get(branch)
        if isinstance(info, dict) and (info.get("state") == "OPEN" or info.get("pending_confirm")):
            continue
        b_row = targets.get(json.dumps([branch, ""]), {}).get("pull:state", {})
        b_due = b_row.get("due", 0.0) if isinstance(b_row, dict) else 0.0
        dues.append(max(limited, b_due))
    return min(dues)


def _watch_file(top: Path) -> Path:
    from forge.workflows import repo_runtime as repo

    return repo._common_path(top) / "forge" / "github-watch.json"


def waiters_marker(top: Path) -> Path:
    return _watch_file(top).with_name("github-watch-waiters")


@contextmanager
def watch_waiter(top: Path):
    """Register an active offline wait listener so a running watcher refreshes open PRs."""
    folder = _watch_file(top).parent
    if not folder.is_dir():
        yield
        return
    ticket = folder / f"github-waiter-{uuid4().hex}.sub"
    marker = waiters_marker(top)
    handle = None
    try:
        with locks._one_at_a_time(folder / "github-watch-subscribers"):
            handle = ticket.open("w+b")
            if not locks._try_lock(handle):
                handle.close()
                handle = None
                ticket.unlink(missing_ok=True)
            else:
                handle.write(b" 1")
                handle.flush()
                marker.touch()
    except OSError:
        if handle is not None:
            handle.close()
            handle = None
        ticket.unlink(missing_ok=True)
    try:
        yield
    finally:
        if handle is not None:
            try:
                with locks._one_at_a_time(folder / "github-watch-subscribers"):
                    locks._unlock(handle)
                    handle.close()
                    ticket.unlink(missing_ok=True)
                    marker.touch()
            except OSError:
                pass


def has_wait_listener(top: Path) -> bool:
    """Whether any live `forge next --wait` process is waiting on this repo."""
    folder = _watch_file(top).parent
    if not folder.is_dir():
        return False
    alive = False
    try:
        with locks._one_at_a_time(folder / "github-watch-subscribers"):
            for ticket in folder.glob("github-waiter-*.sub"):
                try:
                    with ticket.open("r+b") as handle:
                        dead = locks._try_lock(handle)
                        if dead:
                            locks._unlock(handle)
                except OSError:
                    continue
                if dead:
                    ticket.unlink(missing_ok=True)
                else:
                    alive = True
    except OSError:
        return False
    return alive


def is_merged_tip(top: Path, branch: str, head: str) -> bool:
    """Whether the shared watch cache has an authoritative MERGED record for `branch`."""
    if not head:
        return False
    from forge.workflows import release

    production = release.setting(top)
    state = run_files.read_record(_watch_file(top))
    remote = state.get("remote_prs", {}).get(branch)
    if (isinstance(remote, dict) and remote.get("state") == "MERGED"
            and not remote.get("pending_confirm")
            and (remote.get("head") == head or remote.get("local_tip") == head)):
        return True
    for entries in state.get("targets", {}).values():
        if not isinstance(entries, dict):
            continue
        for row in entries.values():
            if not isinstance(row, dict) or row.get("error"):
                continue
            body = row.get("body")
            if (isinstance(body, dict) and body.get("headRefName") == branch
                    and body.get("state") == "MERGED"
                    and body.get("headRefOid") == head
                    and (production is None or (body.get("baseRefName") and body.get("baseRefName") != production))):
                return True
    return False


def cached_open_pulls(top: Path) -> list[dict]:
    """Read open pull requests from the shared watch cache without calling GitHub."""
    state = run_files.read_record(_watch_file(top))
    by_branch: dict[str, dict] = {}
    for entries in state.get("targets", {}).values():
        if not isinstance(entries, dict):
            continue
        for name, row in entries.items():
            if not isinstance(row, dict) or row.get("error"):
                continue
            body = row.get("body")
            if isinstance(body, list) and "repos/{owner}/{repo}/pulls" in name:
                for pr in body:
                    if isinstance(pr, dict):
                        normalized = _normalize_rest_pr(pr)
                        if normalized.get("headRefName") and normalized.get("state", "OPEN") == "OPEN":
                            by_branch[normalized["headRefName"]] = normalized
            elif (isinstance(body, dict) and body.get("headRefName")
                  and body.get("state", "OPEN") == "OPEN" and "body" in body):
                by_branch[body["headRefName"]] = body
    return list(by_branch.values())


def pr_number(detail: str) -> int | None:
    parts = detail.rstrip("/").rsplit("/pull/", 1)
    return int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else None


def item_branch(item: str) -> str:
    return f"task/{item.replace('/', '-')}" if "/" in item else f"fix/{item}"
