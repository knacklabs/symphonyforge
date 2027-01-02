"""The five HTTPS calls Forge makes to Symphony Cloud, through the standard library.

Every call enforces https:// (or loopback http://), uses only HTTP/HTTPS handlers, follows no
redirect (so bearer tokens never travel to another host), reads a bounded answer, and reports
failure as status 0 instead of raising.
"""
from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.request
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from forge import __version__

ANSWER_LIMIT = 1024 * 1024
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_BAD_URL_CHARS = re.compile(r"[\s\x00-\x1f\x7f]")


class Answer(NamedTuple):
    status: int  # 0: no usable answer (timeout, network error, redirect, unsafe URL, or oversized body)
    data: dict[str, Any]
    retry_after: float | None = None

    @property
    def error(self) -> str:
        return str(self.data.get("error") or "")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102 -- stdlib hook override
        return None


def _build_opener() -> urllib.request.OpenerDirector:
    """Register only HTTP/HTTPS, no-redirect, and error handlers (no file/FTP/data handlers)."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        _NoRedirect(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


_opener = _build_opener()


def is_safe_url(raw: str) -> bool:
    """True only for https:// URLs or http:// URLs on loopback hosts, with no userinfo or control chars."""
    if not isinstance(raw, str) or not raw or _BAD_URL_CHARS.search(raw):
        return False
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        _ = parts.port  # validates numeric port range
    except ValueError:
        return False
    if not host or parts.username is not None or parts.password is not None:
        return False
    scheme = parts.scheme.lower()
    return scheme == "https" or (scheme == "http" and host.lower() in _LOCAL_HOSTS)


def _json(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8")) if raw.strip() else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _call(method: str, base_url: str, path: str, *, timeout: float, token: str | None = None,
          body: dict[str, Any] | None = None) -> Answer:
    # Enforce scheme/host here as the last trusted decision point before any bytes leave.
    if not is_safe_url(base_url) or not path.startswith("/") or _BAD_URL_CHARS.search(path):
        return Answer(0, {})
    target = base_url.rstrip("/") + path
    if not is_safe_url(target):
        return Answer(0, {})
    headers = {"User-Agent": f"symphony-forge/{__version__}", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(target, data=data, headers=headers, method=method)
    try:
        with _opener.open(request, timeout=timeout) as response:
            raw = response.read(ANSWER_LIMIT + 1)
            return Answer(0, {}) if len(raw) > ANSWER_LIMIT else Answer(response.status, _json(raw))
    except urllib.error.HTTPError as error:
        try:
            if 300 <= error.code < 400:
                return Answer(0, {})
            try:
                wait = float((error.headers.get("Retry-After") if error.headers else "") or "")
            except ValueError:
                wait = None
            try:
                raw = error.read(ANSWER_LIMIT + 1)
            except (OSError, http.client.HTTPException):
                return Answer(0, {})
            if len(raw) > ANSWER_LIMIT:
                return Answer(0, {})
            return Answer(error.code, _json(raw), wait)
        finally:
            error.close()
    except Exception:  # timeouts, refused connections, TLS and protocol errors alike
        return Answer(0, {})


def start_device(base_url: str, body: dict[str, Any]) -> Answer:
    return _call("POST", base_url, "/api/forge/device", body=body, timeout=10)


def poll_device(base_url: str, device_code: str) -> Answer:
    return _call("POST", base_url, "/api/forge/device/token", body={"device_code": device_code}, timeout=10)


def repos(base_url: str, token: str) -> Answer:
    return _call("GET", base_url, "/api/forge/repos", token=token, timeout=5)


def send_events(base_url: str, token: str, body: dict[str, Any]) -> Answer:
    return _call("POST", base_url, "/api/forge/events", token=token, body=body, timeout=5)


def revoke(base_url: str, token: str) -> Answer:
    return _call("DELETE", base_url, "/api/forge/token", token=token, timeout=3)
