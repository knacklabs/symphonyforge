"""forge-cloud: a person connects this machine to Symphony Cloud, sees what would be sent, and disconnects.

Every test runs the real forge-cloud command against a small fake Cloud on 127.0.0.1.
"""
import json
import os
import re
import shlex
import socket
import stat
import sys

import pytest

from cloud_fake import cloud, cloud_files, connect, forge_cloud, github_origin, record  # noqa: F401
from test_close import env  # noqa: F401 (pytest fixture)

STORY = "CLOUD-CONNECT"
pytestmark = pytest.mark.platform  # private file modes, a host name and paths differ by OS
EVENT = {"id": "6f1c0c6e-0000-4000-8000-000000000001", "item": "tidy-readme", "event": "work phase",
         "at": "2026-12-30T09:00:00+00:00", "round": 1, "phase": "building"}


def _config(tmp_path):
    return tmp_path / "config" / "forge"


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_1_connect_saves_a_private_token_once_the_person_approves(repo, cloud, tmp_path, monkeypatch):
    github_origin(repo)
    opened = tmp_path / "browser-opened"
    monkeypatch.setenv("BROWSER", f"{shlex.quote(sys.executable)} -c "
                       + shlex.quote(f"open({str(opened)!r}, 'w')") + " %s")
    cloud.approve_after = 3
    done = connect(repo, cloud, "acme/shop", "acme/billing")

    token_file = _config(tmp_path) / "cloud.json"
    token = json.loads(token_file.read_text("utf-8"))
    assert token["token"] in cloud.tokens and token["token_id"] == cloud.tokens[token["token"]]
    assert token["base_url"] == cloud.url and token["login"] == "ravi" and token["version"] == 1
    if os.name == "posix":
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(token_file.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE((token_file.parent / "cloud-repos.json").stat().st_mode) == 0o600

    lines = done.stdout.splitlines()
    assert lines[0] == "Warning: this connects to 127.0.0.1, not symphony.knacklabs.ai."
    assert "It never receives code, prompts, plan text, findings, questions, file paths, or emails." in lines
    assert "Item names are sent only as an unsalted hash. A short name could be guessed from it." in lines
    assert f"  {cloud.url}/connect?code=BCDF-GHJK" in lines
    assert "The page will ask for this confirmation code: QRST" in lines
    assert not any("QRST" in line for line in lines if "://" in line), "the code is never part of a URL"
    assert lines[-4:] == ["Connected as @ravi. 2 repositories of yours report to Symphony Cloud.",
                          "This repository reports as acme/shop.",
                          "Work in any other repository stays on this machine.",
                          "To disconnect: forge-cloud disconnect"]
    assert not opened.exists(), "stdout is a pipe, so no browser opens"

    # The one text Forge sends that is not from a fixed list is the machine name, held to a pattern.
    asked = cloud.seen("POST", "/api/forge/device")[0]
    assert set(asked["body"]) == {"device_name", "os", "forge_version"}
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", asked["body"]["device_name"])
    assert asked["body"]["os"] in ("macos", "linux", "windows", "other")
    assert "authorization" not in asked["headers"]
    assert len(cloud.seen("POST", "/api/forge/device/token")) == 3

    # Connecting again replaces the token and revokes the earlier one.
    cloud.polls = 0
    connect(repo, cloud, "acme/shop")
    replaced = json.loads(token_file.read_text("utf-8"))
    assert replaced["token"] != token["token"] and cloud.revoked == {token["token"]}


@pytest.mark.parametrize("case", ["denied", "expired", "down"])
def test_2_connect_says_why_it_did_not_connect(repo, cloud, tmp_path, case):
    url = cloud.url
    if case == "denied":
        cloud.deny = True
        problem = "The request was cancelled in the browser."
    elif case == "expired":
        cloud.answer("POST /api/forge/device/token", {"status": 400, "body": {"error": "expired_token"}})
        problem = "The request was not approved within 10 minutes."
    else:
        url = f"http://127.0.0.1:{_closed_port()}"
        problem = f"Symphony Cloud did not answer at {url}."
    refused = forge_cloud(repo, "connect", "--url", url)
    assert refused.returncode == 1
    assert refused.stderr == f"{problem}\nNext: forge-cloud connect\n"
    assert not _config(tmp_path).exists() or not list(_config(tmp_path).glob("cloud*"))


def test_3_connect_goes_only_where_the_person_typed(repo, cloud, tmp_path, monkeypatch):
    for bad in ("http://example.com", "http://localhost.evil.com", "http://localhost@evil.com",
                "https://symphony.knacklabs.ai?next=1", "ftp://localhost"):
        refused = forge_cloud(repo, "connect", "--url", bad)
        assert refused.returncode == 1, bad
        assert refused.stderr == (f"{bad} must start with https://, or be a localhost address.\n"
                                  "Next: forge-cloud connect --url https://symphony.knacklabs.ai\n")
    # No environment variable can point the connection elsewhere. A dead proxy keeps this test offline.
    monkeypatch.setenv("FORGE_CLOUD_URL", cloud.url)
    dead = f"http://127.0.0.1:{_closed_port()}"
    monkeypatch.setenv("HTTPS_PROXY", dead)
    monkeypatch.setenv("https_proxy", dead)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    refused = forge_cloud(repo, "connect")
    assert refused.stderr == ("Symphony Cloud did not answer at https://symphony.knacklabs.ai.\n"
                              "Next: forge-cloud connect\n")
    assert cloud.requests == []


def test_15_preview_prints_what_would_be_sent_and_sends_nothing(repo, cloud):
    record(repo, EVENT, {**EVENT, "id": "not-a-uuid"},
           {**EVENT, "id": EVENT["id"][:-1] + "2", "event": "usage attempt", "starter": "Forge Test"})
    shown = forge_cloud(repo, "show", "--preview")
    assert shown.returncode == 0, shown.stderr
    assert [json.loads(line) for line in shown.stdout.splitlines()] == [{
        "id": EVENT["id"], "type": "phase", "at": EVENT["at"], "item": "5cc0165bd19cd9a1a3c919e80a8d9813",
        "story": None, "kind": "fix", "round": 1, "phase": "building"}]
    assert forge_cloud(repo, "show", "--preview", "--tail", "0").stdout == ""
    assert cloud.requests == [] and cloud_files(repo) == []


def test_17_disconnect_revokes_the_token_and_deletes_every_file(repo, cloud, tmp_path):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    token = json.loads((_config(tmp_path) / "cloud.json").read_text("utf-8"))["token"]
    record(repo, EVENT)
    (_config(tmp_path) / "cloud-needs-connect").touch()
    assert any(name.startswith("cloud-spool-") for name in cloud_files(repo))
    # A second checkout this machine knows, with rows of its own.
    other = tmp_path / "other"
    repo.git("clone", "-q", str(repo.path), str(other))
    (other / ".git" / "forge").mkdir()
    (other / ".git" / "forge" / "cloud-spool-12345678.jsonl").write_text("{}\n", "utf-8")
    (_config(tmp_path) / "repos").write_text(f"{other}\n", "utf-8")

    done = forge_cloud(repo, "disconnect")
    assert done.returncode == 0, done.stderr
    assert done.stdout == ("Disconnected. Nothing more is sent from this machine.\n"
                           "Rows already in Symphony Cloud are deleted after 30 days, or now from your account page:\n"
                           f"  {cloud.url}/account\n")
    revoke = cloud.seen("DELETE", "/api/forge/token")
    assert [request["headers"]["authorization"] for request in revoke] == [f"Bearer {token}"]
    assert not list(_config(tmp_path).glob("cloud*"))
    assert cloud_files(repo) == [] and not list((other / ".git" / "forge").glob("cloud-*"))

    for command in (["disconnect"], ["show"]):
        refused = forge_cloud(repo, *command)
        assert refused.returncode == 1
        assert refused.stderr == ("This machine is not connected to Symphony Cloud.\n"
                                  "Next: forge-cloud connect\n")
    assert forge_cloud(repo, "status").stdout == "Not connected to Symphony Cloud.\n"

    # With Cloud unreachable the local files still go, and the person is told where to finish.
    connect(repo, cloud, "acme/shop")
    cloud.stop()
    done = forge_cloud(repo, "disconnect")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[:2] == ["Disconnected on this machine, but could not reach Symphony Cloud.",
                                            f"Remove this machine at {cloud.url}/account"]
    assert not list(_config(tmp_path).glob("cloud*")) and cloud_files(repo) == []


def test_20_only_a_person_connects_or_disconnects(repo, cloud, tmp_path):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    before = {path.name: path.read_bytes() for path in _config(tmp_path).glob("cloud*")}
    seen = len(cloud.requests)
    worker = {**os.environ, "FORGE_WORKER": "1"}
    for command in (["connect", "--url", cloud.url], ["disconnect"]):
        refused = forge_cloud(repo, *command, env=worker)
        assert refused.returncode == 1
        assert refused.stderr == ("Only a person connects or disconnects Symphony Cloud.\n"
                                  "Next: forge-cloud status\n")
    assert {path.name: path.read_bytes() for path in _config(tmp_path).glob("cloud*")} == before
    assert len(cloud.requests) == seen
