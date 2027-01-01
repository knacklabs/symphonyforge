"""forge-cloud: interactive person-only connect, protocol hardening, projection, status, disconnect.

Every test runs real forge-cloud commands against a local FakeCloud on 127.0.0.1.
"""
from __future__ import annotations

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


def _py(code: str, **kwargs) -> str:
    """Run a short Python snippet against this checkout's src/ without importing forge in tests."""
    script = f"import json, sys\nsys.path.insert(0, {str(ROOT / 'src')!r})\n{code}"
    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, encoding="utf-8", timeout=30, **kwargs,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout
EVENT = {
    "id": "6f1c0c6e-0000-4000-8000-000000000001",
    "item": "tidy-readme",
    "event": "work phase",
    "at": "2026-12-30T09:00:00+00:00",
    "round": 1,
    "phase": "building",
}


def _config(tmp_path):
    return tmp_path / "config" / "forge"


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _connect_pty(repo, fake, *names: str, extra_args: tuple[str, ...] = (), chunks: list[bytes] | None = None):
    fake.names = list(names)
    code, stdout, stderr = forge_cloud_pty(
        repo, "connect", "--url", fake.url, *extra_args, inputs=b"\n", chunks=chunks,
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

    # Cancelling at the consent prompt sends 0 HTTP requests and writes no credentials.
    code, stdout, stderr = forge_cloud_pty(repo, "connect", "--url", cloud.url, inputs=b"\x04")
    assert code == 1
    assert "Forge's Cloud connector never sends code, prompts, plan text, findings, questions, or file paths." in stdout
    assert "Git name: Forge Test" in stdout
    assert "Git email: forge-test@example.com" in stdout
    assert "Connection cancelled. Nothing changed." in stderr
    assert cloud.requests == []
    assert not (_config(tmp_path) / "cloud.json").exists()

    # Confirming prints verification_url + user_code BEFORE approval, polls pending -> approved, writes owner-only cloud.json.
    cloud.approve_after = 3
    live_chunks: list[bytes] = []
    saw_destination_before_approval = False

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
    stdout, _ = _connect_pty(repo, cloud, "acme/shop", "acme/billing", chunks=live_chunks)
    cloud.on_poll = None
    assert saw_destination_before_approval, "verification_url and user_code must be printed before approval"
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
    assert (asked["body"]["git_name"], asked["body"]["git_email"]) == ("Forge Test", "forge-test@example.com")
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", asked["body"]["device_name"])

    # --no-git-identity omits git_name and git_email; reconnecting revokes previous token.
    cloud.polls, cloud.login = 0, "ravi_acme"
    stdout2, _ = _connect_pty(repo, cloud, "acme/shop", extra_args=("--no-git-identity",))
    assert "Git identity: (omitted)" in stdout2
    asked2 = cloud.seen("POST", "/api/forge/device")[1]
    assert "git_name" not in asked2["body"] and "git_email" not in asked2["body"]
    assert "Connected as @ravi_acme." in stdout2
    assert cloud.revoked == {token["token"]}


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY test")
@pytest.mark.parametrize("case", ["denied", "expired", "down", "busy", "unsafe_js", "unsafe_http"])
def test_3_connect_refusals_and_unsafe_verification_url(repo, cloud, tmp_path, case, monkeypatch):
    opened = tmp_path / "browser-opened"
    monkeypatch.setenv(
        "BROWSER",
        f"{shlex.quote(sys.executable)} -c " + shlex.quote(f"open({str(opened)!r}, 'w')") + " %s",
    )
    url = cloud.url
    if case == "denied":
        cloud.deny = True
        expected = "The request was cancelled in the browser."
    elif case == "expired":
        cloud.expire = True
        expected = "The request was not approved within 10 minutes."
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
    else:
        url = f"http://127.0.0.1:{_closed_port()}"
        expected = f"Symphony Cloud did not answer at {url}."

    code, _, stderr = forge_cloud_pty(repo, "connect", "--url", url, inputs=b"\n")
    assert code == 1
    assert expected in stderr
    assert not opened.exists()
    assert not (_config(tmp_path) / "cloud.json").exists()


def test_4_url_validation_foreign_host_and_http_call_scheme_guard(repo, cloud):
    # Path, query, fragment, userinfo, non-https non-local, and ftp URLs are all rejected.
    for bad in (
        "http://example.com",
        "http://localhost.evil.com",
        "http://localhost@evil.com",
        "https://symphony.knacklabs.ai/extra/path",
        "https://symphony.knacklabs.ai?next=1",
        "https://symphony.knacklabs.ai#frag",
        "ftp://localhost",
    ):
        if os.name == "posix":
            code, _, stderr = forge_cloud_pty(repo, "connect", "--url", bad, inputs=b"\n")
        else:
            res = forge_cloud(repo, "connect", "--url", bad)
            code, stderr = res.returncode, res.stderr
        assert code == 1, bad
        assert "must be an https:// origin" in stderr, bad

    # Non-default host and non-default port require typed confirmation on PTY.
    if os.name == "posix":
        for target, warning_host, wrong in (
            ("https://example.com", "example.com", "wrong.example\n"),
            ("https://symphony.knacklabs.ai:8443", "symphony.knacklabs.ai:8443", "symphony.knacklabs.ai\n"),
        ):
            code, stdout, stderr = forge_cloud_pty(repo, "connect", "--url", target, inputs=wrong.encode())
            assert code == 1
            assert f"Warning: this connects to {warning_host}, not symphony.knacklabs.ai." in stdout
            assert "did not match" in stderr

    # cloud_http._call() refuses cleartext non-loopback HTTP even if cloud.json was tampered.
    out = _py(
        "import urllib.request\n"
        "from forge.adapters import cloud_http\n"
        "r1 = cloud_http.repos('http://example.com', 'sfc_secret')\n"
        "r2 = cloud_http.send_events('file:///etc/passwd', 'sfc_secret', {'v': 1})\n"
        "handlers = [type(h).__name__ for h in cloud_http._opener.handlers]\n"
        "print(json.dumps({'r1': r1.status, 'r2': r2.status, 'handlers': handlers}))\n"
    )
    info = json.loads(out)
    assert info["r1"] == 0 and info["r2"] == 0
    assert "FileHandler" not in info["handlers"] and "FTPHandler" not in info["handlers"]
    assert cloud.requests == []


def test_5_keyed_item_hashes_strict_allow_list_and_repo_bound_spool(tmp_path):
    out = _py(
        "from pathlib import Path\n"
        "from forge.state import cloud_spool\n"
        f"tmp = Path({str(tmp_path)!r})\n"
        "h1 = cloud_spool.item_hash('fix-billing-bug', key='11111111-1111-4111-8111-111111111111')\n"
        "h2 = cloud_spool.item_hash('fix-billing-bug', key='22222222-2222-4222-8222-222222222222')\n"
        "review_event = {'id': '6f1c0c6e-0000-4000-8000-000000000010', 'item': 'fix-billing-bug', "
        "'event': 'review result', 'at': '2027-01-01T10:00:00+00:00', 'review_round': 1, "
        "'outcome': 'blocked', 'findings': [{'title': 'Secret bug in private/secret.py', 'file': 'private/secret.py'}]}\n"
        "run_event = {'id': '6f1c0c6e-0000-4000-8000-000000000011', 'item': 'fix-billing-bug', "
        "'event': 'run start', 'at': '2027-01-01T10:00:01+00:00', 'kind': 'worker', "
        "'family': 'codex', 'model': 'bad model/private/secret.py', 'effort': 'ultra secret effort'}\n"
        "bound = {'state': 'tracked', 'owner': 'acme', 'name': 'shop', 'token_id': '11111111-1111-4111-8111-111111111111'}\n"
        "rows = cloud_spool.rows_for([review_event, run_event], bound)\n"
        "bad_wait = {'id': '6f1c0c6e-0000-4000-8000-000000000012', 'type': 'wait', "
        "'at': '2027-01-01T10:00:02+00:00', 'item': h1, 'story': None, 'kind': 'fix', "
        "'phase': 'start', 'wait_kind': 'owner'}\n"
        "oa = cloud_spool.origin_hash('https://github.com/acme/repo-a.git')\n"
        "ob = cloud_spool.origin_hash('https://github.com/acme/repo-b.git')\n"
        "sa = cloud_spool.spool_file(tmp, bound['token_id'], oa)\n"
        "sb = cloud_spool.spool_file(tmp, bound['token_id'], ob)\n"
        "sa.write_text('{\"a\":1}\\n', encoding='utf-8')\n"
        "sb.write_text('{\"b\":2}\\n', encoding='utf-8')\n"
        "wa = cloud_spool.waiting_rows(tmp, bound['token_id'], oa)\n"
        "wb = cloud_spool.waiting_rows(tmp, bound['token_id'], ob)\n"
        "cloud_spool.clear_stale_spools(tmp, keep_token_id=bound['token_id'], keep_origin_digest=ob)\n"
        "print(json.dumps({'h1': h1, 'h2': h2, 'rows': rows, 'bad_wait': cloud_spool.checked(bad_wait), "
        "'sa_ne_sb': sa != sb, 'wa': wa, 'wb': wb, 'sa_exists': sa.exists(), 'sb_exists': sb.exists()}))\n"
    )
    info = json.loads(out)
    # Note #16: two unrelated connections produce distinct hashes for the identical fix name.
    assert info["h1"] != info["h2"] and len(info["h1"]) == 32 and len(info["h2"]) == 32
    # Note #17: review findings become strictly numeric counts; invalid model/effort are dropped.
    rows = info["rows"]
    assert len(rows) == 2
    assert rows[0]["findings"] == 1
    assert "model" not in rows[1] and "effort" not in rows[1]
    dumped = json.dumps(rows)
    assert "Secret bug" not in dumped and "private/secret.py" not in dumped and "ultra secret" not in dumped
    assert info["bad_wait"] is None
    assert info["sa_ne_sb"] and info["wa"] == ['{"a":1}'] and info["wb"] == ['{"b":2}']
    assert not info["sa_exists"] and info["sb_exists"]


def test_6_show_preview_and_fresh_process_status_health(repo, cloud, tmp_path):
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
    ok_status = forge_cloud(repo, "status")
    assert ok_status.returncode == 0
    assert "Connected to" in ok_status.stdout and "Delivery health: ok." in ok_status.stdout

    flush_path = repo.path / ".git" / "forge" / "cloud-flush.json"
    flush_path.write_text(
        json.dumps({"fail_count": 3, "last_error": "HTTP 503", "last_sent_at": "2027-01-01T12:00:00+00:00"}),
        encoding="utf-8",
    )
    failing = forge_cloud(repo, "status")
    assert "Delivery health: failing (3 recent failures: HTTP 503)." in failing.stdout
    assert "Last sent 1 Jan 2027." in failing.stdout

    flush_path.write_text(json.dumps({"fail_count": 0, "last_error": None, "last_sent_at": "2027-01-01T12:05:00+00:00"}))
    recovered = forge_cloud(repo, "status")
    assert "Delivery health: ok." in recovered.stdout


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY test")
def test_7_disconnect_revokes_and_sweeps_remembered_repos(repo, cloud, tmp_path):
    github_origin(repo)
    _connect_pty(repo, cloud, "acme/shop")
    token = json.loads((_config(tmp_path) / "cloud.json").read_text("utf-8"))["token"]
    (_config(tmp_path) / "cloud-needs-connect").touch()
    import hashlib

    origin_digest = hashlib.sha256(b"https://github.com/acme/shop.git").hexdigest()
    spool = repo.path / ".git" / "forge" / f"cloud-spool-{cloud.tokens[token][:8]}-{origin_digest[:8]}.jsonl"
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
    assert [r["headers"]["authorization"] for r in cloud.seen("DELETE", "/api/forge/token")] == [f"Bearer {token}"]
    assert [p.name for p in _config(tmp_path).glob("cloud*")] == ["cloud-quiet"]
    assert cloud_files(repo) == []
    assert not list((other / ".git" / "forge").glob("cloud-*"))

    again = forge_cloud(repo, "disconnect")
    assert again.returncode == 0
    assert "Not connected." in again.stdout

    # Unreachable server still deletes local files and prints account page URL.
    _connect_pty(repo, cloud, "acme/shop")
    cloud.stop()
    offline = forge_cloud(repo, "disconnect")
    assert offline.returncode == 0
    assert "could not reach Symphony Cloud" in offline.stdout
    assert f"{cloud.url}/account" in offline.stdout
    assert [p.name for p in _config(tmp_path).glob("cloud*")] == ["cloud-quiet"]


def test_8_private_storage_delegates_to_slack_platform(tmp_path):
    out = _py(
        "from pathlib import Path\n"
        "from forge.state import cloud_spool, slack_platform\n"
        "calls = []\n"
        "real_ensure, real_write = slack_platform.ensure_private_dir, slack_platform.write_private_text\n"
        "slack_platform.ensure_private_dir = lambda p, **kw: (calls.append(('dir', p.name)), real_ensure(p, **kw))[1]\n"
        "slack_platform.write_private_text = lambda p, pref, c: (calls.append(('write', p.name)), real_write(p, pref, c))[1]\n"
        f"target = Path({str(tmp_path)!r}) / 'private' / 'cloud.json'\n"
        "cloud_spool.write_json_private(target, {'ok': True})\n"
        "print(json.dumps({'calls': calls}))\n"
    )
    calls = [tuple(c) for c in json.loads(out)["calls"]]
    target = tmp_path / "private" / "cloud.json"
    assert ("dir", "private") in calls and ("write", "cloud.json") in calls
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700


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
    cloud.answer(
        "POST /api/forge/device/token",
        {"status": 429, "body": {"error": "rate_limited"}, "headers": {"Retry-After": "1"}},
    )
    _connect_pty(repo, cloud)
    limited, approved = cloud.seen("POST", "/api/forge/device/token")
    assert approved["at"] - limited["at"] >= 1.0
