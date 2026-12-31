"""forge-cloud: a person connects this machine to Symphony Cloud, sees what would be sent, and disconnects.

Every test runs the real forge-cloud command against a small fake Cloud on 127.0.0.1.
"""
import json
import os
import re
import shlex
import socket
import stat
import subprocess
import sys

import pytest

from cloud_fake import (AGENT_MARKS, FORGE_CLOUD, cloud, cloud_files, connect, forge_cloud,  # noqa: F401
                        github_origin, record)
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
    # The warning sits directly above the address, where it cannot scroll away, and a local host asks nothing.
    assert lines[lines.index("Open this page and approve the request:") - 1] == (
        "Warning: this connects to 127.0.0.1, not symphony.knacklabs.ai.")
    assert "Type the host name" not in done.stdout
    assert "It never receives code, prompts, plan text, findings, questions, or file paths." in lines
    shown = lines.index("It shows the members of your workspaces that this machine is connected, and since when.")
    assert lines[shown + 1:shown + 3] == [
        "It also receives the name and email address from your git settings, and shows them to the members",
        "of your workspaces."]
    assert "Item names are sent only as an unsalted hash. A short name could be guessed from it." in lines
    assert f"  {cloud.url}/connect?code=BCDF-GHJK" in lines
    assert "The page will ask for this confirmation code: QRST" in lines
    assert not any("QRST" in line for line in lines if "://" in line), "the code is never part of a URL"
    assert lines[-5:] == ["Connected as @ravi. 2 repositories of yours report to Symphony Cloud.",
                          "This repository reports as acme/shop.",
                          "The people who work in this repository are not told they can connect. "
                          "To tell them, on a fix branch: forge-cloud enable",
                          "Work in any other repository stays on this machine.",
                          "To disconnect: forge-cloud disconnect"]
    assert not opened.exists(), "stdout is a pipe, so no browser opens"

    # The only texts Forge sends that are not from a fixed list: the machine name, held to a pattern, and
    # the name and address from git, which the person reads here first.
    asked = cloud.seen("POST", "/api/forge/device")[0]
    assert set(asked["body"]) == {"device_name", "os", "forge_version", "git_name", "git_email"}
    assert (asked["body"]["git_name"], asked["body"]["git_email"]) == ("Forge Test", "forge-test@example.com")
    machine = lines.index(f'Check that the page shows the machine name "{asked["body"]["device_name"]}".')
    assert lines[machine + 1] == ("It will also show what this machine sends from your git settings: "
                                  "Forge Test, forge-test@example.com")
    # They are said once, at connect, and not kept.
    kept = "".join(path.read_text("utf-8") for path in token_file.parent.glob("cloud*"))
    assert "Forge Test" not in kept and "forge-test@example.com" not in kept
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", asked["body"]["device_name"])
    assert asked["body"]["os"] in ("macos", "linux", "windows", "other")
    assert "authorization" not in asked["headers"]
    assert len(cloud.seen("POST", "/api/forge/device/token")) == 3

    # Connecting again replaces the token and revokes the earlier one. A managed user's login has an underscore.
    cloud.polls, cloud.login = 0, "ravi_acme"
    assert "Connected as @ravi_acme. " in connect(repo, cloud, "acme/shop").stdout
    replaced = json.loads(token_file.read_text("utf-8"))
    assert replaced["token"] != token["token"] and cloud.revoked == {token["token"]}


@pytest.mark.parametrize("case", ["denied", "expired", "down", "busy"])
def test_2_connect_says_why_it_did_not_connect(repo, cloud, tmp_path, case):
    url = cloud.url
    if case == "denied":
        cloud.deny = True
        problem = "The request was cancelled in the browser."
    elif case == "expired":
        cloud.answer("POST /api/forge/device/token", {"status": 400, "body": {"error": "expired_token"}})
        problem = "The request was not approved within 10 minutes."
    elif case == "busy":
        cloud.answer("POST /api/forge/device", {"status": 429, "body": {"error": "rate_limited"},
                                                "headers": {"Retry-After": "120"}})
        problem = "Too many connect requests came from this network. Try again in about 2 minutes."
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
    # Another host must be typed by the person, so a pasted command cannot choose the server.
    warning = "Warning: this connects to example.com, not symphony.knacklabs.ai.\n"
    refused = forge_cloud(repo, "connect", "--url", "https://example.com")
    assert (refused.returncode, refused.stdout) == (1, warning)
    assert refused.stderr == ("The host name typed did not match example.com, or there was no terminal "
                              "to type it in.\nNext: forge-cloud connect\n")
    if os.name == "posix":
        import pty

        person = {name: value for name, value in os.environ.items() if name not in AGENT_MARKS}
        for typed, problem in (("example.org", "The host name typed did not match example.com, or there was "
                                               "no terminal to type it in."),
                               ("example.com", "Symphony Cloud did not answer at https://example.com.")):
            terminal, keyboard = pty.openpty()
            try:
                os.write(terminal, f"{typed}\n".encode())
                asked = subprocess.run([sys.executable, "-c", FORGE_CLOUD, "connect", "--url", "https://example.com"],
                                       cwd=repo.path, env=person, stdin=keyboard, capture_output=True, text=True,
                                       timeout=60)
            finally:
                os.close(terminal)
                os.close(keyboard)
            assert asked.stdout == warning + "Type the host name to go on: "
            assert asked.stderr == f"{problem}\nNext: forge-cloud connect\n"
    assert cloud.requests == []


def test_15_preview_prints_what_would_be_sent_and_sends_nothing(repo, cloud):
    # A row Cloud would refuse is left out here, so it can never cost a batch.
    record(repo, EVENT, {**EVENT, "id": "not-a-uuid"},
           {**EVENT, "id": EVENT["id"][:-1] + "3", "at": "2026-12-30 09:00:00+00:00"},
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
    # Only the note that this person said no stays behind.
    assert [path.name for path in _config(tmp_path).glob("cloud*")] == ["cloud-quiet"]
    assert cloud_files(repo) == [] and not list((other / ".git" / "forge").glob("cloud-*"))

    refused = forge_cloud(repo, "show")
    assert refused.returncode == 1
    assert refused.stderr == "This machine is not connected to Symphony Cloud.\nNext: forge-cloud connect\n"
    assert forge_cloud(repo, "status").stdout == "Not connected to Symphony Cloud.\n"
    # Disconnecting a machine that is not connected is how a person says no, so it does not refuse.
    again = forge_cloud(repo, "disconnect")
    assert (again.returncode, again.stdout, again.stderr) == (
        0, "Not connected. Forge will not mention Symphony Cloud on this machine again.\n", "")
    assert len(cloud.seen("DELETE", "/api/forge/token")) == 1

    # With Cloud unreachable the local files still go, and the person is told where to finish.
    connect(repo, cloud, "acme/shop")
    assert not (_config(tmp_path) / "cloud-quiet").exists(), "connecting takes the no back"
    cloud.stop()
    done = forge_cloud(repo, "disconnect")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[:2] == ["Disconnected on this machine, but could not reach Symphony Cloud.",
                                            f"Remove this machine at {cloud.url}/account"]
    assert [path.name for path in _config(tmp_path).glob("cloud*")] == ["cloud-quiet"] and cloud_files(repo) == []


def test_20_only_a_person_connects_or_disconnects(repo, cloud, tmp_path):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    before = {path.name: path.read_bytes() for path in _config(tmp_path).glob("cloud*")}
    seen = len(cloud.requests)
    person = {name: value for name, value in os.environ.items() if name not in AGENT_MARKS}
    # A builder, the runner, and a coordinator: each could read the code and approve in the person's browser.
    for mark in AGENT_MARKS:
        for command in (["connect", "--url", cloud.url], ["disconnect"]):
            refused = forge_cloud(repo, *command, env={**person, mark: "1"})
            assert (refused.returncode, refused.stdout) == (1, ""), mark
            assert refused.stderr == ("Only a person, in their own terminal, connects, disconnects, or enables "
                                      "Symphony Cloud.\nNext: forge-cloud status\n")
    assert {path.name: path.read_bytes() for path in _config(tmp_path).glob("cloud*")} == before
    assert len(cloud.requests) == seen


@pytest.mark.parametrize("case", ["unset", "long-name", "name-on-two-lines", "name-that-turns-text", "address-with-space"])
def test_27_a_git_name_or_address_cloud_would_refuse_is_left_out(repo, cloud, monkeypatch, case):
    if case == "unset":
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        sent = {}
    elif case == "address-with-space":
        repo.git("config", "user.name", "रवि कुमार")  # any script is a name
        repo.git("config", "user.email", "ravi kumar@example.com")
        sent = {"git_name": "रवि कुमार"}
    else:
        repo.git("config", "user.name", {"long-name": "R" * 101, "name-on-two-lines": "Ravi\nKumar",
                                         "name-that-turns-text": "Ravi\u202eramuK"}[case])
        sent = {"git_email": "forge-test@example.com"}
    done = connect(repo, cloud)

    body = cloud.seen("POST", "/api/forge/device")[0]["body"]
    assert {key: value for key, value in body.items() if key.startswith("git_")} == sent
    lines = done.stdout.splitlines()
    assert "It shows the members of your workspaces that this machine is connected, and since when." in lines
    # The person is told about the git settings only when something from them is sent, and told exactly what.
    assert any(line.startswith("It also receives the name and email address") for line in lines) == bool(sent)
    assert [line for line in lines if line.startswith("It will also show")] == [
        f"It will also show what this machine sends from your git settings: {value}" for value in sent.values()]


def test_28_a_rate_limit_while_waiting_for_approval_sets_the_next_wait(repo, cloud):
    # Longer than the 5 seconds a plain slow_down adds, so only the header explains the wait.
    cloud.answer("POST /api/forge/device/token", {"status": 429, "body": {"error": "rate_limited"},
                                                  "headers": {"Retry-After": "7"}})
    connect(repo, cloud)
    limited, approved = cloud.seen("POST", "/api/forge/device/token")
    assert approved["at"] - limited["at"] >= 7
