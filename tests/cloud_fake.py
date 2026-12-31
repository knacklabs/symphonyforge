"""A small Symphony Cloud for tests: the five routes Forge calls, on 127.0.0.1, scripted per test.

It records every request (method, path, headers, parsed body) so a test can read exactly what left.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from conftest import ROOT, Repo

FORGE_CLOUD = ("import sys; sys.path.insert(0, {src!r}); from forge.cloud import main; "
               "sys.exit(main())").format(src=str(ROOT / "src"))
# What an agent's shell carries. forge-cloud refuses when one is set, and the suite sets one itself.
AGENT_MARKS = ("CLAUDECODE", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "FORGE_WORKER", "FORGE_RUNNER")
RECORD = """
import json, sys
sys.path.insert(0, {src!r})
from pathlib import Path
from forge.workflows import event_log

for event in json.loads(sys.stdin.read()):
    if event["event"] == "progress":  # live progress has its own recorder
        event_log.record_progress(Path.cwd(), event["item"], event["run_id"], **event["fields"])
    else:
        event_log.append(Path.cwd(), event)
""".format(src=str(ROOT / "src"))


def refused_field(body: dict[str, Any]) -> str | None:
    """The git field Cloud answers 400 to: present, and not a name or an address it accepts."""
    if "git_name" in body:
        name = body["git_name"]
        if (not isinstance(name, str) or name != name.strip() or not 1 <= len(name) <= 100
                or re.search("[\u202a-\u202e\u2066-\u2069]", name)
                or any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in name)):
            return "git_name"
    if "git_email" in body:
        email = body["git_email"]
        if (not isinstance(email, str) or not 3 <= len(email) <= 254
                or not re.fullmatch(r"[!-;=?A-~]+@[!-;=?A-~]+", email)):
            return "git_email"
    return None


class FakeCloud:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.names: list[str] = []          # the owner/name repositories this user reports for
        self.approve_after: int | None = 1  # polls before approval; None never approves
        self.deny = False
        self.expires_in = 600
        self.login = "ravi"
        self.tokens: dict[str, str] = {}    # token -> token id, in the order issued
        self.revoked: set[str] = set()
        self.polls = 0
        self.script: dict[str, list[dict[str, Any]]] = {}  # route -> answers to give first, in order
        self.events: list[dict[str, Any]] = []             # every event of an accepted batch
        self.port = 0
        self.server: ThreadingHTTPServer | None = None
        self.start()
        self.url = f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        """Listen, on the same port as before when this Cloud was stopped."""
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), self._handler())
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        """Cloud is down: the port refuses connections until start()."""
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def answer(self, route: str, *answers: dict[str, Any]) -> None:
        """Script a route's next answers: status, body, headers, sleep, or drop (no answer at all)."""
        self.script.setdefault(route, []).extend(answers)

    def seen(self, method: str, path: str) -> list[dict[str, Any]]:
        return [request for request in self.requests if (request["method"], request["path"]) == (method, path)]

    def repo_id(self, name: str) -> int:
        return 1000 + zlib.crc32(name.encode()) % 100_000  # the same id however the list changes

    def _handler(fake):  # noqa: N805 (the handler class closes over this fake)
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _send(self, status: int, body: Any = None, headers: dict[str, str] | None = None) -> None:
                raw = b"" if body is None else json.dumps(body).encode()
                self.send_response(status)
                for key, value in {"Content-Type": "application/json", **(headers or {})}.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw) if raw else None
                except ValueError:
                    body = raw.decode("utf-8", "replace")
                fake.requests.append({"method": self.command, "path": self.path, "body": body,
                                      "at": time.monotonic(),
                                      "headers": {key.lower(): value for key, value in self.headers.items()}})
                route = f"{self.command} {self.path}"
                if fake.script.get(route):
                    scripted = fake.script[route].pop(0)
                    time.sleep(scripted.get("sleep", 0))
                    if scripted.get("drop"):
                        self.connection.close()
                        return
                    if "status" in scripted:
                        self._send(scripted["status"], scripted.get("body"), scripted.get("headers"))
                        return
                bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
                known = bearer in fake.tokens and bearer not in fake.revoked
                if route == "POST /api/forge/device" and (field := refused_field(body or {})):
                    self._send(400, {"error": "bad_request", "message": field})
                elif route == "POST /api/forge/device":
                    self._send(200, {
                        "device_code": "d" * 43, "user_code": "BCDF-GHJK", "confirm_code": "QRST",
                        "verification_uri": f"{fake.url}/connect",
                        "verification_uri_complete": f"{fake.url}/connect?code=BCDF-GHJK",
                        "expires_in": fake.expires_in, "interval": 0.2})
                elif route == "POST /api/forge/device/token":
                    fake.polls += 1
                    if fake.deny:
                        self._send(400, {"error": "access_denied"})
                    elif fake.approve_after is None or fake.polls < fake.approve_after:
                        self._send(400, {"error": "authorization_pending"})
                    else:
                        token = "sfc_" + f"{len(fake.tokens)}".rjust(43, "A")
                        fake.tokens[token] = str(uuid.uuid4())
                        self._send(200, {"token": token, "token_id": fake.tokens[token], "login": fake.login,
                                         "device_name": (body or {}).get("device_name", "machine"),
                                         "expires_at": "2027-12-30T09:00:00+00:00"})
                elif not known and route.split()[1] in ("/api/forge/repos", "/api/forge/events", "/api/forge/token"):
                    self._send(401, {"error": "invalid_token"})
                elif route == "GET /api/forge/repos":
                    token_id = fake.tokens[bearer]
                    self._send(200, {"login": fake.login, "refresh_after": 3600, "repos": [
                        {"id": fake.repo_id(name),
                         "name_hash": hashlib.sha256(f"{token_id}:{name.lower()}".encode()).hexdigest()}
                        for name in fake.names]})
                elif route == "POST /api/forge/events":
                    allowed = {fake.repo_id(name) for name in fake.names}
                    if not isinstance(body, dict) or body.get("repo_id") not in allowed:
                        self._send(403, {"error": "repo_not_allowed"})
                    else:
                        fake.events.extend(body["events"])
                        self._send(200, {"accepted": len(body["events"]), "ignored": 0})
                elif route == "DELETE /api/forge/token":
                    fake.revoked.add(bearer)
                    self._send(204)
                else:
                    self._send(200, {"reached": self.path})

            do_GET = do_POST = do_DELETE = _serve

        return Handler


@pytest.fixture
def cloud():
    fake = FakeCloud()
    yield fake
    fake.stop()


def forge_cloud(repo: Repo, *args: str, cwd: Path | None = None, timeout: float = 60,
                env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run the real forge-cloud command, as a person does in their own terminal unless env says otherwise."""
    if env is None:
        env = {name: value for name, value in os.environ.items() if name not in AGENT_MARKS}
    return subprocess.run([sys.executable, "-c", FORGE_CLOUD, *args], cwd=cwd or repo.path, env=env,
                          capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL,
                          timeout=timeout)


def github_origin(repo: Repo, name: str = "acme/shop") -> None:
    """Name origin as a github.com repository while its fetches and pushes stay on this machine."""
    local = repo.git("remote", "get-url", "origin")
    repo.git("remote", "set-url", "origin", f"https://github.com/{name}.git")
    repo.git("config", f"url.{local}.insteadOf", f"https://github.com/{name}.git")


def connect(repo: Repo, fake: FakeCloud, *names: str) -> subprocess.CompletedProcess[str]:
    fake.names = list(names)
    done = forge_cloud(repo, "connect", "--url", fake.url)
    assert done.returncode == 0, done.stdout + done.stderr
    return done


def record(repo: Repo, *events: dict[str, Any], env: dict[str, str] | None = None,
           cwd: Path | None = None) -> None:
    """Record local events through Forge's own event log, the path every command uses."""
    done = subprocess.run([sys.executable, "-c", RECORD], cwd=cwd or repo.path, input=json.dumps(events),
                          capture_output=True, text=True, encoding="utf-8", timeout=60, env=env)
    assert done.returncode == 0, done.stderr


def cloud_files(repo: Repo) -> list[str]:
    return sorted(path.name for path in (repo.path / ".git" / "forge").glob("cloud-*"))
