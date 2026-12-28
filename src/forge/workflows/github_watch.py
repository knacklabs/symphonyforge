"""Active GitHub waits share one reader in the repository's common Git directory."""
from __future__ import annotations

import hashlib as hashlib
import json
import sys
import time
import types
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from forge.adapters.runner_events import EventWaiter, _stat_sig
from forge.git import github as github, transport
from forge.state import locks, run_files
from forge.workflows import github_watch_poll
from forge.workflows.github_watch_poll import (
    ReadError as ReadError,
    _FIELDS as _FIELDS,
    _OPEN_PULLS_ARGS as _OPEN_PULLS_ARGS,
    _OPEN_PULLS_KEY as _OPEN_PULLS_KEY,
    _OPEN_PULLS_NAME as _OPEN_PULLS_NAME,
    _limit_due as _limit_due,
    _normalize_rest_pr as _normalize_rest_pr,
    _problem as _problem,
    _watch_file as _watch_file,
    cached_open_pulls as cached_open_pulls,
    has_wait_listener as has_wait_listener,
    is_merged_tip as is_merged_tip,
    item_branch as item_branch,
    pr_number as pr_number,
    waiters_marker as waiters_marker,
    watch_waiter as watch_waiter,
)

_KEEP = 1800


@contextmanager
def subscribe(top: Path, branch: str, head: str, poll: float, *, number: int | None = None,
              pull: bool = True, max_poll: float | None = None, include_state: bool = False):
    """Register until the caller leaves its wait, including on refusal or Ctrl-C."""
    watch = Subscription(top, branch, head, poll, number, max_poll=max_poll, include_state=include_state)
    if not pull:
        yield watch
        return
    folder = watch.path.parent
    ticket = folder / f"github-watch-{uuid4().hex}.sub"
    with locks._one_at_a_time(folder / "github-watch-subscribers"):
        handle = ticket.open("w+b")
        try:
            if not locks._try_lock(handle):
                raise ReadError("Could not register for shared GitHub status")
            handle.write(b" " + json.dumps([watch.key, branch, number, watch.pull_name]).encode())
            handle.flush()
        except BaseException:
            handle.close()
            ticket.unlink(missing_ok=True)
            raise
    try:
        yield watch
    finally:
        with locks._one_at_a_time(folder / "github-watch-subscribers"):
            locks._unlock(handle)
            handle.close()
            ticket.unlink(missing_ok=True)


class Subscription:
    def __init__(self, top, branch, head, poll, number, *, max_poll: float | None = None,
                 include_state: bool = False):
        self.top, self.branch, self.number = top, branch, number
        self.path = transport.forge_dir(top) / "github-watch.json"
        self.key = json.dumps([branch, head])
        self.commit_key = json.dumps([head])
        self.poll = max(0.01, poll)
        self.max_poll = max(self.poll, max_poll if max_poll is not None else self.poll * 4)
        self.include_state = include_state
        self.pull_name = f"pull:{number}" if number else ("pull:state" if include_state else "pull")
        self.started = time.monotonic()
        self.fresh_since = None
        self.keep_errors = False
        self.readings = {}
        self.fetched_keys = set()
        self.fetched = False
        self.changed = False

    def begin_pass(self, *, fresh_since=None, keep_errors=False):
        """Use only the answers read in this pass to schedule the next wake."""
        self.fresh_since = fresh_since
        self.keep_errors = keep_errors
        self.readings.clear()
        self.fetched_keys.clear()

    def used_answers_before(self, since):
        return any(row["at"] < since for row in self.readings.values())

    @contextmanager
    def _reader(self):
        guard_path = self.path.with_suffix(".guard")
        with guard_path.open("a+b") as guard:
            if not locks._try_lock(guard):
                with EventWaiter(watch_files=False) as events:
                    deadline = time.monotonic() + 10
                    while not locks._try_lock(guard):
                        if time.monotonic() >= deadline:
                            raise ReadError("Could not get access to the shared check status within 10 seconds")
                        events.begin_pass()
                        events.watch_lock(guard_path)
                        events.wait(min(deadline, time.monotonic() + 0.5))
            try:
                yield run_files.read_record(self.path)
            finally:
                locks._unlock(guard)

    @contextmanager
    def _fetch_lock(self, lock_name):
        with locks._one_at_a_time(self.path.with_name(f"github-watch-{lock_name}.lock")):
            yield

    def _save(self, state):
        now = time.monotonic()
        state["targets"] = {key: entries for key, entries in state["targets"].items()
                            if any(0 <= now - row["at"] < _KEEP or row["due"] > now
                                   for row in entries.values())}
        run_files.write_record(self.path, **state)

    def _current(self, row, now):
        return (row and row["at"] <= now < row["due"]
                and row.get("revalidate", float("inf")) > self.started)

    def _limit(self, state, retry):
        now = time.monotonic()
        old = state.get("limit", {})
        if retry is not None:
            delay = min(300, max(60, old.get("delay", 30) * 2))
            duration = retry if retry > 0 else delay
            due = now + duration
            state["limit"] = {"at": now, "due": due, "until": time.time() + duration, "delay": delay}
            self._save(state)
        else:
            due = _limit_due(old, now)
        if due > now:
            raise ReadError("GitHub has limited requests. Forge will try again.", retry_at=due)

    def _record(self, entries, name, previous, body, etag, error="", *, connection=False):
        steady = not error and not previous.get("error") and body == previous.get("body")
        delay = min(self.max_poll, previous.get("delay", self.poll) * 2) if steady else 1 if connection else self.poll
        now = time.monotonic()
        row = entries[name] = {"at": now, "due": now + delay, "delay": delay,
                               "body": body, "etag": etag, "error": error, "connection": connection}
        return row

    def _is_fresh(self, row):
        if not self._current(row, time.monotonic()):
            return False
        if self.fresh_since is not None and row["at"] < self.fresh_since:
            return bool(self.keep_errors and row.get("error"))
        return True

    def _read(self, key, name, fetch, lock_name):
        with self._reader() as state:
            row = state.get("targets", {}).get(key, {}).get(name, {})
            if self._is_fresh(row):
                self.fetched = False
                self.changed = False
                self.readings[key, name] = row
                if row["error"]:
                    raise ReadError(row["error"], connection=row["connection"])
                return row["body"]
        with self._fetch_lock(lock_name):
            with self._reader() as state:
                targets = state.setdefault("targets", {})
                entries = targets.setdefault(key, {})
                row = entries.get(name, {})
                if self._is_fresh(row):
                    self.fetched = False
                    self.changed = False
                    self.readings[key, name] = row
                    if row["error"]:
                        raise ReadError(row["error"], connection=row["connection"])
                    return row["body"]
                self._limit(state, None)
                run_remote = fetch(state, row)
            apply_result = run_remote()
            with self._reader() as state:
                targets = state.setdefault("targets", {})
                entries = targets.setdefault(key, {})
                previous = entries.get(name, {})
                apply_result(state)
                row = entries[name]
                changed = row["body"] != previous.get("body") and not row["error"]
                if changed:
                    state["limit"] = {}
                self._save(state)
            self.fetched = True
            self.changed = changed
            self.fetched_keys.add((key, name))
            self.readings[key, name] = row
        if row["error"]:
            raise ReadError(row["error"], connection=row["connection"])
        return row["body"]

    def rest(self, field, endpoint, *options, paginate=True):
        """Return all pages of one list, using a validator only for single-page answers."""
        return github_watch_poll.rest_fetch(self, field, endpoint, *options, paginate=paginate)

    def _active_pulls(self, targets):
        folder = self.path.parent
        with locks._one_at_a_time(folder / "github-watch-subscribers"):
            for ticket in folder.glob("github-watch-*.sub"):
                with ticket.open("r+b") as handle:
                    dead = locks._try_lock(handle)
                    if dead:
                        locks._unlock(handle)
                    else:
                        handle.seek(1)  # Windows locks the first byte only.
                        payload = json.load(handle)
                        key, branch, number = payload[:3]
                        name = payload[3] if len(payload) > 3 else (f"pull:{number}" if number else "pull")
                if dead:
                    ticket.unlink(missing_ok=True)
                    continue
                previous = targets.get(key, {}).get(name, {})
                value = previous.get("body") or {}
                if not number and name == "pull":
                    number = value.get("number")
                if type(number) is int and number > 0:
                    yield key, name, branch, number, previous

    def pull(self):
        """Read PR state for this target. Group due numbered PRs in the same query."""
        return github_watch_poll.pull_fetch(self)

    def open_pulls(self, *, remote_branches: tuple[str, ...] = ()) -> list[dict]:
        """Read open pull requests with ETag support, track remote PR identities, and confirm merges."""
        return github_watch_poll.open_pulls_sync(self, subscribe, remote_branches=remote_branches)

    def open_pulls_due(self, remote_branches: tuple[str, ...] = ()) -> float:
        return github_watch_poll.open_pulls_due(self.path, remote_branches=remote_branches)

    def next_due(self, name: str | None = None, *, key: str | None = None) -> float:
        now = time.monotonic()
        state = run_files.read_record(self.path)
        limited = _limit_due(state.get("limit", {}), now)
        row = state.get("targets", {}).get(key or self.key, {}).get(name or self.pull_name, {})
        due = row.get("due", 0.0) if isinstance(row, dict) else 0.0
        return max(limited, due)

    def cached_pull(self) -> tuple[dict | None, float, str]:
        now = time.monotonic()
        state = run_files.read_record(self.path)
        limited = _limit_due(state.get("limit", {}), now)
        row = state.get("targets", {}).get(self.key, {}).get(self.pull_name, {})
        if not isinstance(row, dict) or not row:
            return None, limited, ""
        return row.get("body"), max(limited, row.get("due", 0.0)), row.get("error", "")

    def revalidate(self, *, active=False):
        """A new gate needs fresh evidence. A requested rerun expires current answers too."""
        with self._reader() as state:
            targets = state.get("targets", {})
            for key, name in self.readings:
                row = targets.get(key, {}).get(name)
                if row is None:
                    continue
                if active:
                    row["due"] = 0
                    row["delay"] = self.poll / 2
                else:
                    row["revalidate"] = time.monotonic()
            if self.readings:
                self._save(state)

    def pause(self, deadline, *, retry_at=0):
        """Wait for the relevant saved answer to change or its next remote read to be due."""
        with EventWaiter(prefer_kqueue=True) as events:
            try:
                events.watch_path(self.path)
            except OSError:
                pass
            entered = time.monotonic()
            fallback = entered + self.poll
            while True:
                events.begin_pass()
                state = run_files.read_record(self.path)
                targets = state.get("targets", {})
                entries = {(key, name): targets.get(key, {}).get(name) for key, name in self.readings}
                now = time.monotonic()
                limited = _limit_due(state.get("limit", {}), now)
                if limited > now:
                    due = limited
                elif retry_at:
                    return
                else:
                    if any(entries.get(name) and (
                            entries[name]["body"], entries[name]["error"]) != (row["body"], row["error"])
                           for name, row in self.readings.items()):
                        return
                    last_fetched = max(
                        (entries[target]["at"] for target in self.fetched_keys if entries.get(target)),
                        default=entered,
                    )
                    due = min((
                        entered + row["delay"]
                        if target in self.fetched_keys and entered - last_fetched < max(row["delay"], 1.0)
                        else row["due"]
                        for target, row in entries.items() if row and row["due"] > 0
                    ), default=fallback)
                until = min(deadline, due)
                if now >= until:
                    return
                events.wait(until)


class WaitWatcher:
    """Passive shared-watcher open-PR reader for `forge next --wait` when the local runner is idle."""

    def __init__(self, top: Path, events, prs_cache: Path, *, poll: float, max_poll: float):
        self._top = top
        self._events = events
        self._prs_cache = prs_cache
        self._poll = max(0.01, poll)
        self._max_poll = max(self._poll, max_poll)
        self._cm: Any = None
        self._watch: Subscription | None = None
        self._due: float | None = None

    def _ensure(self, now: float, remote_branches: tuple[str, ...] = ()) -> Subscription:
        if self._watch is None:
            self._cm = subscribe(self._top, "", "open-pulls", self._poll, pull=False, max_poll=self._max_poll)
            self._watch = self._cm.__enter__()
            cached_due = self._watch.open_pulls_due(remote_branches)
            self._due = max(cached_due, now + self._poll)
        return self._watch

    def next_due(self, now: float, remote_branches: tuple[str, ...] = ()) -> float:
        self._ensure(now, remote_branches)
        assert self._due is not None
        return self._due

    def poll_if_due(self, now: float, remote_branches: tuple[str, ...] = ()) -> tuple[bool, float]:
        watch = self._ensure(now, remote_branches)
        assert self._due is not None
        if now < self._due:
            return False, self._due
        watch.begin_pass()
        before_cache = _stat_sig(self._prs_cache)
        try:
            watch.open_pulls(remote_branches=remote_branches)
        except ReadError as exc:
            next_at = exc.retry_at or watch.open_pulls_due(remote_branches) or (now + self._poll)
            self._due = max(next_at, now + 0.01)
            return False, self._due
        if self._events is not None:
            self._events.note_if_changed(self._prs_cache, before_cache)
        next_at = watch.open_pulls_due(remote_branches) or (now + self._poll)
        self._due = max(next_at, now + 0.01)
        return watch.changed, self._due

    def close(self) -> None:
        if self._cm is not None:
            self._cm.__exit__(None, None, None)
            self._cm = None
            self._watch = None
            self._due = None


class RunnerWatch:
    """Manage active GitHub watch subscriptions for the background runner."""

    def __init__(self, events, *, poll: float, max_poll: float, on_error=None):
        self._events = events
        self._poll = poll
        self._max_poll = max_poll
        self._on_error = on_error
        self._subs: dict[tuple[Path, str], tuple[str, Any, Subscription]] = {}
        self._open_subs: dict[Path, tuple[Any, Subscription]] = {}
        self._open_due: dict[Path, float] = {}
        self._watched_repos: set[Path] = set()
        self._watched_waiters: set[Path] = set()

    def _log(self, top: Path, branch: str, err: str) -> None:
        if err and self._on_error is not None:
            self._on_error(top, f"[runner] GitHub read failed for {branch}: {err}\n")

    def _watch_file_for(self, top: Path, path: Path, kind: str) -> None:
        if self._events is None:
            return
        report = (lambda msg, repo_top=top: self._on_error(repo_top, msg)) if self._on_error else None
        self._events._ensure_watch(("repo", (top, kind)), path, tag=("repo", top), on_error=report)

    def watch_waiters(self, top: Path) -> None:
        if top not in self._watched_waiters:
            self._watch_file_for(top, waiters_marker(top), "gh-waiters")
            self._watched_waiters.add(top)

    def sync(self, top: Path, item: str, branch: str, *, number: int | None = None) -> Subscription:
        key = (top, item)
        existing = self._subs.get(key)
        if existing is not None and existing[0] == branch and (number is None or existing[2].number == number):
            return existing[2]
        if existing is not None:
            self.unwatch(top, item)
        cm = subscribe(top, branch, "", self._poll, number=number,
                       max_poll=self._max_poll, include_state=True)
        watch = cm.__enter__()
        self._subs[key] = (branch, cm, watch)
        if top not in self._watched_repos:
            self._watch_file_for(top, watch.path, "gh-watch")
            self._watched_repos.add(top)
        return watch

    def unwatch(self, top: Path, item: str) -> None:
        entry = self._subs.pop((top, item), None)
        if entry is not None:
            entry[1].__exit__(None, None, None)

    def unwatch_open_pulls(self, top: Path) -> None:
        self._open_due.pop(top, None)
        entry = self._open_subs.pop(top, None)
        if entry is not None:
            entry[0].__exit__(None, None, None)

    def sync_open_pulls(self, remembered: list[Path], remembered_set: set[Path], now: float) -> bool:
        for stale in list(self._open_subs.keys() - remembered_set):
            self.unwatch_open_pulls(stale)
        for top in remembered:
            self.watch_waiters(top)
            if has_wait_listener(top):
                self._open_due[top] = self.poll_open_pulls(top, now)
            else:
                self.unwatch_open_pulls(top)
        return bool(self._open_due)

    def merge_deadline(self, deadline: float | None) -> float | None:
        if not self._open_due:
            return deadline
        open_due = min(self._open_due.values())
        return open_due if deadline is None else min(deadline, open_due)

    def poll_open_pulls(self, top: Path, now: float) -> float:
        entry = self._open_subs.get(top)
        if entry is None:
            cm = subscribe(top, "", "open-pulls", self._poll, pull=False, max_poll=self._max_poll)
            watch = cm.__enter__()
            self._open_subs[top] = (cm, watch)
        else:
            watch = entry[1]
        due = watch.open_pulls_due()
        if now < due:
            return due
        watch.begin_pass()
        before = _stat_sig(watch.path) if self._events is not None else None
        try:
            watch.open_pulls()
        except ReadError as exc:
            if self._events is not None:
                self._events.note_if_changed(watch.path, before)
            self._log(top, "open pull requests", str(exc))
            next_at = exc.retry_at or watch.open_pulls_due() or (now + watch.poll)
            return max(next_at, now + 0.01)
        if self._events is not None:
            self._events.note_if_changed(watch.path, before)
        next_at = watch.open_pulls_due() or (now + watch.poll)
        return max(next_at, now + 0.01)

    def close(self) -> None:
        for key in list(self._subs):
            self.unwatch(*key)
        for top in list(self._open_subs):
            self.unwatch_open_pulls(top)

    def poll(self, top: Path, item: str, now: float, *, due_at: float = 0.0,
             stop_on_closed: bool = True) -> tuple[str | None, float]:
        from forge.workflows import release

        entry = self._subs.get((top, item))
        if entry is None:
            return None, now
        branch, _, watch = entry
        production = release.setting(top)
        body, cached_due, _ = watch.cached_pull()
        if (watch.number is not None and isinstance(body, dict) and body.get("headRefName") == branch
                and body.get("number") == watch.number
                and (production is None or (body.get("baseRefName") and body.get("baseRefName") != production))):
            cached_state = body.get("state")
            if cached_state == "MERGED" or (stop_on_closed and cached_state == "CLOSED"):
                return cached_state, cached_due
        stale_terminal = (watch.number is None and isinstance(body, dict)
                          and body.get("state") in ("MERGED", "CLOSED"))
        target_due = due_at if stale_terminal else max(due_at, cached_due)
        if now < target_due:
            return "OPEN", target_due
        watch.begin_pass(fresh_since=now if stale_terminal else None)
        before = _stat_sig(watch.path) if self._events is not None else None
        try:
            fresh = watch.pull()
        except ReadError as exc:
            if self._events is not None:
                self._events.note_if_changed(watch.path, before)
            self._log(top, branch, str(exc))
            next_at = exc.retry_at or watch.next_due() or (now + watch.poll)
            return None, max(next_at, now + 0.01)
        if self._events is not None:
            self._events.note_if_changed(watch.path, before)
        state = fresh.get("state", "") if isinstance(fresh, dict) else ""
        if (production is not None and isinstance(fresh, dict)
                and fresh.get("baseRefName") == production):
            # A numbered PR targeting the production branch cannot settle work on the default branch.
            if watch.number is not None:
                self.unwatch(top, item)
                cm = subscribe(top, branch, "", self._poll, number=None,
                               max_poll=self._max_poll, include_state=True)
                self._subs[(top, item)] = (branch, cm, cm.__enter__())
            return "OPEN", now + self._poll
        if not stop_on_closed and state == "CLOSED" and watch.number is not None:
            # Retire a closed dependency PR pin so later polls can see a reopened or replacement PR.
            self.unwatch(top, item)
            cm = subscribe(top, branch, "", self._poll, number=None,
                           max_poll=self._max_poll, include_state=True)
            self._subs[(top, item)] = (branch, cm, cm.__enter__())
            return state, now + self._poll
        next_at = watch.next_due() or (now + watch.poll)
        return state, max(next_at, now + 0.01)

    def check_once(self, top: Path, branch: str, *, number: int | None = None) -> str | None:
        from forge.workflows import release

        production = release.setting(top)
        with subscribe(top, branch, "", self._poll, number=number,
                       max_poll=self._max_poll, include_state=True) as watch:
            watch.begin_pass(fresh_since=time.monotonic() if number is None else None)
            try:
                body = watch.pull()
            except ReadError as exc:
                self._log(top, branch, str(exc))
                return None
            if not isinstance(body, dict):
                return ""
            if production is not None and body.get("baseRefName") == production:
                return ""
            return body.get("state", "")


_GITHUB_WATCH_POLL_SEAMS = frozenset(
    name for name, value in vars(github_watch_poll).items()
    if not name.startswith("__") and name != "Any"
    and globals().get(name) is value
)


class _GithubWatchModule(types.ModuleType):
    def __setattr__(self, name: str, value: Any) -> None:
        if name in _GITHUB_WATCH_POLL_SEAMS:
            setattr(github_watch_poll, name, value)
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        if name in _GITHUB_WATCH_POLL_SEAMS:
            delattr(github_watch_poll, name)
        super().__delattr__(name)


sys.modules[__name__].__class__ = _GithubWatchModule
