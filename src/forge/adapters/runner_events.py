"""Native filesystem, child-exit and held-lock waits for the background runner."""
from __future__ import annotations

import contextlib
import ctypes
import os
import select
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from forge.adapters import runner_events_backend
from forge.adapters.runner_events_backend import (
    _VNODE_FLAGS as _VNODE_FLAGS,
    _WATCHDOG_DISPATCH as _WATCHDOG_DISPATCH,
    _native_observer as _native_observer,
    _path_key as _path_key,
    _resolve as _resolve,
    _stat_sig as _stat_sig,
    _wait_and_release_lock as _wait_and_release_lock,
    _watchdog_dispatch as _watchdog_dispatch,
)

_WATCH_RETRY = 1.0

if os.name == "nt":
    from forge.adapters.runner_events_backend import (
        _ERROR_INVALID_PARAMETER as _ERROR_INVALID_PARAMETER,
        _INFINITE as _INFINITE,
        _LOCKFILE_EXCLUSIVE_LOCK as _LOCKFILE_EXCLUSIVE_LOCK,
        _SYNCHRONIZE as _SYNCHRONIZE,
        _WAIT_OBJECT_0 as _WAIT_OBJECT_0,
        _Overlapped as _Overlapped,
        _kernel32 as _kernel32,
        msvcrt as msvcrt,
        wintypes as wintypes,
    )
else:
    from forge.adapters.runner_events_backend import fcntl as fcntl


@dataclass
class _DirWatch:
    directory: Path
    recursive: bool
    handle: Any = None
    files: dict[str, Any] = field(default_factory=dict)
    file_paths: dict[str, Path] = field(default_factory=dict)
    file_sigs: dict[str, tuple[int, int, int] | None] = field(default_factory=dict)
    predicates: dict[Any, Callable[[Path], bool] | None] = field(default_factory=dict)


@dataclass
class _MissingWatch:
    path: Path
    recursive: bool
    tag: Any
    match: Callable[[Path], bool] | None
    is_dir: bool
    sig: tuple[int, int, int] | None = None


class EventWaiter:
    """Combine native filesystem notifications, blocking child waits and held-lock waits."""

    def __init__(self, *, watch_files: bool = True, prefer_kqueue: bool = False) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._dirty = False
        self._pending: set[Any] = set()
        self._closed = False
        self._watches: dict[tuple[str, bool], _DirWatch] = {}
        self._self_writes: dict[str, tuple[int, int, int] | None] = {}
        self._child_waiters: set[int] = set()
        self._process_waiters: set[tuple[int, str | None]] = set()
        self._process_errors: set[tuple[int, str | None]] = set()
        self._process_threads: list[threading.Thread] = []
        self._stop_pipe: tuple[int, int] | None = None
        self._stop_event: Any = None
        self._lock_waiters: set[str] = set()
        self._subscribed: set[tuple[str, Any]] = set()
        self._repo_stops: dict[Path, Path] = {}
        self._missing: dict[tuple[str, Any], _MissingWatch] = {}
        self._deferred_dirs: dict[tuple[str, Any], _MissingWatch] = {}
        self._missing_paths: dict[str, tuple[str, Any]] = {}
        self._reported_errors: set[tuple[str, str]] = set()
        self._direct_kqueue = (
            watch_files
            and prefer_kqueue
            and sys.platform == "darwin"
            and hasattr(select, "kqueue")
            and hasattr(select, "KQ_FILTER_VNODE")
            and hasattr(os, "O_EVTONLY")
        )
        self._watch_unavailable = False
        self._observer = None
        if watch_files and not self._direct_kqueue:
            try:
                self._observer = _native_observer()
            except ModuleNotFoundError:
                self._watch_unavailable = True
            else:
                self._observer.start()

    def __enter__(self) -> EventWaiter:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _start_kqueue_dir_watch(
        self,
        dir_key: tuple[str, bool],
        directory: Path,
        target: Path | None,
    ) -> int:
        """Watch a single macOS directory (and optional file) with blocking kqueue vnode events."""
        stop_r = self._ensure_stop_signal()
        unwatch_w, thread = runner_events_backend._start_kqueue_dir_watch(
            stop_r, directory, target, lambda: self._handle_dir_modified(dir_key),
        )
        self._process_threads = [t for t in self._process_threads if t.is_alive()]
        self._process_threads.append(thread)
        thread.start()
        return unwatch_w

    def watch_path(
        self,
        path: Path,
        *,
        recursive: bool = False,
        tag: Any = None,
        match: Callable[[Path], bool] | None = None,
        is_dir: bool = False,
    ) -> None:
        """Register a file (via its parent directory for atomic replacement) or a directory."""
        if self._observer is None and not self._direct_kqueue:
            if self._watch_unavailable:
                raise OSError("watchdog is not installed")
            raise RuntimeError("Filesystem watching is disabled on this EventWaiter.")
        resolved = _resolve(path)
        directory = resolved if is_dir else resolved.parent
        dir_key = (_path_key(directory), recursive)
        with self._lock:
            if self._closed:
                return
            entry = self._watches.get(dir_key)
            if entry is None:
                if not directory.is_dir():
                    raise FileNotFoundError(directory)
                entry = _DirWatch(directory=directory, recursive=recursive)
                if self._direct_kqueue:
                    entry.handle = self._start_kqueue_dir_watch(
                        dir_key, directory, None if is_dir else resolved,
                    )
                else:
                    handler_cls, change_events = _watchdog_dispatch()
                    handler = handler_cls(self, dir_key)
                    entry.handle = self._observer.schedule(
                        handler, str(directory), recursive=recursive, event_filter=list(change_events),
                    )
                self._watches[dir_key] = entry
            if is_dir:
                entry.predicates[tag] = match
            else:
                file_key = _path_key(resolved)
                entry.files[file_key] = tag
                entry.file_paths[file_key] = resolved
                entry.file_sigs[file_key] = _stat_sig(resolved)

    def unwatch_path(self, path: Path, *, recursive: bool = False, tag: Any = None, is_dir: bool = False) -> None:
        resolved = _resolve(path)
        directory = resolved if is_dir else resolved.parent
        dir_key = (_path_key(directory), recursive)
        handle = None
        with self._lock:
            entry = self._watches.get(dir_key)
            if entry is None:
                return
            if is_dir:
                entry.predicates.pop(tag, None)
            else:
                file_key = _path_key(resolved)
                entry.files.pop(file_key, None)
                entry.file_paths.pop(file_key, None)
                entry.file_sigs.pop(file_key, None)
            if not entry.files and not entry.predicates:
                self._watches.pop(dir_key, None)
                handle = entry.handle
        if handle is not None:
            if self._direct_kqueue:
                with contextlib.suppress(OSError):
                    os.write(handle, b"\x01")
            elif self._observer is not None:
                with contextlib.suppress(OSError, RuntimeError, KeyError):
                    self._observer.unschedule(handle)

    def note_self_write(self, path: Path) -> None:
        """Record the runner's own write so delayed OS notifications for that stat are ignored."""
        resolved = _resolve(path)
        key = _path_key(resolved)
        sig = _stat_sig(resolved)
        with self._lock:
            self._self_writes[key] = sig
            for entry in self._watches.values():
                if key in entry.file_sigs:
                    entry.file_sigs[key] = sig
            if (miss_key := self._missing_paths.get(key)) is not None:
                if (live := self._missing.get(miss_key)) is not None:
                    live.sig = sig

    def watch_child(self, proc: subprocess.Popen[Any], *, tag: Any = None) -> None:
        """Wait for a child process to exit on a daemon thread and signal immediately."""
        child_id = id(proc)
        with self._lock:
            if self._closed or child_id in self._child_waiters:
                return
            self._child_waiters.add(child_id)

        def _wait() -> None:
            try:
                proc.wait()
            except OSError:
                pass
            finally:
                with self._lock:
                    self._child_waiters.discard(child_id)
                self.signal(tag)

        threading.Thread(target=_wait, name=f"forge-child-{proc.pid}", daemon=True).start()

    def _ensure_stop_signal(self) -> Any:
        """Create the shared wakeup handle/pipe used to unblock process-exit threads on close()."""
        if os.name == "nt":
            if self._stop_event is None:
                event = _kernel32.CreateEventW(None, True, False, None)
                if not event:
                    raise OSError(ctypes.get_last_error(), "CreateEventW failed")
                self._stop_event = event
            return self._stop_event
        if self._stop_pipe is None:
            self._stop_pipe = os.pipe()
        return self._stop_pipe[0]

    def watch_process(
        self,
        pid: int,
        *,
        identity: dict[str, Any] | None = None,
        tag: Any = None,
    ) -> bool:
        """Subscribe to an unrelated process's exit via Linux pidfd, macOS kqueue or Windows handle.

        Returns True when a new OS exit watch was registered (caller should recheck state under
        lock to close any exit/reuse window), or False when already watched, already ended
        (signaled immediately) or unwatchable.
        """
        if pid <= 0 or pid == os.getpid():
            return False
        started = str(identity["started"]) if identity and identity.get("started") else None
        key = (pid, started)
        with self._lock:
            if self._closed or key in self._process_waiters:
                return False
            try:
                stop_handle = self._ensure_stop_signal()
            except OSError:
                self._process_errors.add(key)
                return False
            self._process_waiters.add(key)
            self._process_threads = [t for t in self._process_threads if t.is_alive()]

        wait_fn: Callable[[], bool] | None = None
        close_fn: Callable[[], None] | None = None
        already_gone = False
        try:
            wait_fn, close_fn, already_gone = runner_events_backend._open_process_exit_watch(
                pid, stop_handle,
            )
        except ProcessLookupError:
            already_gone = True
        except OSError:
            with self._lock:
                self._process_waiters.discard(key)
                self._process_errors.add(key)
            return False

        if already_gone or wait_fn is None or close_fn is None:
            with self._lock:
                self._process_waiters.discard(key)
                self._process_errors.discard(key)
            self.signal(tag)
            return False

        def _wait() -> None:
            exited = False
            try:
                exited = wait_fn()
            except OSError:
                exited = True
            finally:
                close_fn()
                with self._lock:
                    self._process_waiters.discard(key)
                if exited:
                    self.signal(tag)

        thread = threading.Thread(target=_wait, name=f"forge-proc-{pid}", daemon=True)
        with self._lock:
            if self._closed:
                self._process_waiters.discard(key)
                close_fn()
                return False
            self._process_errors.discard(key)
            self._process_threads.append(thread)
        thread.start()
        return True

    def watch_lock(self, path: Path, *, tag: Any = None) -> None:
        """Wait off-thread for a held lock file to become free, release immediately and signal."""
        resolved = _resolve(path)
        key = _path_key(resolved)
        with self._lock:
            if self._closed or key in self._lock_waiters:
                return
            self._lock_waiters.add(key)

        def _wait() -> None:
            try:
                _wait_and_release_lock(resolved)
            finally:
                with self._lock:
                    self._lock_waiters.discard(key)
                self.signal(tag)

        threading.Thread(target=_wait, name=f"forge-lock-{resolved.name}", daemon=True).start()

    def watch_worker_lock(self, lock: Path, owner: dict[str, Any], *, tag: Any = None) -> None:
        """Watch a live worker lock via both its owning process and its lock file."""
        if isinstance(pid := owner.get("pid"), int):
            self.watch_process(pid, identity=owner, tag=tag)
        with contextlib.suppress(OSError, RuntimeError):
            self.watch_path(lock, tag=tag)

    def signal(self, tag: Any = None) -> None:
        with self._cond:
            if self._closed:
                return
            self._dirty = True
            if tag is not None:
                self._pending.add(tag)
            self._cond.notify_all()

    def has_pending(self) -> bool:
        with self._lock:
            return self._dirty

    def begin_pass(self) -> set[Any]:
        """Consume retained events before a pass reads state, so changes during the pass are kept."""
        with self._lock:
            events = set(self._pending)
            self._pending.clear()
            self._dirty = False
            return events

    def wait(self, deadline: float | None = None) -> set[Any]:
        """Block until a change is signaled or `deadline` (monotonic) is reached."""
        with self._cond:
            while not self._dirty and not self._closed:
                now = time.monotonic()
                if deadline is not None and deadline <= now:
                    break
                retry_at = (now + _WATCH_RETRY) if self._missing else None
                step_end = (
                    min(deadline, retry_at)
                    if deadline is not None and retry_at is not None
                    else deadline if deadline is not None else retry_at
                )
                if step_end is None:
                    self._cond.wait()
                    continue
                remaining = step_end - now
                if remaining > 0:
                    self._cond.wait(timeout=remaining)
                if self._dirty or self._closed:
                    break
                if retry_at is not None and time.monotonic() >= retry_at:
                    self._cond.release()
                    try:
                        self._retry_missing()
                    finally:
                        self._cond.acquire()
            return set(self._pending)

    def close(self) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._watches.clear()
            stop_pipe = self._stop_pipe
            stop_event = self._stop_event
            threads = list(self._process_threads)
            self._process_threads.clear()
            self._cond.notify_all()
        if os.name == "nt":
            if stop_event is not None:
                _kernel32.SetEvent(stop_event)
        elif stop_pipe is not None:
            with contextlib.suppress(OSError):
                os.write(stop_pipe[1], b"\x01")
        for thread in threads:
            thread.join(timeout=2.0)
        if not any(thread.is_alive() for thread in threads):
            if os.name == "nt":
                if stop_event is not None:
                    _kernel32.CloseHandle(stop_event)
                    self._stop_event = None
            elif stop_pipe is not None:
                for fd in stop_pipe:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                self._stop_pipe = None
        observer = self._observer
        self._observer = None
        if observer is not None:
            def _stop_observer() -> None:
                with contextlib.suppress(OSError, RuntimeError):
                    observer.unschedule_all()
                with contextlib.suppress(OSError, RuntimeError):
                    observer.stop()
                with contextlib.suppress(OSError, RuntimeError):
                    observer.join(timeout=5.0)

            stopper = threading.Thread(target=_stop_observer, name="forge-observer-close", daemon=True)
            stopper.start()
            stopper.join(timeout=5.0)

    def _handle_fs_event(self, dir_key: tuple[str, bool], raw_paths: list[str]) -> None:
        matched_tags: list[Any] = []
        with self._lock:
            if self._closed:
                return
            entry = self._watches.get(dir_key)
            if entry is None:
                return
            files = dict(entry.files)
            predicates = list(entry.predicates.items())
            self_writes = dict(self._self_writes)

        for raw in raw_paths:
            path = _resolve(Path(raw))
            key = _path_key(path)
            if key in files:
                current_sig = _stat_sig(path)
                with self._lock:
                    if (live := self._watches.get(dir_key)) is not None and key in live.file_sigs:
                        live.file_sigs[key] = current_sig
                if key in self_writes:
                    if current_sig == self_writes[key]:
                        continue
                    with self._lock:
                        self._self_writes.pop(key, None)
                matched_tags.append(files[key])
            for tag, pred in predicates:
                if pred is None or pred(path):
                    matched_tags.append(tag)

        for tag in matched_tags:
            self.signal(tag)

    def _handle_dir_modified(self, dir_key: tuple[str, bool]) -> None:
        """On kqueue, atomic os.replace can emit DirModifiedEvent without a file-level event."""
        with self._lock:
            if self._closed:
                return
            entry = self._watches.get(dir_key)
            if entry is None or not entry.files:
                return
            watched = [(key, entry.file_paths[key], entry.file_sigs.get(key), entry.files[key])
                       for key in entry.files]
            self_writes = dict(self._self_writes)
        matched_tags: list[Any] = []
        updated_sigs: dict[str, tuple[int, int, int] | None] = {}
        for key, path, prev_sig, tag in watched:
            current = _stat_sig(path)
            if current == prev_sig:
                continue
            updated_sigs[key] = current
            if key in self_writes:
                if current == self_writes[key]:
                    continue
                with self._lock:
                    self._self_writes.pop(key, None)
            matched_tags.append(tag)
        if updated_sigs:
            with self._lock:
                if (live := self._watches.get(dir_key)) is not None:
                    live.file_sigs.update(updated_sigs)
        for tag in matched_tags:
            self.signal(tag)

    def _handle_events_lost(self, dir_key: tuple[str, bool]) -> None:
        with self._lock:
            if self._closed:
                return
            entry = self._watches.get(dir_key)
            if entry is None:
                return
            tags = [*entry.files.values(), *entry.predicates.keys()]
        for tag in tags:
            self.signal(tag)

    @property
    def degraded(self) -> bool:
        with self._lock:
            return bool(self._missing or self._deferred_dirs or self._process_errors)

    def _report_watch_error(
        self,
        key: str,
        exc: OSError,
        on_error: Callable[[str], None] | None,
    ) -> None:
        marker = (key, str(exc))
        if marker not in self._reported_errors:
            self._reported_errors.add(marker)
            if on_error is not None:
                on_error(f"[runner] Could not watch {key}: {exc}\n")

    def _ensure_watch(
        self,
        miss_key: tuple[str, Any],
        path: Path,
        *,
        recursive: bool = False,
        tag: Any = None,
        match: Callable[[Path], bool] | None = None,
        is_dir: bool = False,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        with self._lock:
            if miss_key in self._subscribed or miss_key in self._missing or miss_key in self._deferred_dirs:
                return
        try:
            self.watch_path(path, recursive=recursive, tag=tag, match=match, is_dir=is_dir)
        except OSError as exc:
            sig = None if is_dir else _stat_sig(path)
            missing = _MissingWatch(path, recursive, tag, match, is_dir, sig)
            with self._lock:
                if is_dir and recursive:
                    self._deferred_dirs[miss_key] = missing
                else:
                    self._missing[miss_key] = missing
                    if not is_dir:
                        self._missing_paths[_path_key(path)] = miss_key
            self._report_watch_error(str(path), exc, on_error)
        else:
            with self._lock:
                self._subscribed.add(miss_key)

    def _retry_deferred_dirs(self) -> None:
        """Retry deferred recursive directory watches once after a genuine recovery signal."""
        with self._lock:
            if self._closed or not self._deferred_dirs:
                return
            pending = list(self._deferred_dirs.items())
        for miss_key, target in pending:
            try:
                self.watch_path(
                    target.path, recursive=target.recursive, tag=target.tag,
                    match=target.match, is_dir=target.is_dir,
                )
            except OSError:
                continue
            with self._lock:
                self._subscribed.add(miss_key)
                recovered = self._deferred_dirs.pop(miss_key, None) is not None
            if recovered:
                self.signal(target.tag)

    def _retry_missing(self) -> None:
        """Retry non-recursive missing file watches off the runner pass without tree walks."""
        with self._lock:
            if self._closed or not self._missing:
                return
            pending = list(self._missing.items())
        recovered_any = False
        for miss_key, target in pending:
            try:
                self.watch_path(
                    target.path, recursive=target.recursive, tag=target.tag,
                    match=target.match, is_dir=target.is_dir,
                )
            except OSError:
                current = _stat_sig(target.path)
                changed = False
                with self._lock:
                    live = self._missing.get(miss_key)
                    if live is not None and current != live.sig:
                        live.sig = current
                        changed = True
                if changed:
                    self.signal(target.tag)
            else:
                recovered_any = True
                changed = False
                current = _stat_sig(target.path)
                with self._lock:
                    self._subscribed.add(miss_key)
                    live = self._missing.pop(miss_key, None)
                    self._missing_paths.pop(_path_key(target.path), None)
                    if live is not None:
                        changed = current != live.sig
                if changed:
                    self.signal(target.tag)
        if recovered_any:
            self._retry_deferred_dirs()

    def note_if_changed(self, path: Path, before: tuple[int, int, int] | None) -> None:
        if _stat_sig(path) != before:
            self.note_self_write(path)

    def arm_runner(
        self,
        wake_path: Path,
        repos_file: Path,
        source_dir: Path,
        *,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        targets: list[tuple[str, Path, bool, Any, Callable[[Path], bool] | None, bool]] = [
            ("wake", wake_path, False, ("wake",), None, False),
            ("repos", repos_file, False, ("repos",), None, False),
            ("lanes", wake_path.parent / "agent-runs.json", False, ("lanes",), None, False),
            ("code", source_dir, True, ("code",), lambda p: p.suffix == ".py" and "__pycache__" not in p.parts, True),
        ]
        for name, path, recursive, tag, match, is_dir in targets:
            self._ensure_watch(
                ("global", name), path, recursive=recursive, tag=tag, match=match,
                is_dir=is_dir, on_error=on_error,
            )

    def sync_repos(
        self,
        seen_repos: set[Path],
        remembered: list[Path],
        remote_checks: dict[Path, float],
        woken: set[Path],
        pass_needed: set[Path],
        stop_path: Callable[[Path], Path],
        *,
        on_error: Callable[[Path, str], None] | None = None,
    ) -> set[Path]:
        remembered_set = set(remembered)
        for stale in list(seen_repos - remembered_set):
            seen_repos.discard(stale)
            remote_checks.pop(stale, None)
            pass_needed.discard(stale)
            stops_file = self._repo_stops.pop(stale, None)
            toml_file = stale / "forge.toml"
            for kind, file_path in (("stops", stops_file), ("toml", toml_file)):
                miss_key = ("repo", (stale, kind))
                with self._lock:
                    self._subscribed.discard(miss_key)
                    self._missing.pop(miss_key, None)
                    if file_path is not None:
                        self._missing_paths.pop(_path_key(file_path), None)
                if file_path is not None:
                    self.unwatch_path(file_path)
        for top in remembered:
            stops_file = self._repo_stops.get(top)
            if stops_file is None:
                stops_file = stop_path(top)
                self._repo_stops[top] = stops_file
            report = (lambda msg, repo_top=top: on_error(repo_top, msg)) if on_error else None
            for kind, file_path in (("stops", stops_file), ("toml", top / "forge.toml")):
                self._ensure_watch(("repo", (top, kind)), file_path, tag=("repo", top), on_error=report)
            if top not in seen_repos:
                seen_repos.add(top)
                woken.add(top)
                pass_needed.add(top)
        if pass_needed and self._deferred_dirs and not self._missing:
            self._retry_deferred_dirs()
        pass_needed.intersection_update(remembered_set)
        return remembered_set


def apply_arrived(
    arrived: set[Any],
    remembered: list[Path],
    remembered_set: set[Path],
    pending_repos: set[Path],
    quiet: set[tuple[Path, str]],
    woken: set[Path],
    pass_needed: set[Path],
    *,
    wake_changed: bool,
) -> bool:
    """Apply arrived events to runner sets and return whether source code changed."""
    if wake_changed or ("wake",) in arrived:
        quiet.clear()
        woken.update(remembered)
        pass_needed.update(remembered)
    if ("repos",) in arrived:
        pass_needed.update(remembered)
    if ("lanes",) in arrived and pending_repos:
        pass_needed.update(pending_repos)
    for tag in arrived:
        if isinstance(tag, tuple) and len(tag) == 2 and tag[0] in ("repo", "lock") and tag[1] in remembered_set:
            pass_needed.add(tag[1])
    return ("code",) in arrived


def next_deadline(
    retries: dict[tuple[Path, str], float],
    repo_retries: dict[Path, float],
    stop_retries: dict[Path, float],
    remote_checks: dict[Path, float],
    polling: dict[tuple[Path, str], dict[str, Any]],
    epoch: float,
) -> float | None:
    deadlines: list[float] = [*retries.values(), *repo_retries.values(), *remote_checks.values()]
    deadlines.extend(due - epoch for due in stop_retries.values())
    for info in polling.values():
        if "next" in info:
            deadlines.append(info["next"])
        if info["deadline"] != float("inf"):
            deadlines.append(info["deadline"])
    return min(deadlines) if deadlines else None


def schedule_remote_check(
    remote_checks: dict[Path, float],
    top: Path,
    now: float,
    interval: float,
    polling: dict[tuple[Path, str], dict[str, Any]],
    *,
    elsewhere: bool,
    remote_claim_wait: bool,
    explicit_interval: bool,
    in_retry: bool = False,
) -> None:
    if in_retry:
        remote_checks.pop(top, None)
        return
    has_non_branch = any(k[0] == top and "branch" not in info for k, info in polling.items())
    has_branch = any(k[0] == top and "branch" in info for k, info in polling.items())
    if has_non_branch or elsewhere or remote_claim_wait or (has_branch and explicit_interval):
        remote_checks[top] = now + interval
    else:
        remote_checks.pop(top, None)


def tidy_finished(
    tidy_fn: Callable[[Path], int],
    top: Path,
    *,
    pending_fn: Callable[[Path], Any] | None = None,
) -> None:
    """Run tidy_finished, briefly retrying on Windows while an exited child's handles settle."""
    tidy_fn(top)
    if os.name != "nt":
        return
    if pending_fn is None:
        raise ValueError("Pass pending_fn on Windows to retry tidy_finished.")
    if not pending_fn(top):
        return
    for delay in (0.1, 0.25, 0.5):
        time.sleep(delay)
        tidy_fn(top)
        if not pending_fn(top):
            break


_RUNNER_EVENTS_BACKEND_SEAMS = frozenset(
    name for name, value in vars(runner_events_backend).items()
    if not name.startswith("__") and name not in {"Any", "Callable", "Path", "annotations"}
    and globals().get(name) is value
)


class _RunnerEventsModule(types.ModuleType):
    def __setattr__(self, name: str, value: Any) -> None:
        if name in _RUNNER_EVENTS_BACKEND_SEAMS:
            setattr(runner_events_backend, name, value)
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        if name in _RUNNER_EVENTS_BACKEND_SEAMS:
            delattr(runner_events_backend, name)
        super().__delattr__(name)


sys.modules[__name__].__class__ = _RunnerEventsModule
