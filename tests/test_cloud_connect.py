"""forge-cloud: interactive person-only connect, protocol hardening, projection, status, disconnect.

Every test runs real forge-cloud commands against a local FakeCloud on 127.0.0.1.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shlex
import socket
import stat
import subprocess
import sys
import time

import pytest

from cloud_fake import (  # noqa: F401 -- pytest fixture cloud imported for test parameters
    AGENT_MARKS,
    FORGE_CLOUD,
    cloud,
    cloud_files,
    forge_cloud,
    forge_cloud_pty,
    github_origin,
    person_env,
    record,
)
from conftest import ROOT
from test_close import env  # noqa: F401 -- pytest fixture imported for repo setup

STORY = "FORGE-CLOUD-1"
pytestmark = pytest.mark.platform
EVENT = {
    "id": "6f1c0c6e-0000-4000-8000-000000000001",
    "item": "tidy-readme",
    "event": "work phase",
    "at": "2026-12-30T09:00:00+00:00",
    "round": 1,
    "phase": "building",
}


def _py(code: str, **kwargs) -> str:
    """Run a short Python snippet against this checkout's src/ without importing forge in tests."""
    script = f"import json, sys\nsys.path.insert(0, {str(ROOT / 'src')!r})\n{code}"
    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, encoding="utf-8", timeout=30, **kwargs,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def _assert_owner_only(path, *, check_parent: bool = False) -> None:
    """Verify effective owner-only permissions on disk on POSIX and Windows without mocking."""
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        if check_parent:
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        return
    # Verify real Windows NTFS ACL via System32 icacls and slack_platform.private().
    _py(
        "import stat\n"
        "from pathlib import Path\n"
        "from forge.state import slack_platform\n"
        f"p = Path({str(path)!r})\n"
        "slack_platform.private(p, p.stat(), stat.S_IFREG, 0o600)\n"
        + ("slack_platform.private(p.parent, p.parent.stat(), stat.S_IFDIR, 0o700)\n" if check_parent else "")
    )
    icacls = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "icacls.exe")
    out = subprocess.run([icacls, str(path)], capture_output=True, text=True, check=True).stdout
    for forbidden in ("Everyone", "BUILTIN\\Users", "Authenticated Users"):
        assert forbidden.lower() not in out.lower(), out


def _config(tmp_path):
    return tmp_path / "config" / "forge"


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _host_confirm(url: str) -> bytes:
    hostport = url.removeprefix("http://").removeprefix("https://").rstrip("/")
    return f"{hostport}\n".encode()


def _connect_pty(repo, fake, *names: str, extra_args: tuple[str, ...] = (),
                 chunks: list[bytes] | None = None,
                 confirm: bytes | None = None,
                 respond=None):
    fake.names = list(names)
    inputs = (_host_confirm(fake.url) if confirm is None else confirm) + b"\n"
    code, stdout, stderr = forge_cloud_pty(
        repo, "connect", "--url", fake.url, *extra_args,
        inputs=inputs, chunks=chunks, respond=respond,
    )
    assert code == 0, stdout + stderr
    return stdout, stderr


def test_1_non_tty_and_agent_env_markers_refused_without_requests(repo, cloud, tmp_path):
    github_origin(repo)
    # Non-TTY invocation (redirected stdin/stdout) must be refused with 0 HTTP requests.
    refused = forge_cloud(repo, "connect", "--url", cloud.url)
    assert refused.returncode == 1
    assert "interactive terminal" in refused.stderr
    assert cloud.requests == []
    assert not (_config(tmp_path) / "cloud.json").exists()

    if os.name != "posix":
        return
    # Even on a real PTY, presence of ANY agent marker (including empty string "") refuses connect.
    for mark in AGENT_MARKS:
        code, stdout, stderr = forge_cloud_pty(
            repo, "connect", "--url", cloud.url, inputs=b"", env=person_env({mark: ""}),
        )
        assert code == 1, mark
        assert stdout == ""
        assert "interactive terminal" in stderr, mark
    assert cloud.requests == []
    assert not (_config(tmp_path) / "cloud.json").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY test")
def test_2_interactive_pty_consent_cancel_approval_and_no_git_identity(repo, cloud, tmp_path, monkeypatch):
    github_origin(repo)
    opened = tmp_path / "browser-opened"
    monkeypatch.setenv(
        "BROWSER",
        f"{shlex.quote(sys.executable)} -c " + shlex.quote(f"open({str(opened)!r}, 'w')") + " %s",
    )

    # Cancelling or typing a negative/non-empty response at the consent prompt sends 0 HTTP requests.
    hostport = f"127.0.0.1:{cloud.port}"
    for reply in (b"\x04", b"no\n", b"cancel\n"):
        code, stdout, stderr = forge_cloud_pty(
            repo, "connect", "--url", cloud.url, inputs=f"{hostport}\n".encode() + reply,
        )
        assert code == 1, reply
        assert f"Warning: this connects to {hostport}, not symphony.knacklabs.ai." in stdout
        assert "Forge's Cloud connector never sends code, prompts, plan text, findings, questions, or file paths." in stdout
        assert "Git name: Forge Test" in stdout
        assert "Git email: forge-test@example.com" in stdout
        assert "Connection cancelled. Nothing changed." in stderr, reply
        assert cloud.requests == [], reply
        assert not (_config(tmp_path) / "cloud.json").exists(), reply

    # Step-by-step interactive confirmation: verify exact disclosed machine name and git identity
    # BEFORE sending Enter, and verify verification_url + user_code appear BEFORE polling approves.
    cloud.approve_after = 3
    live_chunks: list[bytes] = []
    disclosed: dict[str, str] = {}
    sent_host = False
    sent_enter = False
    saw_destination_before_approval = False

    def _drive(text: str) -> bytes | None:
        nonlocal sent_host, sent_enter
        if not sent_host and f"Type {hostport} to go on:" in text:
            assert cloud.requests == []
            sent_host = True
            return f"{hostport}\n".encode()
        if not sent_enter and "Press Enter to continue, or Ctrl-C to cancel:" in text:
            assert cloud.requests == []
            m_name = re.search(r"^Machine name: (.+)$", text, re.M)
            m_git_name = re.search(r"^Git name: (.+)$", text, re.M)
            m_git_email = re.search(r"^Git email: (.+)$", text, re.M)
            assert m_name and m_git_name and m_git_email, text
            disclosed["device_name"] = m_name.group(1)
            disclosed["git_name"] = m_git_name.group(1)
            disclosed["git_email"] = m_git_email.group(1)
            sent_enter = True
            return b"\n"
        return None

    def _check_before_poll(poll_no: int) -> None:
        nonlocal saw_destination_before_approval
        if poll_no == 1:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                text = b"".join(live_chunks).decode("utf-8", "replace")
                if f"{cloud.url}/connect?code={cloud.user_code}" in text and f"User code: {cloud.user_code}" in text:
                    saw_destination_before_approval = True
                    return
                time.sleep(0.01)

    cloud.on_poll = _check_before_poll
    stdout, _ = _connect_pty(repo, cloud, "acme/shop", "acme/billing", chunks=live_chunks, respond=_drive)
    cloud.on_poll = None
    assert saw_destination_before_approval, "verification_url and user_code must be printed before approval"
    assert sent_host and sent_enter

    token_file = _config(tmp_path) / "cloud.json"
    token = json.loads(token_file.read_text("utf-8"))
    assert token["token"] in cloud.tokens and token["token_id"] == cloud.tokens[token["token"]]
    assert token["base_url"] == cloud.url and token["github_login"] == "ravi" and token["version"] == 1
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(token_file.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE((token_file.parent / "cloud-repos.json").stat().st_mode) == 0o600

    assert f"{cloud.url}/connect?code={cloud.user_code}" in stdout
    assert f"User code: {cloud.user_code}" in stdout
    assert "Connected as @ravi. 2 repositories of yours report to Symphony Cloud." in stdout
    assert "This repository reports as acme/shop." in stdout
    assert not opened.exists(), "non-default local URL must not auto-open a browser"
    assert len(cloud.seen("POST", "/api/forge/device/token")) == 3

    asked = cloud.seen("POST", "/api/forge/device")[0]
    assert set(asked["body"]) == {"device_name", "os", "forge_version", "git_name", "git_email"}
    assert asked["body"]["device_name"] == disclosed["device_name"]
    assert asked["body"]["git_name"] == disclosed["git_name"]
    assert asked["body"]["git_email"] == disclosed["git_email"]

    # Rejecting a negative response when already connected leaves the existing token file intact.
    before_cancel = token_file.read_bytes()
    reqs_before = len(cloud.requests)
    code, _, stderr = forge_cloud_pty(
        repo, "connect", "--url", cloud.url, inputs=f"{hostport}\nno\n".encode(),
    )
    assert code == 1
    assert "Connection cancelled. Nothing changed." in stderr
    assert len(cloud.requests) == reqs_before
    assert token_file.read_bytes() == before_cancel

    # --no-git-identity omits git_name and git_email; reconnecting revokes previous token.
    cloud.polls, cloud.login = 0, "ravi_acme"
    stdout2, _ = _connect_pty(repo, cloud, "acme/shop", extra_args=("--no-git-identity",))
    assert "Git identity: (omitted)" in stdout2
    asked2 = cloud.seen("POST", "/api/forge/device")[1]
    assert "git_name" not in asked2["body"] and "git_email" not in asked2["body"]
    assert "Connected as @ravi_acme." in stdout2
    assert cloud.revoked == {token["token"]}


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY test")
@pytest.mark.parametrize(
    "case",
    ["denied", "expired", "unexpected_status", "repos_401", "down", "busy", "unsafe_js", "unsafe_http", "unsafe_user_code"],
)
def test_3_connect_refusals_preserve_existing_connection(repo, cloud, tmp_path, case, monkeypatch):
    github_origin(repo)
    opened = tmp_path / "browser-opened"
    monkeypatch.setenv(
        "BROWSER",
        f"{shlex.quote(sys.executable)} -c " + shlex.quote(f"open({str(opened)!r}, 'w')") + " %s",
    )
    # Establish an existing valid connection first for cases that must preserve it.
    preserve = case in ("denied", "expired", "unexpected_status", "repos_401", "unsafe_user_code")
    existing_token = None
    existing_spool = None
    if preserve:
        cloud.login = "alice"
        _connect_pty(repo, cloud, "acme/shop")
        alice_data = json.loads((_config(tmp_path) / "cloud.json").read_text("utf-8"))
        existing_token = alice_data["token"]
        origin_digest = hashlib.sha256(b"https://github.com/acme/shop.git").hexdigest()
        existing_spool = repo.path / ".git" / "forge" / f"cloud-spool-{alice_data['token_id']}-{origin_digest[:8]}.jsonl"
        existing_spool.write_text('{"keep":"alice"}\n', encoding="utf-8")
        cloud.polls = 0

    url = cloud.url
    if case == "denied":
        cloud.deny = True
        expected = "The request was cancelled in the browser."
    elif case == "expired":
        cloud.expire = True
        expected = "The request was not approved within 10 minutes."
    elif case == "unexpected_status":
        cloud.answer(
            "POST /api/forge/device/token",
            {
                "status": 200,
                "body": {
                    "status": "unexpected",
                    "token": "sfc_" + "Z" * 43,
                    "token_id": "99999999-9999-4999-8999-999999999999",
                    "github_login": "mallory",
                },
            },
        )
        expected = f"Symphony Cloud did not answer at {url}."
    elif case == "repos_401":
        cloud.answer("GET /api/forge/repos", {"status": 401, "body": {"error": "invalid_token"}})
        expected = "Symphony Cloud rejected the new connection token."
    elif case == "busy":
        cloud.answer(
            "POST /api/forge/device",
            {"status": 429, "body": {"error": "rate_limited"}, "headers": {"Retry-After": "120"}},
        )
        expected = "Too many connect requests came from this network. Try again in about 2 minutes."
    elif case == "unsafe_js":
        cloud.verification_url = "javascript:alert(1)"
        expected = "Symphony Cloud returned an unsafe approval URL. Nothing changed."
    elif case == "unsafe_http":
        cloud.verification_url = "http://evil.example/connect"
        expected = "Symphony Cloud returned an unsafe approval URL. Nothing changed."
    elif case == "unsafe_user_code":
        cloud.verification_url = f"{cloud.url}/connect"
        expected = "Symphony Cloud returned an unsafe user code. Nothing changed."
        for bad_code in ("BCDF\nFAKE", "\x1b[31mFAKE\x1b[0m", "BCDF evil", "A" * 65, "BCDF\u202eGHJK"):
            cloud.user_code = bad_code
            code, stdout, stderr = forge_cloud_pty(repo, "connect", "--url", url, inputs=_host_confirm(url) + b"\n")
            assert code == 1, repr(bad_code)
            assert expected in stderr, repr(bad_code)
            assert "User code:" not in stdout and "\x1b" not in stdout and "FAKE" not in stdout, repr(bad_code)
            assert not opened.exists()
        st = forge_cloud(repo, "status")
        assert st.returncode == 0 and "@alice" in st.stdout
        assert existing_token not in cloud.revoked
        assert existing_spool is not None and existing_spool.read_text("utf-8") == '{"keep":"alice"}\n'
        return
    else:
        url = f"http://127.0.0.1:{_closed_port()}"
        expected = f"Symphony Cloud did not answer at {url}."

    code, _, stderr = forge_cloud_pty(repo, "connect", "--url", url, inputs=_host_confirm(url) + b"\n")
    assert code == 1
    assert expected in stderr
    assert not opened.exists()
    if preserve:
        st = forge_cloud(repo, "status")
        assert st.returncode == 0 and "@alice" in st.stdout
        assert existing_token not in cloud.revoked
        assert existing_spool is not None and existing_spool.read_text("utf-8") == '{"keep":"alice"}\n'
    else:
        assert not (_config(tmp_path) / "cloud.json").exists()


def test_4_url_validation_foreign_host_and_http_call_guards(repo, cloud):
    # Path, query, fragment, userinfo, non-https non-local, and ftp URLs are rejected on all OSes.
    for bad in (
        "http://example.com",
        "http://localhost.evil.com",
        "http://localhost@evil.com",
        "https://symphony.knacklabs.ai/extra/path",
        "https://symphony.knacklabs.ai?next=1",
        "https://symphony.knacklabs.ai#frag",
        "ftp://localhost",
    ):
        res = forge_cloud(repo, "connect", "--url", bad)
        assert res.returncode == 1, bad
        assert "must be an https:// origin" in res.stderr, bad

    # Non-default hosts (including loopback with non-default port) require typed confirmation.
    if os.name == "posix":
        for target, warning_host, wrong in (
            ("https://example.com", "example.com", "wrong.example\n"),
            ("https://symphony.knacklabs.ai:8443", "symphony.knacklabs.ai:8443", "symphony.knacklabs.ai\n"),
            (cloud.url, f"127.0.0.1:{cloud.port}", "127.0.0.1\n"),
        ):
            code, stdout, stderr = forge_cloud_pty(repo, "connect", "--url", target, inputs=wrong.encode())
            assert code == 1
            assert f"Warning: this connects to {warning_host}, not symphony.knacklabs.ai." in stdout
            assert "did not match" in stderr

    # cloud_http._call() refuses cleartext non-loopback HTTP, file://, and oversized error bodies.
    cloud.answer("GET /api/forge/repos", {"status": 500, "body": {"blob": "x" * (1024 * 1024 + 64)}})
    out = _py(
        "from forge.adapters import cloud_http\n"
        f"r1 = cloud_http.repos('http://example.com', 'sfc_secret')\n"
        f"r2 = cloud_http.send_events('file:///etc/passwd', 'sfc_secret', {{'v': 1}})\n"
        f"r3 = cloud_http.repos({cloud.url!r}, 'sfc_secret')\n"
        "handlers = [type(h).__name__ for h in cloud_http._opener.handlers]\n"
        "print(json.dumps({'r1': r1.status, 'r2': r2.status, 'r3': r3.status, 'handlers': handlers}))\n"
    )
    info = json.loads(out)
    assert info["r1"] == 0 and info["r2"] == 0 and info["r3"] == 0
    assert "FileHandler" not in info["handlers"] and "FTPHandler" not in info["handlers"]


def test_5_keyed_item_hashes_allow_list_origin_switch_and_disconnect_cache(tmp_path):
    out = _py(
        "import os, stat\n"
        "from pathlib import Path\n"
        "from forge.state import cloud_spool\n"
        f"tmp = Path({str(tmp_path)!r})\n"
        "cfg = tmp / 'cfg' / 'forge'\n"
        "os.environ['XDG_CONFIG_HOME'] = str(tmp / 'cfg')\n"
        "os.environ['APPDATA'] = str(tmp / 'cfg')\n"
        "tid = '11111111-1111-4111-8111-111111111111'\n"
        "h1 = cloud_spool.item_hash('fix-billing-bug', key=tid)\n"
        "h2 = cloud_spool.item_hash('fix-billing-bug', key='22222222-2222-4222-8222-222222222222')\n"
        "review_event = {'id': '6f1c0c6e-0000-4000-8000-000000000010', 'item': 'fix-billing-bug', "
        "'event': 'review result', 'at': '2027-01-01T10:00:00+00:00', 'review_round': 1, "
        "'outcome': 'blocked', 'findings': [{'title': 'Secret bug in private/secret.py', 'file': 'private/secret.py'}]}\n"
        "run_bad_path = {'id': '6f1c0c6e-0000-4000-8000-000000000011', 'item': 'fix-billing-bug', "
        "'event': 'run start', 'at': '2027-01-01T10:00:01+00:00', 'kind': 'worker', "
        "'family': 'codex', 'model': 'private/secret.py', 'effort': 'ultra secret effort'}\n"
        "run_bad_gguf = {**run_bad_path, 'id': '6f1c0c6e-0000-4000-8000-000000000014', "
        "'model': 'meta/customer-private.gguf', 'effort': 'high'}\n"
        "run_bad_slash = {**run_bad_path, 'id': '6f1c0c6e-0000-4000-8000-000000000018', "
        "'model': 'meta/llama-acme-private', 'effort': 'high'}\n"
        "run_bad_h5 = {**run_bad_path, 'id': '6f1c0c6e-0000-4000-8000-000000000019', "
        "'model': 'gpt-acme-private.h5', 'effort': 'high'}\n"
        "run_good_models = [\n"
        "  {**run_bad_path, 'id': '6f1c0c6e-0000-4000-8000-000000000013', 'model': 'o4-mini', 'effort': 'high'},\n"
        "  {**run_bad_path, 'id': '6f1c0c6e-0000-4000-8000-000000000015', 'model': 'gpt-6.2-sol', 'effort': 'medium'},\n"
        "  {**run_bad_path, 'id': '6f1c0c6e-0000-4000-8000-000000000016', 'model': 'claude-sonnet-5-6', 'effort': 'low'},\n"
        "  {**run_bad_path, 'id': '6f1c0c6e-0000-4000-8000-000000000017', 'model': 'gemini-helium', 'effort': 'xhigh'},\n"
        "]\n"
        "oa = cloud_spool.origin_hash('https://github.com/acme/repo-a.git')\n"
        "ob = cloud_spool.origin_hash('https://github.com/acme/repo-b.git')\n"
        "bound = {'state': 'tracked', 'owner': 'acme', 'name': 'repo-a', 'origin': oa, 'token_id': tid}\n"
        "rows = cloud_spool.rows_for([review_event, run_bad_path, run_bad_gguf, run_bad_slash, run_bad_h5, *run_good_models], bound)\n"
        "bad_wait = {'id': '6f1c0c6e-0000-4000-8000-000000000012', 'type': 'wait', "
        "'at': '2027-01-01T10:00:02+00:00', 'item': h1, 'story': None, 'kind': 'fix', "
        "'phase': 'start', 'wait_kind': 'owner'}\n"
        "repo_dir = tmp / 'repo-forge'\n"
        "repo_dir.mkdir()\n"
        "cloud_spool.write_json_private(cloud_spool.token_file(), "
        "{'token': 'sfc_' + 'A' * 43, 'token_id': tid, 'base_url': 'https://symphony.knacklabs.ai'})\n"
        # Missing origin and missing cloud-repo.json must never queue or create spool files.
        "wrote_no_origin = cloud_spool.note(repo_dir, [review_event])\n"
        "wrote_no_binding = cloud_spool.note(repo_dir, [review_event], origin=oa)\n"
        # Untracked binding must never queue.
        "cloud_spool.write_json_private(cloud_spool.binding_file(repo_dir), {**bound, 'state': 'untracked'})\n"
        "wrote_untracked = cloud_spool.note(repo_dir, [review_event], origin=oa)\n"
        "spools_before_valid = list(repo_dir.glob('cloud-spool-*.jsonl'))\n"
        "cloud_spool.write_json_private(cloud_spool.binding_file(repo_dir), bound)\n"
        # Pre-create permissive spool file (inherited ACE on Windows, 0o644 on POSIX) and confirm note() tightens it before returning.
        "sa = cloud_spool.spool_file(repo_dir, tid, oa)\n"
        "if os.name == 'nt':\n"
        "  import subprocess as _sp\n"
        "  _ic = os.path.join(os.environ.get('SystemRoot', r'C:\\Windows'), 'System32', 'icacls.exe')\n"
        "  _sp.run([_ic, str(repo_dir), '/grant', '*S-1-1-0:(OI)(CI)R'], check=True, capture_output=True)\n"
        "  sa.write_text('', encoding='utf-8')\n"
        "else:\n"
        "  sa.write_text('', encoding='utf-8')\n"
        "  os.chmod(sa, 0o644)\n"
        "from forge.state import slack_platform\n"
        "try:\n"
        "  slack_platform.private(sa, sa.stat(), stat.S_IFREG, 0o600)\n"
        "  permissive_before = False\n"
        "except ValueError:\n"
        "  permissive_before = True\n"
        "wrote_a = cloud_spool.note(repo_dir, [review_event], origin=oa)\n"
        "wrote_origin_none_after_bind = cloud_spool.note(repo_dir, [review_event], origin=None)\n"
        # Switching origin to ob in the same process must NOT queue under repo-a's binding.
        "wrote_switched = cloud_spool.note(repo_dir, [review_event], origin=ob)\n"
        # Writing quiet sentinel (simulating disconnect in same process) must stop note() immediately.
        "cloud_spool.quiet_file().write_text('', encoding='utf-8')\n"
        "wrote_after_quiet = cloud_spool.note(repo_dir, [review_event], origin=oa)\n"
        "import json as _json\n"
        "print(_json.dumps({'h1': h1, 'h2': h2, 'rows': rows, 'bad_wait': cloud_spool.checked(bad_wait), "
        "'wrote_no_origin': wrote_no_origin, 'wrote_no_binding': wrote_no_binding, "
        "'wrote_untracked': wrote_untracked, 'spools_before_valid': len(spools_before_valid), "
        "'permissive_before': permissive_before, "
        "'wrote_a': wrote_a, 'sa': str(sa), 'wrote_origin_none_after_bind': wrote_origin_none_after_bind, "
        "'wrote_switched': wrote_switched, 'wrote_after_quiet': wrote_after_quiet}))\n"
    )
    from pathlib import Path

    info = json.loads(out)
    # Note #16: two unrelated connections produce distinct hashes for the identical fix name.
    assert info["h1"] != info["h2"] and len(info["h1"]) == 32 and len(info["h2"]) == 32
    # Note #17 + Finding #1: numeric finding count; any slash/path/extension and invalid effort dropped; real models pass.
    rows = info["rows"]
    assert rows[0]["findings"] == 1
    assert "model" not in rows[1] and "effort" not in rows[1]
    assert "model" not in rows[2] and rows[2]["effort"] == "high"
    assert "model" not in rows[3] and rows[3]["effort"] == "high"
    assert "model" not in rows[4] and rows[4]["effort"] == "high"
    assert [r["model"] for r in rows[5:]] == [
        "o4-mini", "gpt-6.2-sol", "claude-sonnet-5-6", "gemini-helium",
    ]
    dumped = json.dumps(rows)
    assert "Secret bug" not in dumped and "private/secret.py" not in dumped
    assert "customer-private.gguf" not in dumped and "llama-acme-private" not in dumped
    assert "gpt-acme-private.h5" not in dumped and "ultra secret" not in dumped
    assert info["bad_wait"] is None
    assert info["wrote_no_origin"] is False and info["wrote_no_binding"] is False
    assert info["wrote_untracked"] is False and info["spools_before_valid"] == 0
    assert info["permissive_before"] is True
    assert info["wrote_a"] is True
    assert info["wrote_origin_none_after_bind"] is False
    assert info["wrote_switched"] is False
    assert info["wrote_after_quiet"] is False
    # Finding #12: verify effective owner-only permissions on sa (reopened by note()) BEFORE deleting it.
    _assert_owner_only(Path(info["sa"]))
    # Now verify stale-spool cleanup drops sa and keeps sb, and isolates UUIDs sharing an 8-char prefix.
    cleanup = _py(
        "import json\n"
        "from pathlib import Path\n"
        "from forge.state import cloud_spool\n"
        f"repo_dir = Path({str(tmp_path)!r}) / 'repo-forge'\n"
        "tid = '11111111-1111-4111-8111-111111111111'\n"
        "ob = cloud_spool.origin_hash('https://github.com/acme/repo-b.git')\n"
        f"sa = Path({info['sa']!r})\n"
        "sb = cloud_spool.spool_file(repo_dir, tid, ob)\n"
        "sb.write_text('{\"b\":2}\\n', encoding='utf-8')\n"
        "cloud_spool.clear_stale_spools(repo_dir, keep_token_id=tid, keep_origin_digest=ob)\n"
        "sa_exists = sa.exists()\n"
        "sb_exists = sb.exists()\n"
        "u1 = '01942000-0000-7000-8000-000000000001'\n"
        "u2 = '01942000-0000-7000-8000-000000000002'\n"
        "p1 = cloud_spool.spool_file(repo_dir, u1, ob)\n"
        "p2 = cloud_spool.spool_file(repo_dir, u2, ob)\n"
        "s1 = cloud_spool.sending_file(repo_dir, u1, ob)\n"
        "s2 = cloud_spool.sending_file(repo_dir, u2, ob)\n"
        "p1.write_text('{\"acct\":1}\\n', encoding='utf-8')\n"
        "p2.write_text('{\"acct\":2}\\n', encoding='utf-8')\n"
        "s1.write_text('{\"acct\":10}\\n', encoding='utf-8')\n"
        "s2.write_text('{\"acct\":20}\\n', encoding='utf-8')\n"
        "rows_u1_any = cloud_spool.waiting_rows(repo_dir, u1)\n"
        "rows_u2_any = cloud_spool.waiting_rows(repo_dir, u2)\n"
        "rows_u2_ob = cloud_spool.waiting_rows(repo_dir, u2, ob)\n"
        "cloud_spool.clear_stale_spools(repo_dir, keep_token_id=u2, keep_origin_digest=ob)\n"
        "print(json.dumps({\n"
        "  'sa_exists': sa_exists, 'sb_exists': sb_exists,\n"
        "  'distinct_spools': p1 != p2 and s1 != s2,\n"
        "  'rows_u1_any': rows_u1_any, 'rows_u2_any': rows_u2_any, 'rows_u2_ob': rows_u2_ob,\n"
        "  'u1_exists': p1.exists() or s1.exists(), 'u2_exists': p2.exists() and s2.exists(),\n"
        "}))\n"
    )
    cleaned = json.loads(cleanup)
    assert not cleaned["sa_exists"] and cleaned["sb_exists"]
    assert cleaned["distinct_spools"] is True
    assert cleaned["rows_u1_any"] == ['{"acct":10}', '{"acct":1}']
    assert cleaned["rows_u2_any"] == ['{"acct":20}', '{"acct":2}']
    assert cleaned["rows_u2_ob"] == ['{"acct":20}', '{"acct":2}']
    assert cleaned["u1_exists"] is False and cleaned["u2_exists"] is True


def test_6_show_preview_and_token_scoped_status_health(repo, cloud, tmp_path):
    github_origin(repo)
    record(
        repo,
        EVENT,
        {**EVENT, "id": "not-a-uuid"},
        {**EVENT, "id": EVENT["id"][:-1] + "2", "event": "usage attempt", "starter": "Forge Test"},
    )
    shown = forge_cloud(repo, "show", "--preview")
    assert shown.returncode == 0, shown.stderr
    lines = shown.stdout.splitlines()
    assert lines[0] == "Preview: 3 local events scanned -> 1 rows included, 2 dropped; 0 free-text fields."
    projected = json.loads(lines[1])
    assert projected["type"] == "phase" and projected["phase"] == "building"
    assert projected["item"] != "tidy-readme"
    assert "Forge Test" not in shown.stdout
    assert cloud.requests == [] and cloud_files(repo) == []

    if os.name != "posix":
        return
    _connect_pty(repo, cloud, "acme/shop")
    tok1 = json.loads((_config(tmp_path) / "cloud.json").read_text("utf-8"))["token_id"]
    preview1 = forge_cloud(repo, "show", "--preview")
    assert preview1.returncode == 0, preview1.stderr
    row1 = json.loads(preview1.stdout.splitlines()[1])
    expected_h1 = hmac.new(tok1.encode("utf-8"), b"forge-item:tidy-readme", hashlib.sha256).hexdigest()[:32]
    assert row1["item"] == expected_h1 and row1["story"] is None
    assert row1["item"] != projected["item"]
    assert cloud.events == [] and cloud.seen("POST", "/api/forge/events") == []

    ok_status = forge_cloud(repo, "status")
    assert ok_status.returncode == 0
    assert "Connected to" in ok_status.stdout and "Delivery health: ok." in ok_status.stdout

    flush_path = repo.path / ".git" / "forge" / "cloud-flush.json"
    flush_path.write_text(
        json.dumps({
            "token_id": tok1,
            "fail_count": 3,
            "last_error": "HTTP 503",
            "last_sent_at": "2027-01-01T12:00:00+00:00",
        }),
        encoding="utf-8",
    )
    failing = forge_cloud(repo, "status")
    assert "Delivery health: failing (3 recent failures: HTTP 503)." in failing.stdout
    assert "Last sent 1 Jan 2027." in failing.stdout

    # Successful delivery on the same connection clears the failure and reports the latest send.
    flush_path.write_text(
        json.dumps({
            "token_id": tok1,
            "fail_count": 0,
            "last_error": None,
            "last_sent_at": "2027-01-02T09:00:00+00:00",
        }),
        encoding="utf-8",
    )
    recovered = forge_cloud(repo, "status")
    assert recovered.returncode == 0
    assert "Delivery health: ok." in recovered.stdout
    assert "Last sent 2 Jan 2027." in recovered.stdout
    assert "HTTP 503" not in recovered.stdout

    # Re-establish failure on tok1 so switching accounts proves isolation from prior token failures.
    flush_path.write_text(
        json.dumps({
            "token_id": tok1,
            "fail_count": 3,
            "last_error": "HTTP 503",
            "last_sent_at": "2027-01-01T12:00:00+00:00",
        }),
        encoding="utf-8",
    )

    # Switching accounts must not inherit the previous token_id's delivery failure, and re-keys preview hashes.
    cloud.polls, cloud.login = 0, "bob"
    _connect_pty(repo, cloud, "acme/shop")
    tok2 = json.loads((_config(tmp_path) / "cloud.json").read_text("utf-8"))["token_id"]
    preview2 = forge_cloud(repo, "show", "--preview")
    assert preview2.returncode == 0, preview2.stderr
    row2 = json.loads(preview2.stdout.splitlines()[1])
    expected_h2 = hmac.new(tok2.encode("utf-8"), b"forge-item:tidy-readme", hashlib.sha256).hexdigest()[:32]
    assert row2["item"] == expected_h2 and row2["story"] is None
    assert row2["item"] != row1["item"] and row2["item"] != projected["item"]
    assert cloud.events == [] and cloud.seen("POST", "/api/forge/events") == []
    switched = forge_cloud(repo, "status")
    assert "@bob" in switched.stdout and "Delivery health: ok." in switched.stdout
    assert "HTTP 503" not in switched.stdout


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY test")
def test_7_disconnect_revokes_custom_message_and_sweeps_remembered_repos(repo, cloud, tmp_path):
    github_origin(repo)
    _connect_pty(repo, cloud, "acme/shop")
    token = json.loads((_config(tmp_path) / "cloud.json").read_text("utf-8"))["token"]
    (_config(tmp_path) / "cloud-needs-connect").touch()
    origin_digest = hashlib.sha256(b"https://github.com/acme/shop.git").hexdigest()
    spool = repo.path / ".git" / "forge" / f"cloud-spool-{cloud.tokens[token]}-{origin_digest[:8]}.jsonl"
    spool.write_text('{"row":1}\n', encoding="utf-8")

    # Second remembered repository with its own queued rows.
    other = tmp_path / "other"
    repo.git("clone", "-q", str(repo.path), str(other))
    (other / "forge.toml").write_text('[project]\nname = "other"\n', encoding="utf-8")
    (other / ".git" / "forge").mkdir(exist_ok=True)
    (other / ".git" / "forge" / "cloud-spool-12345678.jsonl").write_text("{}\n", encoding="utf-8")
    (_config(tmp_path) / "repos").write_text(f"{other}\n", encoding="utf-8")

    done = forge_cloud(repo, "disconnect")
    assert done.returncode == 0, done.stderr
    assert "Disconnected. Nothing more is sent from this machine." in done.stdout
    assert "Remote retention and account removal depend on that receiver." in done.stdout
    assert f"{cloud.url}/account" not in done.stdout
    assert [r["headers"]["authorization"] for r in cloud.seen("DELETE", "/api/forge/token")] == [f"Bearer {token}"]
    assert [p.name for p in _config(tmp_path).glob("cloud*")] == ["cloud-quiet"]
    assert cloud_files(repo) == []
    assert not list((other / ".git" / "forge").glob("cloud-*"))

    # Even when already disconnected, disconnect retries sweeping leftover private spool files.
    leftover = other / ".git" / "forge" / "cloud-spool-deadbeef.jsonl"
    leftover.write_text("{}\n", encoding="utf-8")
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        forge_subdir = other / ".git" / "forge"
        # Mode 0o300 allows execute/write without read listing; Path.glob() swallows this, os.listdir() catches it.
        os.chmod(forge_subdir, 0o300)
        try:
            blocked = forge_cloud(repo, "disconnect")
            assert blocked.returncode == 1
            assert "Could not remove all local Symphony Cloud files" in blocked.stderr
            assert str(forge_subdir) in blocked.stderr
        finally:
            os.chmod(forge_subdir, 0o700)
        # Mode 0o000 on .git makes Path.exists() return False while os.listdir() raises PermissionError.
        git_dir = other / ".git"
        os.chmod(git_dir, 0o000)
        try:
            blocked_parent = forge_cloud(repo, "disconnect")
            assert blocked_parent.returncode == 1
            assert "Could not remove all local Symphony Cloud files" in blocked_parent.stderr
            assert str(other) in blocked_parent.stderr
        finally:
            os.chmod(git_dir, 0o700)
    again = forge_cloud(repo, "disconnect")
    assert again.returncode == 0
    assert "Not connected." in again.stdout
    assert not leftover.exists()

    # Truncated chunked error response during revoke must not interrupt local disconnect cleanup.
    _connect_pty(repo, cloud, "acme/shop")
    cloud.answer("DELETE /api/forge/token", {"truncated_error": True, "status": 502})
    truncated = forge_cloud(repo, "disconnect")
    assert truncated.returncode == 0, truncated.stderr
    assert "could not reach the receiver" in truncated.stdout
    assert [p.name for p in _config(tmp_path).glob("cloud*")] == ["cloud-quiet"]
    assert cloud_files(repo) == []

    # Unreachable custom receiver still deletes local files without promising Cloud's account page.
    _connect_pty(repo, cloud, "acme/shop")
    cloud.stop()
    offline = forge_cloud(repo, "disconnect")
    assert offline.returncode == 0
    assert "could not reach the receiver" in offline.stdout
    assert "/account" not in offline.stdout
    assert [p.name for p in _config(tmp_path).glob("cloud*")] == ["cloud-quiet"]


def test_8_private_storage_enforces_effective_permissions(tmp_path):
    target = tmp_path / "private" / "cloud.json"
    out = _py(
        "import os\n"
        "from pathlib import Path\n"
        "from forge.state import cloud_spool\n"
        f"target = Path({str(target)!r})\n"
        "cloud_spool.write_json_private(target, {'ok': True})\n"
        "if os.name != 'nt': os.chmod(target, 0o644)\n"
        "cloud_spool.write_json_private(target, {'ok': True, 'v': 2})\n"
        "print(json.dumps({'exists': target.exists()}))\n"
    )
    assert json.loads(out)["exists"] is True
    _assert_owner_only(target, check_parent=True)


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY test")
@pytest.mark.parametrize("case", ["unset", "long-name", "name-on-two-lines", "bidi", "bad-email"])
def test_9_invalid_git_identity_omitted(repo, cloud, monkeypatch, case):
    if case == "unset":
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        expected: dict[str, str] = {}
    elif case == "bad-email":
        repo.git("config", "user.name", "Ravi")
        repo.git("config", "user.email", "ravi kumar@example.com")
        expected = {"git_name": "Ravi"}
    else:
        repo.git(
            "config",
            "user.name",
            {"long-name": "R" * 101, "name-on-two-lines": "Ravi\nKumar", "bidi": "Ravi\u202eramuK"}[case],
        )
        expected = {"git_email": "forge-test@example.com"}
    _connect_pty(repo, cloud)
    body = cloud.seen("POST", "/api/forge/device")[0]["body"]
    assert {k: v for k, v in body.items() if k.startswith("git_")} == expected


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY test")
def test_10_poll_rate_limit_honors_retry_after(repo, cloud):
    # Retry-After: 3 exceeds _approved()'s 1.05s default 429 backoff, proving the header drives the wait.
    cloud.answer(
        "POST /api/forge/device/token",
        {"status": 429, "body": {"error": "rate_limited"}, "headers": {"Retry-After": "3"}},
    )
    _connect_pty(repo, cloud)
    limited, approved = cloud.seen("POST", "/api/forge/device/token")
    assert approved["at"] - limited["at"] >= 3.0
