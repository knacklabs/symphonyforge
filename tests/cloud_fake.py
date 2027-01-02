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
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from conftest import ROOT, Repo

FORGE_CLOUD = (
    "import sys; sys.path.insert(0, {src!r}); from forge.cloud import main; sys.exit(main())"
).format(src=str(ROOT / "src"))
AGENT_MARKS = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_THREAD_ID",
    "CODEX_SANDBOX",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_AGENT",
    "FORGE_WORKER",
    "FORGE_RUNNER",
    "FORGE_BOX_GUEST",
)
RECORD = """
import json, sys
sys.path.insert(0, {src!r})
from pathlib import Path
from forge.workflows import event_log

for event in json.loads(sys.stdin.read()):
    event_log.append(Path.cwd(), event)
""".format(src=str(ROOT / "src"))


def refused_field(body: dict[str, Any]) -> str | None:
    """The git field Cloud answers 400 to: present, and not a name or address it accepts."""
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
        self.names: list[str] = []
        self.approve_after: int | None = 1
        self.deny = False
        self.expire = False
        self.expires_in = 600
        self.interval = 0.05
        self.login = "ravi"
        self.tokens: dict[str, str] = {}
        self.revoked: set[str] = set()
        self.polls = 0
        self.script: dict[str, list[dict[str, Any]]] = {}
        self.events: list[dict[str, Any]] = []
        self.verification_url: str | None = None
        self.user_code = "BCDF-GHJK"
        self.on_poll: Callable[[int], None] | None = None
        self.port = 0
        self.server: ThreadingHTTPServer | None = None
        self.start()
        self.url = f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), self._handler())
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def answer(self, route: str, *answers: dict[str, Any]) -> None:
        self.script.setdefault(route, []).extend(answers)

    def seen(self, method: str, path: str) -> list[dict[str, Any]]:
        return [request for request in self.requests if (request["method"], request["path"]) == (method, path)]

    def repo_id(self, name: str) -> int:
        return 1000 + zlib.crc32(name.encode()) % 100_000

    def _handler(fake):  # noqa: N805 -- handler class closes over FakeCloud instance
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
                fake.requests.append({
                    "method": self.command,
                    "path": self.path,
                    "body": body,
                    "at": time.monotonic(),
                    "headers": {key.lower(): value for key, value in self.headers.items()},
                })
                route = f"{self.command} {self.path}"
                if fake.script.get(route):
                    scripted = fake.script[route].pop(0)
                    time.sleep(scripted.get("sleep", 0))
                    if scripted.get("drop"):
                        self.connection.close()
                        return
                    if scripted.get("truncated_error"):
                        status = scripted.get("status", 502)
                        self.wfile.write(
                            f"HTTP/1.1 {status} Bad Gateway\r\n"
                            "Transfer-Encoding: chunked\r\n"
                            "Content-Type: application/json\r\n\r\n"
                            "10\r\nabc".encode("ascii")
                        )
                        self.wfile.flush()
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
                        "device_code": "d" * 43,
                        "user_code": fake.user_code,
                        "verification_url": fake.verification_url or f"{fake.url}/connect?code={fake.user_code}",
                        "expires_in": fake.expires_in,
                        "interval": fake.interval,
                    })
                elif route == "POST /api/forge/device/token":
                    fake.polls += 1
                    if fake.on_poll is not None:
                        fake.on_poll(fake.polls)
                    if fake.deny:
                        self._send(200, {"status": "denied"})
                    elif fake.expire:
                        self._send(200, {"status": "expired"})
                    elif fake.approve_after is None or fake.polls < fake.approve_after:
                        self._send(200, {"status": "pending"})
                    else:
                        token = "sfc_" + f"{len(fake.tokens)}".rjust(43, "A")
                        fake.tokens[token] = str(uuid.uuid4())
                        self._send(200, {
                            "status": "approved",
                            "token": token,
                            "token_id": fake.tokens[token],
                            "github_login": fake.login,
                            "expires_at": "2027-12-30T09:00:00+00:00",
                        })
                elif not known and route.split()[1] in ("/api/forge/repos", "/api/forge/events", "/api/forge/token"):
                    self._send(401, {"error": "invalid_token"})
                elif route == "GET /api/forge/repos":
                    token_id = fake.tokens[bearer]
                    self._send(200, {
                        "refresh_after": 3600,
                        "repos": [
                            {
                                "id": fake.repo_id(name),
                                "name_hash": hashlib.sha256(
                                    f"forge-repo:{token_id}:{name.lower()}".encode("utf-8")
                                ).hexdigest(),
                            }
                            for name in fake.names
                        ],
                    })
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


def person_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if name not in AGENT_MARKS}
    if extra:
        env.update(extra)
    return env


def forge_cloud(repo: Repo, *args: str, cwd: Path | None = None, timeout: float = 60,
                env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run forge-cloud with non-TTY pipes."""
    return subprocess.run(
        [sys.executable, "-c", FORGE_CLOUD, *args],
        cwd=cwd or repo.path,
        env=person_env() if env is None else env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        stdin=subprocess.DEVNULL,
        timeout=timeout,
    )


def forge_cloud_pty(repo: Repo, *args: str, inputs: bytes = b"\n", cwd: Path | None = None,
                    timeout: float = 60, env: dict[str, str] | None = None,
                    chunks: list[bytes] | None = None,
                    respond: Callable[[str], bytes | None] | None = None) -> tuple[int, str, str]:
    """Run forge-cloud with both stdin and stdout attached to a real POSIX PTY.

    When respond is provided, it is called whenever new output arrives and may return bytes to
    write to the PTY (return None once done responding). Always kills and reaps the child before
    closing PTY file descriptors on timeout or error."""
    import pty

    run_env = person_env() if env is None else env
    master_fd, slave_fd = pty.openpty()
    out_chunks = [] if chunks is None else chunks
    done_reading = threading.Event()
    write_lock = threading.Lock()

    def _drain() -> None:
        try:
            while True:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                out_chunks.append(chunk)
                if respond is not None:
                    text = b"".join(out_chunks).decode("utf-8", "replace").replace("\r\n", "\n")
                    reply = respond(text)
                    if reply is not None:
                        with write_lock:
                            try:
                                os.write(master_fd, reply)
                            except OSError:
                                break
        finally:
            done_reading.set()

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    proc: subprocess.Popen[bytes] | None = None
    stderr_bytes: bytes | None = b""
    try:
        if respond is None and inputs:
            os.write(master_fd, inputs)
        proc = subprocess.Popen(
            [sys.executable, "-c", FORGE_CLOUD, *args],
            cwd=cwd or repo.path,
            env=run_env,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=subprocess.PIPE,
            text=False,
        )
        os.close(slave_fd)
        slave_fd = -1
        try:
            _, stderr_bytes = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
        done_reading.wait(timeout=2)
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        if slave_fd >= 0:
            os.close(slave_fd)
        os.close(master_fd)
    stdout_text = b"".join(out_chunks).decode("utf-8", "replace").replace("\r\n", "\n")
    stderr_text = (stderr_bytes or b"").decode("utf-8", "replace")
    return proc.returncode, stdout_text, stderr_text


def github_origin(repo: Repo, name: str = "acme/shop") -> None:
    local = repo.git("remote", "get-url", "origin")
    repo.git("remote", "set-url", "origin", f"https://github.com/{name}.git")
    repo.git("config", f"url.{local}.insteadOf", f"https://github.com/{name}.git")


def record(repo: Repo, *events: dict[str, Any], env: dict[str, str] | None = None,
           cwd: Path | None = None) -> None:
    done = subprocess.run(
        [sys.executable, "-c", RECORD],
        cwd=cwd or repo.path,
        input=json.dumps(events),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        env=env,
    )
    assert done.returncode == 0, done.stderr


def cloud_files(repo: Repo) -> list[str]:
    return sorted(path.name for path in (repo.path / ".git" / "forge").glob("cloud-*"))
