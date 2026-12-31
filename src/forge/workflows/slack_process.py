"""Listener log reading, status formatting, PID inspection, and stop helpers."""
import ctypes
from datetime import datetime, timezone
import os
from pathlib import Path
import shlex
import stat
import subprocess
import time

from forge.adapters import process_control
from forge.state import slack_inbox, slack_platform
from forge.state.slack_format import _sanitize_log_text
from forge.workflows import slack_service

STOP_TIMEOUT = 10.0


def _log_size(log_path: Path) -> int:
    info = slack_platform.lstat_if_exists(log_path)
    if info is None:
        return 0
    try:
        slack_inbox.private(log_path, info, stat.S_IFREG, 0o600)
        return info.st_size
    except (OSError, ValueError):
        return 0


def _read_log_lines(log_path: Path, offset: int, data: dict, *, sanitize=_sanitize_log_text) -> list[str]:
    if slack_platform.lstat_if_exists(log_path) is None:
        return []
    try:
        with slack_platform.open_private_read(log_path, binary=True) as stream:
            stream.seek(offset)
            chunk = stream.read(4096).decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return []
    result: list[str] = []
    for raw in chunk.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("forge-slack: "):
            line = line[len("forge-slack: "):]
        result.append(sanitize(line, data))
    return result


def _read_startup_error(log_path: Path, offset: int, data: dict, *, read_log_lines=_read_log_lines) -> str:
    lines = read_log_lines(log_path, offset, data)
    return lines[-1] if lines else ""


def _read_shutdown_error(log_path: Path, offset: int, data: dict, *, read_log_lines=_read_log_lines) -> str:
    for line in reversed(read_log_lines(log_path, offset, data)):
        if "Slack Socket Mode did not close cleanly" in line or "Slack Socket Mode close failed" in line:
            return line
    return ""


def _build_status(directory: Path, data: dict) -> dict:
    inbox_path = slack_inbox.inbox(directory, data["user_id"])
    live = slack_inbox.query_status(inbox_path)
    lock_held = True if live is not None else slack_inbox.is_lock_held(inbox_path)
    status_unavailable = live is None and lock_held
    live_by_key = {
        (item["channel"], item["session"]): item
        for item in (live.get("sessions", []) if live is not None else [])
    }
    projects: list[dict] = []
    sessions: list[dict] = []
    for path_str, project in data["projects"].items():
        channel = project["channel"]
        proj_entry: dict = {
            "path": path_str,
            "channel": channel,
            "main": bool(project.get("main", True)),
            "sessions": list(project["sessions"]),
        }
        if project.get("alias"):
            proj_entry["alias"] = project["alias"]
        if project.get("deliver"):
            proj_entry["deliver"] = project["deliver"]
        projects.append(proj_entry)
        for sess_name in project["sessions"]:
            info = live_by_key.get((channel, sess_name))
            if info is not None:
                sessions.append(dict(info))
            else:
                sessions.append({
                    "channel": channel,
                    "session": sess_name,
                    "mode": "unarmed",
                    "armed": False,
                    "queued": 0,
                })
    raw_missing_scopes = live.get("missing_scopes") if live is not None else None
    missing_scopes = (
        [item for item in raw_missing_scopes if isinstance(item, str) and item]
        if isinstance(raw_missing_scopes, list)
        else None
    )
    report: dict = {
        "running": live is not None or lock_held,
        "connected": (
            bool(live.get("connected", False))
            if live is not None
            else (None if status_unavailable else False)
        ),
        "pid": live.get("pid") if live is not None else None,
        "dropped_unlisted_mentions": (
            live.get("dropped_unlisted_mentions")
            if live is not None and isinstance(live.get("dropped_unlisted_mentions"), int)
            and not isinstance(live.get("dropped_unlisted_mentions"), bool)
            else (None if (status_unavailable or live is not None) else 0)
        ),
        "missing_scopes": missing_scopes,
        "projects": projects,
        "sessions": sessions,
    }
    if status_unavailable:
        report["status_unavailable"] = True
        report["note"] = (
            "A live Slack listener holds the inbox lock but did not answer status requests "
            "(likely an older foreground listener or an unresponsive process). Stop that "
            "forge-slack listen process (for example with Ctrl-C in its terminal), then "
            "restart with: forge-slack listen --background"
        )
    return report


def _format_status(report: dict) -> str:
    mode_labels = {
        "wait": "armed (wait)",
        "channel": "armed (channel)",
        "codex": "bound (codex)",
        "rearming": "re-arming (wait)",
        "unarmed": "unarmed",
    }
    unavailable = bool(report.get("status_unavailable"))
    if unavailable:
        lines = [
            "Slack listener: running (status unavailable; older or unresponsive listener)",
            "Slack connection: unknown",
        ]
    elif report["running"]:
        lines = [
            f"Slack listener: running (pid {report['pid']})",
            f"Slack connection: {'connected' if report['connected'] else 'disconnected'}",
        ]
        dropped_unlisted = report.get("dropped_unlisted_mentions")
        if dropped_unlisted is None:
            lines.append(
                "Dropped unlisted bot mentions: unavailable (older listener; "
                "restart with: forge-slack stop && forge-slack listen --background)"
            )
        else:
            lines.append(f"Dropped unlisted bot mentions: {int(dropped_unlisted)}")
        missing_scopes = report.get("missing_scopes")
        if missing_scopes:
            detail = "file downloads" if missing_scopes == ["files:read"] else "all Slack features"
            lines.append(
                f"Missing scopes: {', '.join(missing_scopes)} "
                f"(apply `forge-slack manifest`, reinstall the Slack app, and restart with "
                f"`forge-slack stop && forge-slack listen --background` to enable {detail})"
            )
    else:
        lines = [
            "Slack listener: stopped",
            "Slack connection: disconnected",
        ]
    lines.append("Projects:")
    sessions_by_key = {(item["channel"], item["session"]): item for item in report["sessions"]}
    for project in report["projects"]:
        alias_suffix = f", alias {project['alias']}" if project.get("alias") else ""
        lines.append(f"  {project['path']} (channel {project['channel']}{alias_suffix}):")
        if report["running"] and not unavailable:
            for sess_name in project["sessions"]:
                info = sessions_by_key.get((project["channel"], sess_name), {})
                state = mode_labels.get(info.get("mode", "unarmed"), "unarmed")
                queued = int(info.get("queued", 0))
                lines.append(f"    {sess_name}: {state}, {queued} queued")
        else:
            lines.append(f"    sessions: {', '.join(project['sessions'])}")
    if unavailable:
        lines.append(
            "Stop the existing forge-slack listen process (for example with Ctrl-C in its "
            "terminal), then restart with: forge-slack listen --background"
        )
    elif not report["running"]:
        lines.append("Start it with: forge-slack listen --background")
    return "\n".join(lines)


def _process_started_after(recorded: dict | None, launch_epoch: float) -> bool:
    if not recorded or "started" not in recorded:
        return False
    if os.name == "nt":
        try:
            started_ft = int(recorded["started"])
        except (TypeError, ValueError):
            return False
        return (started_ft / 10_000_000) - 11644473600 >= launch_epoch - 2.0
    try:
        dt = datetime.strptime(str(recorded["started"]), "UTC %a %b %d %H:%M:%S %Y")
    except ValueError:
        return False
    return dt.replace(tzinfo=timezone.utc).timestamp() >= launch_epoch - 2.0


def _is_forge_slack_exe(token: str) -> bool:
    base = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base in ("forge-slack", "forge-slack.exe")


def _is_listener_cmdline(tokens: list[str], *, is_forge_slack_exe=_is_forge_slack_exe) -> bool:
    if not tokens:
        return False
    if is_forge_slack_exe(tokens[0]):
        return tokens[1:] == ["listen"]
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "-m":
            return (
                idx + 2 < len(tokens)
                and tokens[idx + 1] == "forge.slack"
                and tokens[idx + 2:] == ["listen"]
            )
        if tok in ("-c", "--"):
            return False
        if tok.startswith("-"):
            idx += 2 if tok in ("-W", "-X") else 1
            continue
        return is_forge_slack_exe(tok) and tokens[idx + 1:] == ["listen"]
    return False


def _windows_split_cmdline(cmdline: str) -> list[str]:
    if not cmdline.strip():
        return []
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    shell32.CommandLineToArgvW.argtypes = [ctypes.wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.wintypes.LPWSTR)
    argc = ctypes.c_int(0)
    argv_ptr = shell32.CommandLineToArgvW(cmdline, ctypes.byref(argc))
    if not argv_ptr:
        return []
    try:
        return [argv_ptr[i] for i in range(argc.value)]
    finally:
        kernel32.LocalFree(argv_ptr)


def _windows_process_cmdline(handle: int, pid: int) -> str | None:
    class _UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", ctypes.wintypes.USHORT),
            ("MaximumLength", ctypes.wintypes.USHORT),
            ("Buffer", ctypes.c_void_p),
        ]

    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
    ntdll.NtQueryInformationProcess.argtypes = [
        ctypes.wintypes.HANDLE,
        ctypes.wintypes.ULONG,
        ctypes.c_void_p,
        ctypes.wintypes.ULONG,
        ctypes.POINTER(ctypes.wintypes.ULONG),
    ]
    ntdll.NtQueryInformationProcess.restype = ctypes.wintypes.ULONG

    needed = ctypes.wintypes.ULONG(0)
    size = 1024
    for _ in range(3):
        buf = ctypes.create_string_buffer(size)
        status = ntdll.NtQueryInformationProcess(handle, 60, buf, size, ctypes.byref(needed))
        if status == 0:
            us = _UNICODE_STRING.from_buffer_copy(buf.raw[:ctypes.sizeof(_UNICODE_STRING)])
            if not us.Buffer or not us.Length:
                return ""
            return ctypes.wstring_at(us.Buffer, us.Length // 2)
        if status in (0xC0000004, 0xC0000023, 0x80000005) and needed.value > size:
            size = needed.value
            continue
        break

    try:
        ps_path = Path(slack_platform._windows_icacls_exe()).parent / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    except OSError:
        return None
    if not ps_path.is_file():
        return None
    clean_env = {k: v for k, v in os.environ.items() if k.upper() not in slack_platform._TOKEN_ENV_VARS}
    try:
        result = subprocess.run(
            [str(ps_path), "-NoProfile", "-Command", f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"],
            env=clean_env,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _inspect_listener_pid(
    pid: int,
    *,
    windows_process_cmdline=_windows_process_cmdline,
    windows_split_cmdline=_windows_split_cmdline,
    is_listener_cmdline=_is_listener_cmdline,
) -> bool | None:
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD)
        kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
        kernel32.GetProcessTimes.argtypes = (
            ctypes.wintypes.HANDLE, *([ctypes.POINTER(ctypes.wintypes.FILETIME)] * 4),
        )
        kernel32.GetProcessTimes.restype = ctypes.wintypes.BOOL
        kernel32.CloseHandle.argtypes = (ctypes.wintypes.HANDLE,)
        kernel32.CloseHandle.restype = ctypes.wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return None if ctypes.get_last_error() == 87 else False
        try:
            created, exited, kernel, user = (ctypes.wintypes.FILETIME() for _ in range(4))
            if not kernel32.GetProcessTimes(
                handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user),
            ):
                return False
            if exited.dwLowDateTime or exited.dwHighDateTime:
                return None
            try:
                proc_sid = slack_platform._windows_process_user_sid(handle)
                my_sid = slack_platform._windows_current_user_sid()
            except OSError:
                return False
            if proc_sid.upper() != my_sid.upper():
                return False
            cmdline = windows_process_cmdline(handle, pid)
            if not cmdline:
                return False
            return is_listener_cmdline(windows_split_cmdline(cmdline))
        finally:
            kernel32.CloseHandle(handle)
    if Path("/proc").is_dir():
        proc_dir = Path(f"/proc/{pid}")
        try:
            uid = proc_dir.stat().st_uid
            status_text = (proc_dir / "status").read_text(encoding="utf-8", errors="replace")
            raw_cmdline = (proc_dir / "cmdline").read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            return False
        for line in status_text.splitlines():
            if line.startswith("State:"):
                if line.split(":", 1)[1].strip().startswith("Z"):
                    return None
                break
        if uid != os.getuid():
            return False
        tokens = [
            part.decode("utf-8", errors="replace")
            for part in raw_cmdline.split(b"\x00")
            if part
        ]
        return is_listener_cmdline(tokens)
    try:
        result = subprocess.run(
            ["ps", "-ww", "-o", "uid=,stat=,args=", "-p", str(pid)],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    line = result.stdout.strip()
    if result.returncode != 0 or not line:
        return None
    parts = line.split(None, 2)
    if len(parts) < 3:
        return False
    uid_str, proc_stat, cmdline = parts
    if proc_stat.startswith("Z"):
        return None
    try:
        uid = int(uid_str)
    except ValueError:
        return False
    if uid != os.getuid():
        return False
    try:
        tokens = shlex.split(cmdline)
    except ValueError:
        tokens = cmdline.split()
    return is_listener_cmdline(tokens)


def _stop_listener(
    directory: Path,
    data: dict,
    *,
    manual: bool = True,
    inspect_listener_pid=_inspect_listener_pid,
    log_size=_log_size,
    read_shutdown_error=_read_shutdown_error,
    stop_timeout: float = STOP_TIMEOUT,
) -> int:
    if manual:
        slack_service.record_manual_stop(directory)
    removal = slack_service.remove_service_result()

    def _finish(message: str) -> int:
        if removal.error:
            raise ValueError(
                f"{message} However, could not remove the keep-alive service ({removal.error})."
            )
        print(message)
        return 0

    pid_path = slack_inbox.pid_file(directory, data["user_id"])
    inbox_path = slack_inbox.inbox(directory, data["user_id"])
    lock_held = slack_inbox.is_lock_held(inbox_path)
    live = slack_inbox.query_status(inbox_path)
    if slack_platform.lstat_if_exists(pid_path) is None:
        if lock_held:
            raise ValueError(
                "A live Slack listener holds the inbox lock without a PID file (likely an older "
                "foreground listener). Stop that forge-slack listen process manually (for example "
                "with Ctrl-C in its terminal) before restarting."
            )
        return _finish("Slack listener is already stopped.")
    pid = slack_inbox.read_pid_file(pid_path)
    if not lock_held:
        slack_platform.unlink_retry(pid_path)
        return _finish("Slack listener is already stopped (removed stale PID file).")
    if live is None:
        raise ValueError(
            "A live Slack listener holds the inbox lock but did not answer status requests "
            "(likely an older or unresponsive listener). Stop that forge-slack listen process "
            "manually (for example with Ctrl-C in its terminal) before restarting."
        )
    live_pid = live.get("pid")
    if pid is None or live_pid != pid:
        raise ValueError(
            f"Refusing to stop PID {pid}: this inbox is owned by PID {live_pid}."
        )
    if inspect_listener_pid(pid) is not True:
        raise ValueError(
            f"Refusing to stop PID {pid}: it does not belong to your forge-slack listen process."
        )
    log_path = slack_inbox.log_file(directory)
    log_offset = log_size(log_path)
    recorded = process_control.identity(pid)
    if recorded is None:
        slack_platform.unlink_retry(pid_path)
        return _finish("Slack listener is already stopped.")
    if not slack_platform.stop_listener_process(pid, inbox_path, shutdown=slack_inbox.request_shutdown):
        if process_control._alive(recorded) is False and not slack_inbox.is_lock_held(inbox_path):
            slack_platform.unlink_retry(pid_path)
            return _finish("Slack listener is already stopped.")
        raise ValueError(f"Could not request shutdown for Slack listener (pid {pid}).")
    deadline = time.monotonic() + stop_timeout
    while time.monotonic() < deadline:
        if (process_control._alive(recorded) is False
                and slack_platform.lstat_if_exists(pid_path) is None
                and slack_platform.lstat_if_exists(inbox_path) is None
                and not slack_inbox.is_lock_held(inbox_path)):
            close_detail = read_shutdown_error(log_path, log_offset, data)
            if close_detail:
                raise ValueError(
                    f"Stopped Slack listener (pid {pid}), but closing Slack Socket Mode failed "
                    f"({close_detail}). Check {log_path} for details."
                )
            return _finish(f"Stopped Slack listener (pid {pid}).")
        time.sleep(0.05)
    raise ValueError(f"Slack listener (pid {pid}) did not stop within {int(stop_timeout)}s.")
