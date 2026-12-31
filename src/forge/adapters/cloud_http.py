"""The five HTTPS calls Forge makes to Symphony Cloud, through the standard library.

Every call has a timeout, follows no redirect (so the token never travels to another host), reads a
bounded answer, and reports failure as status 0 instead of raising.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, NamedTuple

from forge import __version__

ANSWER_LIMIT = 1024 * 1024


class Answer(NamedTuple):
    status: int  # 0: no usable answer (timeout, network error, redirect, or an oversized body)
    data: dict[str, Any]
    retry_after: float | None = None

    @property
    def error(self) -> str:
        return str(self.data.get("error") or "")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _json(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8")) if raw.strip() else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _call(method: str, base_url: str, path: str, *, timeout: float, token: str | None = None,
          body: dict[str, Any] | None = None) -> Answer:
    headers = {"User-Agent": f"symphony-forge/{__version__}", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(base_url + path, data=data, headers=headers, method=method)
    try:
        with _opener.open(request, timeout=timeout) as response:
            raw = response.read(ANSWER_LIMIT + 1)
            return Answer(0, {}) if len(raw) > ANSWER_LIMIT else Answer(response.status, _json(raw))
    except urllib.error.HTTPError as error:
        if 300 <= error.code < 400:
            return Answer(0, {})
        try:
            wait = float(error.headers.get("Retry-After") or "")
        except ValueError:
            wait = None
        try:
            raw = error.read(ANSWER_LIMIT + 1)
        except OSError:
            raw = b""
        return Answer(error.code, _json(raw[:ANSWER_LIMIT]), wait)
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
