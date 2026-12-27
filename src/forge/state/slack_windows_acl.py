"""Pure stdlib Windows SDDL/ACL validation, remediation, and Win32 security helpers."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path

if os.name == "nt":
    import ctypes.wintypes

_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x00000001
_DACL_SECURITY_INFORMATION = 0x00000004
_SDDL_REVISION_1 = 1
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_SDDL_WELL_KNOWN_SIDS: dict[str, str] = {
    "WD": "S-1-1-0",
    "AU": "S-1-5-11",
    "BU": "S-1-5-32-545",
    "BG": "S-1-5-32-546",
    "AN": "S-1-5-7",
    "IU": "S-1-5-4",
    "NU": "S-1-5-2",
    "SU": "S-1-5-6",
    "AC": "S-1-15-2-1",
    "CO": "S-1-3-0",
    "CG": "S-1-3-1",
    "OW": "S-1-3-4",
    "PS": "S-1-5-10",
    "LS": "S-1-5-19",
    "NS": "S-1-5-20",
    "PU": "S-1-5-32-547",
    "SO": "S-1-5-32-549",
    "PO": "S-1-5-32-550",
    "BO": "S-1-5-32-551",
    "RU": "S-1-5-32-554",
    "RD": "S-1-5-32-555",
    "NO": "S-1-5-32-556",
}

_CACHED_WINDOWS_USER_SID: str | None = None
_CACHED_WINDOWS_IS_ADMIN: bool | None = None
_CACHED_WINDOWS_ICACLS: str | None = None


def _parse_sddl_sections(sddl: str) -> dict[str, str] | None:
    sections: dict[str, str] = {}
    markers: list[tuple[int, str]] = []
    depth = 0
    for idx, ch in enumerate(sddl):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return None
        elif ch == ":" and depth == 0:
            if idx == 0 or sddl[idx - 1] not in ("O", "G", "D", "S"):
                return None
            markers.append((idx - 1, sddl[idx - 1]))
    if depth != 0 or not markers:
        return None
    for pos, (start, tag) in enumerate(markers):
        end = markers[pos + 1][0] if pos + 1 < len(markers) else len(sddl)
        sections[tag] = sddl[start + 2:end]
    return sections


def _extract_aces(dacl: str) -> list[str] | None:
    first_paren = dacl.find("(")
    if first_paren == -1:
        return []
    flags = dacl[:first_paren]
    if flags and not flags.isalpha():
        return None
    aces: list[str] = []
    idx = first_paren
    while idx < len(dacl):
        if dacl[idx] != "(":
            return None
        depth = 0
        start = idx
        while idx < len(dacl):
            if dacl[idx] == "(":
                depth += 1
            elif dacl[idx] == ")":
                depth -= 1
                if depth == 0:
                    aces.append(dacl[start + 1:idx])
                    idx += 1
                    break
            idx += 1
        else:
            return None
    return aces


def _inspect_windows_sddl(
    sddl: str,
    user_sid: str,
    is_admin: bool,
) -> tuple[str | None, bool, list[str], bool, bool]:
    """Inspect SDDL and return (problem, bad_owner, bad_trustees, dacl_problem, needs_reset)."""
    if not sddl or not user_sid:
        return "missing security descriptor", True, [], True, True
    sections = _parse_sddl_sections(sddl)
    if sections is None:
        return "malformed security descriptor", True, [], True, True

    owner = sections.get("O", "")
    user_upper = user_sid.upper()
    user_aliases = {user_upper, "LA"} if user_upper.endswith("-500") else {user_upper}
    allowed_owners = user_aliases | ({"BA", "S-1-5-32-544"} if is_admin else set())
    bad_owner = not owner or owner.upper() not in allowed_owners

    bad_trustees: list[str] = []
    seen_bad: set[str] = set()
    dacl_reason: str | None = None
    needs_reset = False

    if "D" not in sections:
        dacl_reason = "missing DACL"
        needs_reset = True
    else:
        dacl = sections["D"]
        if not dacl or dacl.upper() == "NO_ACCESS_CONTROL":
            dacl_reason = "empty DACL"
        else:
            aces = _extract_aces(dacl)
            if aces is None:
                dacl_reason = "malformed DACL"
                needs_reset = True
            elif not aces:
                dacl_reason = "empty DACL"
            else:
                allowed_trustees = user_aliases | {"SY", "S-1-5-18", "BA", "S-1-5-32-544"}
                allow_count = 0
                for ace in aces:
                    parts = ace.split(";")
                    if len(parts) < 6:
                        dacl_reason = "malformed ACE in DACL"
                        needs_reset = True
                        break
                    ace_type = parts[0].upper()
                    trustee = parts[5]
                    if ace_type in ("D", "OD", "XD"):
                        continue
                    if ace_type in ("A", "OA", "XA"):
                        allow_count += 1
                        if not trustee or trustee.upper() not in allowed_trustees:
                            label = trustee or "unknown"
                            if label.upper() not in seen_bad:
                                seen_bad.add(label.upper())
                                bad_trustees.append(label)
                        continue
                    dacl_reason = f"unsupported ACE type {parts[0]}"
                    needs_reset = True
                    break
                if allow_count == 0 and dacl_reason is None and not bad_trustees:
                    dacl_reason = "empty DACL"

    reasons: list[str] = []
    if bad_owner:
        reasons.append(f"owned by {owner or 'unknown'}, expected {user_sid}")
    if bad_trustees:
        reasons.append(f"grants access to {', '.join(bad_trustees)}")
    elif dacl_reason:
        reasons.append(dacl_reason)

    dacl_problem = bool(bad_trustees or dacl_reason)
    problem = "; ".join(reasons) if reasons else None
    return problem, bad_owner, bad_trustees, dacl_problem, needs_reset


def check_windows_sddl(sddl: str, user_sid: str, is_admin: bool) -> str | None:
    """Validate a Windows SDDL string for owner-only private storage.

    Returns None when safe, or a plain-English reason string when unsafe.
    """
    return _inspect_windows_sddl(sddl, user_sid, is_admin)[0]


def windows_acl_remediation(
    path: Path | str,
    sddl: str,
    user_sid: str,
    is_admin: bool,
    *,
    is_dir: bool,
) -> tuple[str | None, str | None]:
    """Return (problem, icacls_fix_command) for a Windows SDDL, or (None, None) when safe."""
    problem, bad_owner, bad_trustees, dacl_problem, needs_reset = _inspect_windows_sddl(
        sddl, user_sid, is_admin,
    )
    if problem is None:
        return None, None

    icacls = _windows_icacls_exe() if os.name == "nt" else r"C:\Windows\System32\icacls.exe"
    icacls_cmd = f'"{icacls}"' if any(ch.isspace() for ch in icacls) else icacls
    grant = f"*{user_sid}:(OI)(CI)F" if is_dir else f"*{user_sid}:F"
    cmds: list[str] = []
    if bad_owner:
        cmds.append(f'{icacls_cmd} "{path}" /setowner "*{user_sid}"')
    if dacl_problem:
        mapped_sids: list[str] = []
        for trustee in bad_trustees:
            upper = trustee.upper()
            if upper.startswith("S-1-"):
                mapped_sids.append(trustee)
            elif upper in _SDDL_WELL_KNOWN_SIDS:
                mapped_sids.append(_SDDL_WELL_KNOWN_SIDS[upper])
            else:
                needs_reset = True
        if needs_reset:
            cmds.append(f'{icacls_cmd} "{path}" /reset')
            cmds.append(f'{icacls_cmd} "{path}" /inheritance:r /grant:r "{grant}"')
        else:
            removals = "".join(f' /remove "*{sid}"' for sid in mapped_sids)
            cmds.append(f'{icacls_cmd} "{path}" /inheritance:r /grant:r "{grant}"{removals}')
    return problem, " && ".join(cmds)


def _windows_process_user_sid(process_handle: int) -> str:
    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", ctypes.wintypes.DWORD)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    kernel32.CloseHandle.restype = ctypes.wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32.OpenProcessToken.argtypes = [
        ctypes.wintypes.HANDLE,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(ctypes.wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = ctypes.wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        ctypes.wintypes.HANDLE,
        ctypes.wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(ctypes.wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = ctypes.wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = ctypes.wintypes.BOOL

    token = ctypes.wintypes.HANDLE()
    if not advapi32.OpenProcessToken(process_handle, _TOKEN_QUERY, ctypes.byref(token)):
        raise OSError(f"OpenProcessToken failed with error {ctypes.get_last_error()}")
    try:
        needed = ctypes.wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            raise OSError(f"GetTokenInformation size query failed with error {ctypes.get_last_error()}")
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, _TOKEN_USER, buf, needed.value, ctypes.byref(needed)):
            raise OSError(f"GetTokenInformation failed with error {ctypes.get_last_error()}")
        user = _SID_AND_ATTRIBUTES.from_buffer_copy(buf.raw[:ctypes.sizeof(_SID_AND_ATTRIBUTES)])
        str_ptr = ctypes.c_void_p()
        if not advapi32.ConvertSidToStringSidW(user.Sid, ctypes.byref(str_ptr)):
            raise OSError(f"ConvertSidToStringSidW failed with error {ctypes.get_last_error()}")
        try:
            return ctypes.wstring_at(str_ptr.value)
        finally:
            kernel32.LocalFree(str_ptr)
    finally:
        kernel32.CloseHandle(token)


def _windows_current_user_sid() -> str:
    global _CACHED_WINDOWS_USER_SID
    if _CACHED_WINDOWS_USER_SID is not None:
        return _CACHED_WINDOWS_USER_SID
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = ctypes.wintypes.HANDLE
    _CACHED_WINDOWS_USER_SID = _windows_process_user_sid(kernel32.GetCurrentProcess())
    return _CACHED_WINDOWS_USER_SID


def _windows_is_admin() -> bool:
    global _CACHED_WINDOWS_IS_ADMIN
    if _CACHED_WINDOWS_IS_ADMIN is not None:
        return _CACHED_WINDOWS_IS_ADMIN
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.IsUserAnAdmin.argtypes = []
    shell32.IsUserAnAdmin.restype = ctypes.wintypes.BOOL
    _CACHED_WINDOWS_IS_ADMIN = bool(shell32.IsUserAnAdmin())
    return _CACHED_WINDOWS_IS_ADMIN


def _windows_icacls_exe() -> str:
    """Resolve icacls.exe from the trusted Windows System32 folder, never CWD or PATH."""
    global _CACHED_WINDOWS_ICACLS
    if _CACHED_WINDOWS_ICACLS is not None:
        return _CACHED_WINDOWS_ICACLS

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetSystemDirectoryW.argtypes = [ctypes.wintypes.LPWSTR, ctypes.wintypes.UINT]
    kernel32.GetSystemDirectoryW.restype = ctypes.wintypes.UINT
    size = kernel32.GetSystemDirectoryW(None, 0)
    if size == 0:
        raise OSError(f"GetSystemDirectoryW failed with error {ctypes.get_last_error()}")
    buf = ctypes.create_unicode_buffer(size)
    written = kernel32.GetSystemDirectoryW(buf, size)
    if written == 0 or written >= size:
        raise OSError(f"GetSystemDirectoryW failed with error {ctypes.get_last_error()}")
    exe = Path(buf.value) / "icacls.exe"
    if not exe.is_file():
        raise FileNotFoundError(f"Trusted Windows icacls executable not found at {exe}")
    _CACHED_WINDOWS_ICACLS = str(exe)
    return _CACHED_WINDOWS_ICACLS


def _windows_path_sddl(path: Path) -> str:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32.GetNamedSecurityInfoW.argtypes = [
        ctypes.wintypes.LPCWSTR,
        ctypes.wintypes.DWORD,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = ctypes.wintypes.DWORD
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.wintypes.ULONG),
    ]
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = ctypes.wintypes.BOOL

    sec_info = _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION
    sd_ptr = ctypes.c_void_p()
    err = advapi32.GetNamedSecurityInfoW(
        str(path), _SE_FILE_OBJECT, sec_info, None, None, None, None, ctypes.byref(sd_ptr),
    )
    if err != 0:
        raise OSError(f"GetNamedSecurityInfoW failed for {path} with error {err}")
    try:
        sddl_ptr = ctypes.c_void_p()
        ok = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            sd_ptr, _SDDL_REVISION_1, sec_info, ctypes.byref(sddl_ptr), None,
        )
        if not ok:
            raise OSError(
                f"ConvertSecurityDescriptorToStringSecurityDescriptorW failed for {path} "
                f"with error {ctypes.get_last_error()}"
            )
        try:
            return ctypes.wstring_at(sddl_ptr.value)
        finally:
            kernel32.LocalFree(sddl_ptr)
    finally:
        kernel32.LocalFree(sd_ptr)
