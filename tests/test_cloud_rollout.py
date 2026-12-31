"""A committed plans/cloud.json tells each developer, once, that the team uses Symphony Cloud.

It is only a line on the screen: no test here may see a request reach Cloud because of the file.
"""
import json
import re
import subprocess
import sys

import pytest

from cloud_fake import cloud, connect, forge_cloud, github_origin  # noqa: F401
from test_close import env  # noqa: F401 (pytest fixture)

STORY = "CLOUD-CONNECT"
MARKER = "plans/cloud.json"
MARKER_TEXT = '{\n  "version": 1\n}\n'
REMINDER = [
    "This repo's team uses Symphony Cloud, and this machine is not connected. Connecting is optional.",
    "It shows your work in progress, under your GitHub login, to the people in that workspace who can see "
    "this repo. To connect, a person runs in their own terminal: forge-cloud connect"]
NOTE = ("- Note: This repo's team uses Symphony Cloud and this machine is not connected. "
        "Connecting is optional: forge-cloud connect. To stop this note: forge-cloud disconnect")


def _merge_marker(env, text=MARKER_TEXT, name="zebrafinch/quagga"):  # noqa: F811
    """The marker on the default branch of a github.com origin, as last fetched."""
    env.commit(env.repo.path, MARKER, text)
    env.repo.git("push", "-q", "origin", "main")
    github_origin(env.repo, name)
    env.repo.git("fetch", "-q", "origin")


def _next(repo, *args):
    done = repo.forge("next", *args)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout.splitlines()


def _doctor(repo):
    return repo.forge("doctor").stdout.splitlines()


def _reminded(repo):
    return (repo.path / ".git" / "forge" / "asked-connect").exists()


def test_22_the_connect_reminder_shows_once_per_checkout(env, cloud):  # noqa: F811
    repo = env.repo
    # An address in the file is ignored: Forge reads only that the file is there.
    _merge_marker(env, json.dumps({"version": 1, "url": cloud.url, "base_url": cloud.url}))
    assert NOTE in _doctor(repo)
    lines = _next(repo)
    at = lines.index(REMINDER[0])
    assert lines[at:at + 2] == REMINDER
    after = _next(repo)
    assert not set(REMINDER) & set(after)
    # A coordinator may run a Next line without asking, and a bug report carries this output in public.
    added = [line for line in lines if line not in after]
    assert not [line for line in added if line.startswith("Next:") or re.search("zebrafinch|quagga", line)]
    assert NOTE in _doctor(repo), "the note stays after the reminder has shown"
    assert forge_cloud(repo, "status").stdout == "Not connected to Symphony Cloud.\n"

    (repo.path / ".git" / "forge" / "asked-connect").unlink()
    both = [subprocess.Popen([sys.executable, str(repo.bin / "forge"), "next"], cwd=repo.path,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8") for _ in range(2)]
    shown = "".join(run.communicate(timeout=120)[0] for run in both)
    assert [shown.count(line) for line in REMINDER] == [1, 1]
    assert cloud.requests == []


@pytest.mark.parametrize("case", [
    "FORGE_WORKER", "FORGE_RUNNER", "FORGE_BOX_GUEST", "CI", "connected", "disconnected", "said-no", "no-marker",
    "not-json", "no-version", "unmerged", "other-host", "no-origin", "fork", "older-pin"])
def test_23_no_reminder_where_connecting_would_not_help(env, cloud, monkeypatch, case):  # noqa: F811
    repo = env.repo
    if case == "no-marker":
        github_origin(repo)
    elif case == "unmerged":  # a stranger's branch carries the file before anyone merged it
        github_origin(repo)
        repo.git("switch", "-q", "-c", "stranger")
        env.commit(repo.path, MARKER, MARKER_TEXT)
    else:
        _merge_marker(env, {"not-json": "{", "no-version": '{"version": true}'}.get(case, MARKER_TEXT))
    if case.isupper():
        monkeypatch.setenv(case, "1")
    elif case in ("connected", "disconnected"):
        connect(repo, cloud)
        if case == "disconnected":
            assert forge_cloud(repo, "disconnect").returncode == 0
    elif case == "said-no":
        assert forge_cloud(repo, "disconnect").returncode == 0
    elif case == "other-host":
        local = repo.git("remote", "get-url", "origin")
        repo.git("remote", "set-url", "origin", "https://gitlab.com/acme/shop.git")
        repo.git("config", "--add", f"url.{local}.insteadOf", "https://gitlab.com/acme/shop.git")
    elif case == "no-origin":
        repo.git("config", "--unset", "remote.origin.url")
    elif case == "fork":
        repo.git("remote", "add", "upstream", "https://github.com/acme/upstream.git")
    elif case == "older-pin":
        settings = (repo.path / "forge.toml").read_text("utf-8")
        repo.write("forge.toml", re.sub(r'(?m)^version = .*$', 'version = "v1.2.60"', settings))
    seen = len(cloud.requests)
    printed = _next(repo) + _doctor(repo)
    assert not set([*REMINDER, NOTE]) & set(printed)
    assert not _reminded(repo), "a reminder that did not print is not used up"
    assert len(cloud.requests) == seen


def test_29_only_plain_forge_next_prints_the_reminder(env, cloud):  # noqa: F811
    _merge_marker(env)
    assert not set(REMINDER) & set(_next(env.repo, "--queue"))
    # Nothing is under way here, so --wait returns at once.
    assert not set(REMINDER) & set(_next(env.repo, "--wait"))
    assert not _reminded(env.repo)
    assert REMINDER[0] in _next(env.repo)
