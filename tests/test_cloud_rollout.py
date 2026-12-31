"""A committed plans/cloud.json tells each developer, once, that the team uses Symphony Cloud.

It is only a line on the screen: no test here may see a request reach Cloud because of the file.
"""
import json
import os
import re
import subprocess
import sys

import pytest

from cloud_fake import AGENT_MARKS, cloud, connect, forge_cloud, github_origin  # noqa: F401
from test_close import env  # noqa: F401 (pytest fixture)

STORY = "CLOUD-CONNECT"
pytestmark = pytest.mark.platform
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


def _fix(env):  # noqa: F811
    """A fix that Forge started, in its own worktree, whose commits run Forge's pre-commit rules."""
    _, where = env.start_fix()
    hook = env.repo.path / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexec forge hook pre-commit\n", "utf-8")
    hook.chmod(0o755)
    return where


def test_24_enable_commits_the_marker_and_nothing_else(env, cloud):  # noqa: F811
    repo = env.repo
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    where = _fix(env)
    (where / "app.py").write_text("print('not ready')\n", "utf-8")
    repo.git("add", "app.py", cwd=where)
    before = repo.git("rev-parse", "HEAD", cwd=where)
    seen = len(cloud.requests)
    done = forge_cloud(repo, "enable", cwd=where)
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout.splitlines() == [
        "Added plans/cloud.json on this branch. It sends nothing by itself.",
        "Anyone who can read this repository, and every fork of it, will see that its team uses Symphony Cloud.",
        "Once this branch merges, each person who works in this repository with this Forge or a newer one is "
        "told once that they can run forge-cloud connect.",
        "To undo: delete plans/cloud.json in a pull request."]
    # Symphony Cloud can commit this file too, so the bytes and the message are fixed.
    assert (where / MARKER).read_bytes() == MARKER_TEXT.encode()
    assert repo.git("log", "--format=%s", "--name-only", f"{before}..HEAD", cwd=where).split("\n") == [
        "Tell this repo's developers its team uses Symphony Cloud", "", MARKER]
    after = repo.git("rev-parse", "HEAD", cwd=where)
    again = forge_cloud(repo, "enable", cwd=where)
    assert (again.returncode, again.stdout) == (
        0, "This repository already tells its developers about Symphony Cloud.\n")
    assert repo.git("rev-parse", "HEAD", cwd=where) == after
    assert {(one["method"], one["path"]) for one in cloud.requests[seen:]} == {("GET", "/api/forge/repos")}


@pytest.mark.parametrize("case", ["not-connected", "ended", "not-a-fix", "not-held", "down", "no-commit",
                                  "CLAUDECODE", "FORGE_WORKER", "FORGE_RUNNER"])
def test_25_enable_says_why_it_added_nothing(env, cloud, case):  # noqa: F811
    repo = env.repo
    github_origin(repo)
    where, asks, extra = _fix(env), 0, None
    if case != "not-connected":
        connect(repo, cloud, *([] if case == "not-held" else ["acme/shop"]))
    if case in ("not-connected", "ended"):
        problem = "This machine is not connected to Symphony Cloud.\nNext: forge-cloud connect\n"
        if case == "ended":
            cloud.revoked.update(cloud.tokens)
            asks = 1
    elif case == "not-a-fix":
        repo.git("switch", "-q", "-c", "mine")
        where = repo.path
        problem = ("mine is not a fix or story branch that Forge started, and planning records ship through the "
                   'fix lane.\nNext: forge fix start "<why>" --done "<done when>"\n')
    elif case == "not-held":
        problem = ("This repository does not report: Symphony Cloud does not hold it.\n"
                   "Next: forge-cloud status\n")
        asks = 1
    elif case == "down":
        cloud.stop()
        problem = f"Symphony Cloud did not answer at {cloud.url}.\nNext: forge-cloud connect\n"
    elif case == "no-commit":
        (repo.path / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\necho Not today. >&2\nexit 1\n", "utf-8")
        problem = "Git did not commit plans/cloud.json: Not today.\nNext: forge-cloud enable\n"
        asks = 1
    else:
        extra = {**{name: value for name, value in os.environ.items() if name not in AGENT_MARKS}, case: "1"}
        problem = ("Only a person, in their own terminal, connects, disconnects, or enables Symphony Cloud.\n"
                   "Next: forge-cloud status\n")
    before, seen = repo.git("rev-parse", "HEAD", cwd=where), len(cloud.requests)
    refused = forge_cloud(repo, "enable", cwd=where, env=extra)
    assert (refused.returncode, refused.stdout, refused.stderr) == (1, "", problem)
    assert not (where / MARKER).exists() and not repo.git("status", "--porcelain", cwd=where)
    assert repo.git("rev-parse", "HEAD", cwd=where) == before and len(cloud.requests) == seen + asks


def test_26_connect_says_once_that_the_team_is_not_told(env, cloud):  # noqa: F811
    hint = ("The people who work in this repository are not told they can connect. "
            "To tell them, on a fix branch: forge-cloud enable\n")
    repo = env.repo
    github_origin(repo)
    assert hint not in connect(repo, cloud).stdout, "this repository does not report"
    assert f"This repository reports as acme/shop.\n{hint}" in connect(repo, cloud, "acme/shop").stdout
    assert hint not in forge_cloud(repo, "status").stdout
    # On the default branch, or only in this checkout so far: either way somebody has seen to it.
    env.commit(repo.path, MARKER, MARKER_TEXT)
    assert hint not in connect(repo, cloud, "acme/shop").stdout
    repo.git("push", "-q", "origin", "main")
    repo.git("fetch", "-q", "origin")
    repo.git("switch", "-q", "-c", "older", "HEAD~1")
    assert not (repo.path / MARKER).exists()
    assert hint not in connect(repo, cloud, "acme/shop").stdout


@pytest.mark.parametrize("change", ["added", "deleted"])
def test_30_a_builder_cannot_add_or_remove_the_marker(env, monkeypatch, change):  # noqa: F811
    repo = env.repo
    if change == "deleted":
        env.commit(repo.path, MARKER, MARKER_TEXT)
        repo.git("push", "-q", "origin", "main")
    where = _fix(env)
    if change == "deleted":
        (where / MARKER).unlink()
    else:
        (where / "plans").mkdir(exist_ok=True)
        (where / MARKER).write_text(MARKER_TEXT, "utf-8")
    repo.git("add", "-A", cwd=where)
    commit = ["git", "commit", "-q", "-m", "Change the marker"]
    monkeypatch.setenv("FORGE_WORKER", "1")
    refused = subprocess.run(commit, cwd=where, capture_output=True, text=True, encoding="utf-8")
    assert refused.returncode != 0
    assert refused.stderr == ("A builder cannot add or remove plans/cloud.json.\n"
                              "Next: ask the owner to run forge-cloud enable\n")
    monkeypatch.delenv("FORGE_WORKER")
    repo.git(*commit[1:], cwd=where)


def test_31_a_builder_can_merge_a_default_branch_that_holds_the_marker(env, monkeypatch):  # noqa: F811
    repo = env.repo
    where = _fix(env)
    # The default branch gains the file from another clone, as a merged pull request does.
    other = env.tmp / "other"
    repo.git("clone", "-q", repo.git("remote", "get-url", "origin"), str(other))
    env.commit(other, MARKER, MARKER_TEXT)
    repo.git("push", "-q", "origin", "main", cwd=other)
    repo.git("fetch", "-q", "origin")
    monkeypatch.setenv("FORGE_WORKER", "1")
    repo.git("merge", "-q", "--no-ff", "--no-commit", "origin/main", cwd=where)
    repo.git("commit", "-q", "-m", "Merge main", cwd=where)
    assert (where / MARKER).is_file()
