"""forge doctor warns when origin points to a renamed GitHub repository.

Test-audit: real forge doctor CLI output owns this contract. Dropping the check,
breaking HTTPS/SSH/.git URL handling, flagging case-only differences, querying
non-GitHub remotes, or failing when gh errors/returns unusable output makes
these fail. Only gh is faked at the boundary; real git remotes supply origin.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from test_doctor_fix import _client

STORY = "doctor-github-repo-rename-check"
pytestmark = pytest.mark.platform


@pytest.mark.parametrize(
    ("origin_url", "old_slug", "canonical_slug", "canonical_url"),
    [
        (
            "https://github.com/knacklabs/ukti-2.0.git",
            "knacklabs/ukti-2.0",
            "knacklabs/kl-ukti",
            "https://github.com/knacklabs/kl-ukti.git",
        ),
        (
            "https://github.com/knacklabs/ukti-2.0",
            "knacklabs/ukti-2.0",
            "knacklabs/kl-ukti",
            "https://github.com/knacklabs/kl-ukti",
        ),
        (
            "git@github.com:knacklabs/ukti-2.0.git",
            "knacklabs/ukti-2.0",
            "knacklabs/kl-ukti",
            "git@github.com:knacklabs/kl-ukti.git",
        ),
        (
            "git@github.com:knacklabs/ukti-2.0",
            "knacklabs/ukti-2.0",
            "knacklabs/kl-ukti",
            "git@github.com:knacklabs/kl-ukti",
        ),
        (
            "ssh://git@github.com/knacklabs/ukti-2.0.git",
            "knacklabs/ukti-2.0",
            "knacklabs/kl-ukti",
            "ssh://git@github.com/knacklabs/kl-ukti.git",
        ),
        (
            "ssh://git@ssh.github.com:443/knacklabs/ukti-2.0.git",
            "knacklabs/ukti-2.0",
            "knacklabs/kl-ukti",
            "ssh://git@ssh.github.com:443/knacklabs/kl-ukti.git",
        ),
        (
            "https://x-access-token:ghp_SECRET123@github.com/knacklabs/ukti-2.0.git",
            "knacklabs/ukti-2.0",
            "knacklabs/kl-ukti",
            "https://github.com/knacklabs/kl-ukti.git",
        ),
        (
            "https://ghp_TOKENONLY@github.com/knacklabs/ukti-2.0",
            "knacklabs/ukti-2.0",
            "knacklabs/kl-ukti",
            "https://github.com/knacklabs/kl-ukti",
        ),
        (
            "$(id)@github.com:knacklabs/ukti-2.0.git",
            "knacklabs/ukti-2.0",
            "knacklabs/kl-ukti",
            "git@github.com:knacklabs/kl-ukti.git",
        ),
        (
            "ssh://bad;echo@github.com/knacklabs/ukti-2.0.git",
            "knacklabs/ukti-2.0",
            "knacklabs/kl-ukti",
            "ssh://git@github.com/knacklabs/kl-ukti.git",
        ),
        (
            "ssh://$(id):ghp_SECRET123@ssh.github.com:443/knacklabs/ukti-2.0.git",
            "knacklabs/ukti-2.0",
            "knacklabs/kl-ukti",
            "ssh://git@ssh.github.com:443/knacklabs/kl-ukti.git",
        ),
    ],
)
def test_1_doctor_warns_when_origin_points_to_a_renamed_github_repo(
    repo, gh, origin_url, old_slug, canonical_slug, canonical_url
):
    _client(repo)
    repo.git("remote", "set-url", "origin", origin_url)
    gh.respond("auth", "status")
    gh.respond(
        "api", f"repos/{old_slug}", "--hostname", "github.com", "--jq", ".full_name",
        stdout=f"{canonical_slug}\n",
    )

    done = repo.forge("doctor")

    assert "Traceback" not in done.stderr
    assert f"- Warning: origin points to the renamed GitHub repository {old_slug};" in done.stdout, done.stdout
    assert f"its current name is {canonical_slug}." in done.stdout, done.stdout
    assert f"git remote set-url origin {canonical_url}" in done.stdout, done.stdout
    for forbidden in ("SECRET", "TOKENONLY", "x-access-token", "$(id)", "bad;echo"):
        assert forbidden not in done.stdout and forbidden not in done.stderr
    assert gh.calls("api", f"repos/{old_slug}", "--hostname", "github.com", "--jq", ".full_name")
    # Warning only: doctor does not rewrite the remote itself.
    assert repo.git("remote", "get-url", "origin") == origin_url


@pytest.mark.parametrize(
    "case",
    [
        "same-slug-different-case",
        "local-path",
        "non-github-host",
        "gh-fails",
        "gh-empty-object",
        "gh-missing",
    ],
)
def test_2_doctor_stays_quiet_when_origin_is_current_non_github_or_gh_fails(
    repo, gh, tmp_path, monkeypatch, case
):
    _client(repo)
    gh.respond("auth", "status")
    if case == "same-slug-different-case":
        repo.git("remote", "set-url", "origin", "https://github.com/KnackLabs/KL-Ukti.git")
        gh.respond(
            "api", "repos/KnackLabs/KL-Ukti", "--hostname", "github.com", "--jq", ".full_name",
            stdout="knacklabs/kl-ukti\n",
        )
    elif case == "non-github-host":
        repo.git("remote", "set-url", "origin", "https://gitlab.com/knacklabs/ukti-2.0.git")
    elif case == "gh-fails":
        repo.git("remote", "set-url", "origin", "https://github.com/knacklabs/ukti-2.0.git")
        gh.respond(
            "api", "repos/knacklabs/ukti-2.0", "--hostname", "github.com", "--jq", ".full_name",
            exit=1, stderr="offline",
        )
    elif case == "gh-empty-object":
        repo.git("remote", "set-url", "origin", "https://github.com/knacklabs/ukti-2.0.git")
        gh.respond(
            "api", "repos/knacklabs/ukti-2.0", "--hostname", "github.com", "--jq", ".full_name",
            stdout="{}\n",
        )
    elif case == "gh-missing":
        repo.git("remote", "set-url", "origin", "https://github.com/knacklabs/ukti-2.0.git")
        if os.name == "nt":
            for name in ("gh", "gh.cmd"):
                (repo.bin / name).unlink(missing_ok=True)
            monkeypatch.setenv("PATH", os.pathsep.join(
                folder for folder in os.environ["PATH"].split(os.pathsep)
                if not shutil.which("gh", path=folder)
            ))
        else:
            no_gh = tmp_path / "no-gh-bin"
            no_gh.mkdir()
            for entry in repo.bin.iterdir():
                if entry.name not in ("gh", "gh.cmd"):
                    (no_gh / entry.name).symlink_to(entry)
            for tool in ("git", "sh", "uv"):
                found = shutil.which(tool)
                if found and not (no_gh / Path(found).name).exists():
                    (no_gh / Path(found).name).symlink_to(found)
            monkeypatch.setenv("PATH", str(no_gh))

    done = repo.forge("doctor")

    assert "Traceback" not in done.stderr
    assert "renamed GitHub repository" not in done.stdout, done.stdout
    assert "git remote set-url origin" not in done.stdout, done.stdout
    if case == "gh-missing":
        assert "- gh is not installed or not on PATH." in done.stdout, done.stdout
        assert "git is not installed or not on PATH." not in done.stdout, done.stdout
    if case in ("local-path", "non-github-host"):
        assert not [c for c in gh.calls("api") if any(arg.startswith("repos/") and "--jq" in c for arg in c)]
