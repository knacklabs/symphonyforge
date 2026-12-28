"""Cross-platform private storage, file locking, and checkout identity for forge-slack."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
import errno
import hmac
import json
import ntpath
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
from threading import Lock
import time
from typing import Any
from collections.abc import Iterator
import uuid

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from forge.state.slack_windows_acl import (
    _CACHED_WINDOWS_ICACLS,
    _CACHED_WINDOWS_IS_ADMIN,
    _CACHED_WINDOWS_USER_SID,
    _DACL_SECURITY_INFORMATION,
    _OWNER_SECURITY_INFORMATION,
    _SDDL_REVISION_1,
    _SDDL_WELL_KNOWN_SIDS,
    _SE_FILE_OBJECT,
    _TOKEN_QUERY,
    _TOKEN_USER,
    _extract_aces,
    _inspect_windows_sddl,
    _parse_sddl_sections,
    _windows_current_user_sid,
    _windows_icacls_exe,
    _windows_is_admin,
    _windows_path_sddl,
    _windows_process_user_sid,
    check_windows_sddl,
    windows_acl_remediation,
)

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_REPLACE_RETRIES = 10
_REPLACE_BASE_DELAY = 0.01
_TOKEN_ENV_VARS = frozenset({"FORGE_SLACK_APP_TOKEN", "FORGE_SLACK_BOT_TOKEN"})
INBOX_MAX_AUTH_LINE = 64 * 1024
INBOX_PREAUTH_LIMIT = 16
_INBOX_TOKENS: dict[int, str] = {}
_INBOX_TOKENS_LOCK = Lock()
_TRANSIENT_ACCEPT_ERRNOS = frozenset(
    code for code in (
        getattr(errno, "ECONNABORTED", None),
        getattr(errno, "ECONNRESET", None),
        getattr(errno, "EINTR", None),
        getattr(errno, "EAGAIN", None),
        getattr(errno, "EWOULDBLOCK", None),
        getattr(errno, "EPROTO", None),
        10004,  # WSAEINTR
        10035,  # WSAEWOULDBLOCK
        10053,  # WSAECONNABORTED
        10054,  # WSAECONNRESET
    )
    if code is not None
)


def config_dir() -> Path:
    """Return the user's Forge config folder (%APPDATA%\\forge on Windows, XDG on POSIX)."""
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        return Path(base or Path.home() / "AppData/Roaming") / "forge"
    base = os.environ.get("XDG_CONFIG_HOME")
    return Path(base or Path.home() / ".config") / "forge"


def _strip_windows_extended_prefix(raw: str) -> str:
    if raw.startswith("\\\\?\\UNC\\"):
        return "\\\\" + raw[8:]
    if raw.startswith("\\\\?\\"):
        return raw[4:]
    return raw


def _normalize_windows_spelling(path: str | Path) -> str:
    raw = str(path)
    if os.name == "nt":
        try:
            raw = str(Path(raw).resolve())
        except OSError:
            pass
    cleaned = _strip_windows_extended_prefix(raw)
    return ntpath.normcase(ntpath.normpath(cleaned))


def _windows_path_identity(path: str | Path) -> tuple[str, tuple[int, int] | None]:
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "absent", None
    except OSError:
        return "unavailable", None
    if st.st_dev and st.st_ino:
        return "id", (st.st_dev, st.st_ino)
    return "unavailable", None


def _windows_same_checkout(a: str | Path, b: str | Path) -> bool:
    if str(a) == str(b):
        return True
    state_a, id_a = _windows_path_identity(a)
    state_b, id_b = _windows_path_identity(b)
    if state_a == "id" and state_b == "id":
        return id_a == id_b
    if (state_a == "id" and state_b == "absent") or (state_a == "absent" and state_b == "id"):
        return False
    return _normalize_windows_spelling(a) == _normalize_windows_spelling(b)


def normalize_checkout(path: str | Path) -> str:
    """Normalize a checkout path spelling (case/slash/8.3 on Windows, exact on POSIX)."""
    if os.name != "nt":
        return str(path)
    return _normalize_windows_spelling(path)


def same_checkout(a: str | Path, b: str | Path) -> bool:
    """Return True when two checkout paths refer to the same checkout on this OS."""
    if os.name != "nt":
        return str(a) == str(b)
    return _windows_same_checkout(a, b)


def find_project(projects: dict[str, Any], checkout: Path | str) -> tuple[str, dict[str, Any]] | None:
    """Find a project entry matching checkout, returning (stored_key, project_dict) or None."""
    if not isinstance(projects, dict):
        return None
    direct_key = str(checkout)
    direct = projects.get(direct_key)
    if isinstance(direct, dict):
        return direct_key, direct
    if os.name != "nt":
        return None
    for key, value in projects.items():
        if isinstance(key, str) and isinstance(value, dict) and same_checkout(key, checkout):
            return key, value
    return None


def lstat_if_exists(path: Path) -> os.stat_result | None:
    """Return os.lstat(path) without following symlinks/junctions, or None only if absent."""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _stat_is_reparse_point(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    if os.name != "nt":
        return False
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def is_reparse_point(path: Path) -> bool:
    """Return True for a symlink, Windows junction, or any NTFS reparse point (Python 3.11-safe)."""
    st = lstat_if_exists(path)
    return False if st is None else _stat_is_reparse_point(st)


def reject_reparse_point(path: Path, st: os.stat_result | None = None) -> None:
    info = lstat_if_exists(path) if st is None else st
    if info is not None and _stat_is_reparse_point(info):
        raise ValueError(f"{path} must not be a symlink, junction, or reparse point.")


def private(path: Path, info: os.stat_result, kind: int, mode: int) -> None:
    """Verify that path is a private owner-only file or directory on POSIX or Windows."""
    if os.name != "nt":
        if (info.st_uid != os.getuid() or stat.S_IFMT(info.st_mode) != kind
                or stat.S_IMODE(info.st_mode) != mode):
            raise ValueError(f"{path} must belong to the current user and have mode {mode:04o}.")
        return

    reject_reparse_point(path)
    if stat.S_IFMT(info.st_mode) != kind:
        expected = "directory" if kind == stat.S_IFDIR else "regular file"
        raise ValueError(f"{path} must be a private {expected}.")
    user_sid = _windows_current_user_sid()
    sddl = _windows_path_sddl(path)
    problem, fix_cmd = windows_acl_remediation(
        path, sddl, user_sid, _windows_is_admin(), is_dir=(kind == stat.S_IFDIR),
    )
    if problem is not None:
        raise ValueError(f"{path} has unsafe Windows permissions ({problem}). Fix with: {fix_cmd}")


def restrict_private_path(path: Path, *, is_dir: bool) -> None:
    """Apply owner-only permissions to path (0700/0600 on POSIX, trusted icacls.exe on Windows)."""
    if os.name != "nt":
        os.chmod(path, 0o700 if is_dir else 0o600)
        return
    reject_reparse_point(path)
    user_sid = _windows_current_user_sid()
    grant = f"*{user_sid}:(OI)(CI)F" if is_dir else f"*{user_sid}:F"
    icacls = _windows_icacls_exe()
    clean_env = {k: v for k, v in os.environ.items() if k not in _TOKEN_ENV_VARS}
    result = subprocess.run(
        [icacls, str(path), "/inheritance:r", "/grant:r", grant],
        env=clean_env,
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise ValueError(f"Could not restrict Windows permissions on {path}: {detail}")


def verify_windows_dir(path: Path) -> None:
    """On Windows, verify an existing config directory is not a reparse point and has private ACLs."""
    if os.name != "nt":
        return
    st = path.lstat()
    reject_reparse_point(path, st)
    private(path, st, stat.S_IFDIR, 0o700)


def ensure_private_dir(path: Path, *, allow_existing_posix: bool = False) -> Path:
    """Ensure path exists as a private directory.

    On Windows, always rejects symlinks/junctions and enforces owner-only ACLs even for an
    existing directory without following symlinks. On POSIX, set allow_existing_posix=True for
    the top-level ~/.config/forge folder to preserve compatibility with existing 0755 or
    dotfiles-symlinked config directories.
    """
    if os.name != "nt" and allow_existing_posix:
        existed = path.exists()
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not existed:
            restrict_private_path(path, is_dir=True)
        return path

    st = lstat_if_exists(path)
    if st is None:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        restrict_private_path(path, is_dir=True)
        st = path.lstat()
    elif os.name == "nt":
        reject_reparse_point(path, st)
    private(path, st, stat.S_IFDIR, 0o700)
    return path


def replace_file(src: Path, dst: Path) -> None:
    """Replace dst with src, retrying transient Windows sharing violations."""
    if os.name != "nt":
        os.replace(src, dst)
        return
    last_error: PermissionError | None = None
    for attempt in range(_REPLACE_RETRIES):
        try:
            os.replace(src, dst)
            return
        except PermissionError as error:
            last_error = error
            if attempt + 1 < _REPLACE_RETRIES:
                time.sleep(_REPLACE_BASE_DELAY * (attempt + 1))
    assert last_error is not None
    raise last_error


@contextmanager
def open_private_read(path: Path, *, binary: bool = True) -> Iterator[Any]:
    """Open path read-only without following symlinks/junctions and verify private permissions."""
    if os.name == "nt":
        reject_reparse_point(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if binary:
        flags |= getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    mode = "rb" if binary else "r"
    kwargs: dict[str, Any] = {} if binary else {"encoding": "utf-8"}
    with os.fdopen(fd, mode, **kwargs) as stream:
        private(path, os.fstat(stream.fileno()), stat.S_IFREG, 0o600)
        yield stream


def write_private_text(path: Path, prefix: str, content: str) -> None:
    """Atomically write UTF-8 text to a private owner-only file."""
    temp_path = path.parent / f"{prefix}-{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            if os.name == "nt":
                restrict_private_path(temp_path, is_dir=False)
            private(temp_path, os.fstat(handle.fileno()), stat.S_IFREG, 0o600)
            handle.write(content)
        replace_file(temp_path, path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


@contextmanager
def exclusive_lock(
    path: Path,
    *,
    blocking: bool = False,
    busy_message: str = "That Slack listener is already running.",
) -> Iterator[None]:
    """Acquire an exclusive cross-process lock on a private lock file."""
    if os.name == "nt":
        reject_reparse_point(path)
    created = False
    base_flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, base_flags | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
    except FileExistsError:
        if os.name == "nt":
            reject_reparse_point(path)
        fd = os.open(path, base_flags, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        if created and os.name == "nt":
            restrict_private_path(path, is_dir=False)
        private(path, os.fstat(handle.fileno()), stat.S_IFREG, 0o600)
        if os.name != "nt":
            lock_flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fcntl.flock(handle, lock_flags)
            except BlockingIOError:
                raise ValueError(busy_message) from None
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
            return

        handle.seek(0)
        if blocking:
            while True:  # LK_LOCK times out after 10 seconds
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except (BlockingIOError, PermissionError, OSError):
                    pass
        else:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except (BlockingIOError, PermissionError, OSError):
                raise ValueError(busy_message) from None
        try:
            yield
        finally:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass


def is_lock_held(lock_path: Path) -> bool:
    """Return True if another process holds the exclusive lock on lock_path."""
    st = lstat_if_exists(lock_path)
    if st is None:
        return False
    if os.name == "nt":
        reject_reparse_point(lock_path, st)
    try:
        fd = os.open(lock_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "r+b") as handle:
        private(lock_path, os.fstat(handle.fileno()), stat.S_IFREG, 0o600)
        if os.name != "nt":
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
            return False

        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except (BlockingIOError, PermissionError, OSError):
            return True
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return False


def unlink_retry(path: Path) -> None:
    """Remove path if present, retrying transient Windows PermissionError."""
    if os.name != "nt":
        path.unlink(missing_ok=True)
        return
    last_error: PermissionError | None = None
    for attempt in range(_REPLACE_RETRIES):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError as error:
            last_error = error
            if attempt + 1 < _REPLACE_RETRIES:
                time.sleep(_REPLACE_BASE_DELAY * (attempt + 1))
    assert last_error is not None
    raise last_error


def inbox_suffix() -> str:
    """Return the local inbox path suffix for the current OS."""
    return ".endpoint" if os.name == "nt" else ".sock"


def inbox_token(server: socket.socket) -> str | None:
    """Return the auth token bound to a loopback inbox server socket, or None for AF_UNIX."""
    with _INBOX_TOKENS_LOCK:
        return _INBOX_TOKENS.get(id(server))


def read_bounded_line(
    connection: socket.socket,
    *,
    max_bytes: int = INBOX_MAX_AUTH_LINE,
    timeout: float = 2.0,
) -> bytes | None:
    """Read one newline-delimited request line within max_bytes and total timeout."""
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        connection.settimeout(remaining)
        want = min(4096, max_bytes + 1 - len(buf))
        if want <= 0:
            return None
        try:
            chunk = connection.recv(want)
        except (OSError, TimeoutError):
            return None
        if not chunk:
            return bytes(buf) if buf and len(buf) <= max_bytes else None
        nl = chunk.find(b"\n")
        if nl != -1:
            buf.extend(chunk[:nl + 1])
            return bytes(buf) if len(buf) <= max_bytes else None
        buf.extend(chunk)
        if len(buf) > max_bytes:
            return None


def is_transient_accept_error(error: OSError) -> bool:
    """Return True when accept() failed due to a client disconnect rather than listener failure."""
    return (
        error.errno in _TRANSIENT_ACCEPT_ERRNOS
        or getattr(error, "winerror", None) in _TRANSIENT_ACCEPT_ERRNOS
    )


def read_inbox_request(
    connection: socket.socket,
    *,
    expected_token: str | None = None,
    max_bytes: int = INBOX_MAX_AUTH_LINE,
    timeout: float = 2.0,
) -> dict[str, Any] | None:
    """Read, parse, and authenticate one bounded inbox request line, returning None on rejection."""
    line = read_bounded_line(connection, max_bytes=max_bytes, timeout=timeout)
    if not line:
        return None
    try:
        request = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(request, dict):
        return None
    if expected_token is not None:
        supplied = request.get("token")
        if (
            not isinstance(supplied, str)
            or not supplied.isascii()
            or not hmac.compare_digest(supplied, expected_token)
        ):
            return None
    return request


@contextmanager
def open_loopback_inbox(path: Path) -> Iterator[socket.socket]:
    """Open an authenticated 127.0.0.1 TCP inbox with an owner-only .endpoint file."""
    ready_path = path.with_suffix(".ready")
    with exclusive_lock(path.with_suffix(".lock")), socket.socket(
        socket.AF_INET, socket.SOCK_STREAM,
    ) as server:
        reject_reparse_point(path)
        unlink_retry(path)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = int(server.getsockname()[1])
        token = secrets.token_hex(32)
        key = id(server)
        with _INBOX_TOKENS_LOCK:
            _INBOX_TOKENS[key] = token
        try:
            payload = json.dumps({"port": port, "token": token}) + "\n"
            write_private_text(path, ".endpoint", payload)
            with exclusive_lock(ready_path):
                yield server
        finally:
            with _INBOX_TOKENS_LOCK:
                _INBOX_TOKENS.pop(key, None)
            unlink_retry(path)


@contextmanager
def open_inbox(path: Path) -> Iterator[socket.socket]:
    """Open the local inbox socket (AF_UNIX on POSIX, authenticated loopback on Windows)."""
    if os.name == "nt":
        with open_loopback_inbox(path) as server:
            yield server
        return
    with exclusive_lock(path.with_suffix(".lock")), socket.socket(socket.AF_UNIX) as server:
        st = lstat_if_exists(path)
        if st is not None:
            private(path, st, stat.S_IFSOCK, 0o600)
            path.unlink()
        temp_path = path.parent / f".{path.stem}.t"
        temp_path.unlink(missing_ok=True)
        server.bind(str(temp_path))
        try:
            temp_path.chmod(0o600)
            server.listen()
            os.replace(temp_path, path)
            yield server
        finally:
            temp_path.unlink(missing_ok=True)
            path.unlink(missing_ok=True)


def read_loopback_endpoint(path: Path) -> tuple[int, str]:
    """Read and validate (port, token) from an owner-only .endpoint file."""
    with open_private_read(path, binary=False) as stream:
        try:
            data = json.load(stream)
        except ValueError as error:
            raise ValueError("Invalid Slack listener endpoint file.") from error
    if not isinstance(data, dict):
        raise ValueError("Invalid Slack listener endpoint file.")
    port = data.get("port")
    token = data.get("token")
    if (isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535)
            or not isinstance(token, str) or len(token) < 32):
        raise ValueError("Invalid Slack listener endpoint file.")
    return port, token


def connect_loopback_inbox(
    path: Path,
    payload: dict[str, Any],
    *,
    timeout: float = 2.0,
) -> socket.socket:
    """Connect to a loopback inbox endpoint and send an authenticated request line."""
    ready_path = path.with_suffix(".ready")
    if not is_lock_held(ready_path):
        raise ConnectionRefusedError("Slack listener is not running.")
    port, token = read_loopback_endpoint(path)
    connection = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        connection.settimeout(timeout)
        connection.connect(("127.0.0.1", port))
        if not is_lock_held(ready_path) or read_loopback_endpoint(path) != (port, token):
            raise ConnectionRefusedError("Slack listener is not running.")
        wire = {**payload, "token": token}
        connection.sendall(json.dumps(wire).encode() + b"\n")
        return connection
    except Exception:
        connection.close()
        raise


def connect_inbox(
    path: Path,
    payload: dict[str, Any],
    *,
    timeout: float = 2.0,
) -> socket.socket:
    """Connect to the local inbox and send one request line (AF_UNIX on POSIX, loopback on Windows)."""
    if os.name == "nt":
        return connect_loopback_inbox(path, payload, timeout=timeout)
    st = lstat_if_exists(path)
    if st is None:
        raise FileNotFoundError(str(path))
    private(path, st, stat.S_IFSOCK, 0o600)
    connection = socket.socket(socket.AF_UNIX)
    try:
        connection.settimeout(timeout)
        connection.connect(str(path))
        connection.sendall(json.dumps(payload).encode() + b"\n")
        return connection
    except Exception:
        connection.close()
        raise


def _is_windows_abs_dir(entry: str) -> bool:
    if not entry or entry in (".", ".."):
        return False
    drive, _ = ntpath.splitdrive(entry)
    return bool(drive) and ntpath.isabs(entry)


def _windows_is_same_or_descendant(candidate: str | Path, root: str | Path) -> bool:
    if _windows_same_checkout(candidate, root):
        return True
    starts: list[Path] = [Path(candidate)]
    if os.name == "nt":
        try:
            resolved = Path(candidate).resolve()
        except OSError:
            resolved = None
        if resolved is not None and str(resolved) != str(starts[0]):
            starts.append(resolved)
    for start in starts:
        for ancestor in (start, *start.parents):
            if _windows_same_checkout(ancestor, root):
                return True
    state_c, _ = _windows_path_identity(candidate)
    state_r, _ = _windows_path_identity(root)
    if state_c == "id" and state_r == "id":
        return False
    root_norm = _normalize_windows_spelling(root).rstrip("\\")
    cand_norm = _normalize_windows_spelling(candidate).rstrip("\\")
    return cand_norm == root_norm or cand_norm.startswith(root_norm + "\\")


def _git_checkout_root(path: Path) -> Path | None:
    """Return the enclosing git checkout root for path if one exists."""
    for candidate in (path, *path.parents):
        try:
            if (candidate / ".git").exists():
                return candidate
        except OSError:
            continue
    return None


def _is_windows_system_or_profile_ancestor(path: str | Path) -> bool:
    """Return True if path is a drive root or an ancestor of a standard Windows tool/profile dir."""
    norm = _normalize_windows_spelling(path)
    _, tail = ntpath.splitdrive(norm)
    if not tail or tail in ("\\", "/"):
        return True
    protected: list[Path] = [Path.home()]
    for var in ("APPDATA", "LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)", "SystemRoot"):
        val = os.environ.get(var)
        if val:
            protected.append(Path(val))
    return any(_windows_is_same_or_descendant(root, path) for root in protected)


def _windows_codex_excluder(
    checkout: str | Path | None = None,
    extra_checkouts: tuple[str | Path, ...] = (),
):
    """Return a predicate identifying untrusted Windows PATH directories for Codex execution."""
    descendant_roots: list[str | Path] = []
    for raw_root in (checkout, *extra_checkouts):
        if raw_root is None:
            continue
        descendant_roots.append(raw_root)
        git_root = _git_checkout_root(Path(raw_root))
        if git_root is not None:
            descendant_roots.append(git_root)
    try:
        cwd: str | None = os.getcwd()
    except OSError:
        cwd = None
    if cwd is not None:
        git_root = _git_checkout_root(Path(cwd))
        if git_root is not None:
            descendant_roots.append(git_root)
        elif not _is_windows_system_or_profile_ancestor(cwd):
            descendant_roots.append(cwd)

    def _excluded(directory: str | Path) -> bool:
        if cwd is not None and _windows_same_checkout(directory, cwd):
            return True
        return any(_windows_is_same_or_descendant(directory, root) for root in descendant_roots)

    return _excluded


def _windows_safe_path_dirs(excluded, path_env: str | None = None) -> list[str]:
    raw_path = os.environ.get("PATH", "") if path_env is None else path_env
    safe: list[str] = []
    for raw_entry in raw_path.split(";"):
        entry = raw_entry.strip().strip('"')
        if not _is_windows_abs_dir(entry) or excluded(entry):
            continue
        safe.append(entry)
    return safe


def _find_windows_executable(
    name: str,
    *,
    exclude_dir: str | Path | None = None,
    extra_excludes: tuple[str | Path, ...] = (),
    path_env: str | None = None,
    pathext_env: str | None = None,
) -> str | None:
    """Find an executable on Windows PATH without searching CWD or checkout descendants."""
    raw_pathext = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD") if pathext_env is None else pathext_env
    exts = [
        ext if ext.startswith(".") else f".{ext}"
        for part in raw_pathext.split(";")
        if (ext := part.strip())
    ] or [".COM", ".EXE", ".BAT", ".CMD"]
    excluded = _windows_codex_excluder(exclude_dir, extra_excludes)
    for entry in _windows_safe_path_dirs(excluded, path_env=path_env):
        base = Path(entry)
        for ext in exts:
            for suffix in (ext, ext.lower()) if ext != ext.lower() else (ext,):
                candidate = base / f"{name}{suffix}"
                try:
                    if not candidate.is_file():
                        continue
                    resolved_parent = candidate.resolve().parent
                except OSError:
                    continue
                if excluded(resolved_parent):
                    continue
                return str(candidate)
    return None


def find_codex(
    checkout: str | Path | None = None,
    *,
    extra_checkouts: tuple[str | Path, ...] = (),
) -> str | None:
    """Locate the codex executable safely without searching CWD or checkouts on Windows."""
    if os.name != "nt":
        return shutil.which("codex")
    return _find_windows_executable("codex", exclude_dir=checkout, extra_excludes=extra_checkouts)


def codex_subprocess_kwargs(
    receipt_dir: Path,
    checkout: str | Path | None = None,
    *,
    extra_checkouts: tuple[str | Path, ...] = (),
) -> dict[str, Any]:
    """Return trusted cwd and filtered PATH env for running Codex shims on Windows."""
    if os.name != "nt":
        return {}
    excluded = _windows_codex_excluder(checkout, extra_checkouts)
    safe_dirs = _windows_safe_path_dirs(excluded)
    env = {
        k: v for k, v in os.environ.items()
        if k.upper() not in _TOKEN_ENV_VARS
        and k.upper() not in ("PATH", "NODEFAULTCURRENTDIRECTORYINEXEPATH")
    }
    env["PATH"] = ";".join(safe_dirs)
    env["NoDefaultCurrentDirectoryInExePath"] = "1"
    return {"cwd": str(receipt_dir), "env": env}


def configure_stdio() -> None:
    """Reconfigure standard streams to UTF-8 (errors='replace') when supported."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def spawn_background_listener(log_path: Path) -> tuple[subprocess.Popen[Any], int]:
    """Open private append log and spawn a detached background forge-slack listener."""
    if os.name == "nt":
        reject_reparse_point(log_path)
    created = False
    base_flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    try:
        log_fd = os.open(log_path, base_flags | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
    except FileExistsError:
        if os.name == "nt":
            reject_reparse_point(log_path)
        log_fd = os.open(log_path, base_flags, 0o600)
    try:
        if created and os.name == "nt":
            restrict_private_path(log_path, is_dir=False)
        info = os.fstat(log_fd)
        private(log_path, info, stat.S_IFREG, 0o600)
        # Position the underlying OS handle at EOF so Windows Popen's duplicated
        # handle appends after existing diagnostics instead of overwriting from 0.
        log_offset = os.lseek(log_fd, 0, os.SEEK_END)
        spawn_kwargs: dict[str, Any] = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
            if os.name == "nt"
            else {"start_new_session": True}
        )
        proc = subprocess.Popen(
            [sys.executable, "-P", "-m", "forge.slack", "listen"],
            stdin=subprocess.DEVNULL,
            stdout=log_fd,
            stderr=log_fd,
            close_fds=True,
            **spawn_kwargs,
        )
    finally:
        os.close(log_fd)
    return proc, log_offset


def stop_listener_process(
    pid: int,
    inbox_path: Path,
    *,
    shutdown: Callable[[Path], bool] | None = None,
) -> bool:
    """Ask the running listener to shut down cleanly (SIGTERM on POSIX, loopback RPC on Windows)."""
    if os.name == "nt":
        if shutdown is None:
            raise ValueError("Pass shutdown on Windows to stop the Slack listener.")
        return shutdown(inbox_path)
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False
