"""Low-level OS filesystem, lock, and process-exit watch backends for runner events."""
from __future__ import annotations

import contextlib
import ctypes
import os
import select
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

_WATCHDOG_DISPATCH: tuple[type[Any], tuple[type[Any], ...]] | None = None

if os.name == "nt":
    import msvcrt
    from ctypes import wintypes

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
    _SYNCHRONIZE = 0x00100000
    _INFINITE = 0xFFFFFFFF
    _WAIT_OBJECT_0 = 0x00000000
    _ERROR_INVALID_PARAMETER = 87
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped),
    ]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped),
    ]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD,
    ]
    _kernel32.WaitForMultipleObjects.restype = wintypes.DWORD
    _kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateEventW.restype = wintypes.HANDLE
    _kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    _kernel32.SetEvent.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
else:
    import fcntl


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def _path_key(path: Path) -> str:
    return os.path.normcase(str(_resolve(path)))


def _stat_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _wait_and_release_lock(path: Path) -> None:
    """Block until an exclusive lock on `path` is free, then release it immediately."""
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab") as handle:
            if os.name == "nt":
                os_handle = msvcrt.get_osfhandle(handle.fileno())
                overlapped = _Overlapped()
                if _kernel32.LockFileEx(
                    os_handle, _LOCKFILE_EXCLUSIVE_LOCK, 0, 1, 0, ctypes.byref(overlapped)
                ):
                    _kernel32.UnlockFileEx(os_handle, 0, 1, 0, ctypes.byref(overlapped))
            else:
                fcntl.flock(handle, fcntl.LOCK_EX)
                fcntl.flock(handle, fcntl.LOCK_UN)


def _watchdog_dispatch() -> tuple[type[Any], tuple[type[Any], ...]]:
    global _WATCHDOG_DISPATCH
    if _WATCHDOG_DISPATCH is not None:
        return _WATCHDOG_DISPATCH
    from watchdog.events import (
        EventsLostEvent,
        FileAttribEvent,
        FileClosedEvent,
        FileCreatedEvent,
        FileDeletedEvent,
        FileModifiedEvent,
        FileMovedEvent,
        FileSystemEvent,
        FileSystemEventHandler,
    )

    change_events: tuple[type[FileSystemEvent], ...] = (
        FileCreatedEvent,
        FileModifiedEvent,
        FileDeletedEvent,
        FileMovedEvent,
        FileAttribEvent,
        FileClosedEvent,
        EventsLostEvent,
    )

    class _DispatchHandler(FileSystemEventHandler):
        def __init__(self, waiter: Any, dir_key: tuple[str, bool]) -> None:
            super().__init__()
            self._waiter = waiter
            self._dir_key = dir_key

        def on_any_event(self, event: FileSystemEvent) -> None:
            if isinstance(event, EventsLostEvent):
                self._waiter._handle_events_lost(self._dir_key)
                return
            if event.is_directory or not isinstance(event, change_events):
                return
            candidates = [event.src_path]
            dest = getattr(event, "dest_path", "")
            if dest:
                candidates.append(dest)
            self._waiter._handle_fs_event(self._dir_key, candidates)

    _WATCHDOG_DISPATCH = (_DispatchHandler, change_events)
    return _WATCHDOG_DISPATCH


def _native_observer() -> Any:
    from watchdog.observers import Observer
    from watchdog.observers.polling import PollingObserver

    if issubclass(Observer, PollingObserver):
        raise RuntimeError("Native filesystem notifications are unavailable on this platform.")
    return Observer()


_VNODE_FLAGS = (
    getattr(select, "KQ_NOTE_WRITE", 0)
    | getattr(select, "KQ_NOTE_EXTEND", 0)
    | getattr(select, "KQ_NOTE_ATTRIB", 0)
    | getattr(select, "KQ_NOTE_DELETE", 0)
    | getattr(select, "KQ_NOTE_RENAME", 0)
)


def _start_kqueue_dir_watch(
    stop_r: int,
    directory: Path,
    target: Path | None,
    on_modified: Callable[[], None],
) -> tuple[int, threading.Thread]:
    """Create a macOS kqueue vnode watch thread (unstarted) and return (unwatch_w, thread)."""
    unwatch_r, unwatch_w = os.pipe()
    dir_fd = -1
    file_fd: int | None = None
    kq: Any = None
    try:
        dir_fd = os.open(directory, os.O_EVTONLY)
        if target is not None:
            with contextlib.suppress(OSError):
                file_fd = os.open(target, os.O_EVTONLY)
        kq = select.kqueue()
        events = [
            select.kevent(
                dir_fd,
                filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                fflags=_VNODE_FLAGS,
            ),
            select.kevent(stop_r, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD),
            select.kevent(unwatch_r, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD),
        ]
        if file_fd is not None:
            events.append(select.kevent(
                file_fd,
                filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                fflags=_VNODE_FLAGS,
            ))
        kq.control(events, 0)
    except BaseException:
        if file_fd is not None:
            with contextlib.suppress(OSError):
                os.close(file_fd)
        if dir_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(dir_fd)
        if kq is not None:
            with contextlib.suppress(OSError):
                kq.close()
        for fd in (unwatch_r, unwatch_w):
            with contextlib.suppress(OSError):
                os.close(fd)
        raise

    def _watch() -> None:
        nonlocal file_fd
        try:
            while True:
                ready = kq.control(None, 4)
                if any(ev.filter == select.KQ_FILTER_READ for ev in ready):
                    return
                if file_fd is not None and any(
                    ev.ident == file_fd and (ev.fflags & (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME))
                    for ev in ready
                ):
                    with contextlib.suppress(OSError):
                        os.close(file_fd)
                    file_fd = None
                if file_fd is None and target is not None:
                    with contextlib.suppress(OSError):
                        file_fd = os.open(target, os.O_EVTONLY)
                        kq.control([select.kevent(
                            file_fd,
                            filter=select.KQ_FILTER_VNODE,
                            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                            fflags=_VNODE_FLAGS,
                        )], 0)
                on_modified()
        except OSError:
            pass
        finally:
            if file_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(file_fd)
            with contextlib.suppress(OSError):
                os.close(dir_fd)
            with contextlib.suppress(OSError):
                kq.close()
            for fd in (unwatch_r, unwatch_w):
                with contextlib.suppress(OSError):
                    os.close(fd)

    thread = threading.Thread(target=_watch, name=f"forge-vnode-{directory.name}", daemon=True)
    return unwatch_w, thread


def _open_process_exit_watch(
    pid: int,
    stop_handle: Any,
) -> tuple[Callable[[], bool] | None, Callable[[], None] | None, bool]:
    """Open an OS-native process-exit handle; returns (wait_fn, close_fn, already_gone)."""
    if os.name == "nt":
        handle = _kernel32.OpenProcess(_SYNCHRONIZE, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            if err == _ERROR_INVALID_PARAMETER:
                return None, None, True
            raise OSError(err, "OpenProcess failed")

        def _win_wait(h: Any = handle, ev: Any = stop_handle) -> bool:
            handles = (wintypes.HANDLE * 2)(h, ev)
            return _kernel32.WaitForMultipleObjects(2, handles, False, _INFINITE) == _WAIT_OBJECT_0

        def _win_close(h: Any = handle) -> None:
            _kernel32.CloseHandle(h)

        return _win_wait, _win_close, False
    if sys.platform == "linux" and hasattr(os, "pidfd_open"):
        pidfd = os.pidfd_open(pid, 0)

        def _linux_wait(fd: int = pidfd, stop_r: int = stop_handle) -> bool:
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            poller.register(stop_r, select.POLLIN)
            events = poller.poll()
            return any(ready_fd == fd for ready_fd, _ in events)

        def _linux_close(fd: int = pidfd) -> None:
            with contextlib.suppress(OSError):
                os.close(fd)

        return _linux_wait, _linux_close, False
    if hasattr(select, "kqueue") and hasattr(select, "KQ_FILTER_PROC"):
        kq = select.kqueue()
        try:
            kq.control([
                select.kevent(
                    pid,
                    filter=select.KQ_FILTER_PROC,
                    flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                    fflags=select.KQ_NOTE_EXIT,
                ),
                select.kevent(
                    stop_handle,
                    filter=select.KQ_FILTER_READ,
                    flags=select.KQ_EV_ADD,
                ),
            ], 0)
        except BaseException:
            with contextlib.suppress(OSError):
                kq.close()
            raise

        def _bsd_wait(queue: Any = kq) -> bool:
            events = queue.control(None, 2)
            return any(ev.filter == select.KQ_FILTER_PROC for ev in events)

        def _bsd_close(queue: Any = kq) -> None:
            with contextlib.suppress(OSError):
                queue.close()

        return _bsd_wait, _bsd_close, False
    raise OSError("Native process exit watch is unavailable on this platform.")
