"""Tell a developer, once, that this repo's team uses Symphony Cloud.

A committed plans/cloud.json says so. It holds no address and turns nothing on: Forge only reads
whether it is there, from this clone, and prints a line. Nothing here contacts Symphony Cloud.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from forge.git.origin import _normalize_origin
from forge.git.transport import default_branch, forge_dir, read_blob, run
from forge.state import cloud_spool
from forge.workflows import cloud_send

MARKER = "plans/cloud.json"
CONNECT_REMINDER = [
    "This repo's team uses Symphony Cloud, and this machine is not connected. Connecting is optional.",
    "It shows your work in progress, under your GitHub login, to the people in that workspace who can see "
    "this repo. To connect, a person runs in their own terminal: forge-cloud connect",
]
DOCTOR_NOTE = ("This repo's team uses Symphony Cloud and this machine is not connected. "
               "Connecting is optional: forge-cloud connect. To stop this note: forge-cloud disconnect")
# A builder, the runner, a build host and CI read no reminder. A coordinator does, and passes it on.
_QUIET = ("FORGE_WORKER", "FORGE_RUNNER", "FORGE_BOX_GUEST", "CI")


def valid(text: str | None) -> bool:
    """Whether this is a marker. Every other key, an address included, is ignored."""
    try:
        data = json.loads(text or "")
    except ValueError:
        return False
    version = data.get("version") if isinstance(data, dict) else None
    return isinstance(version, int) and not isinstance(version, bool) and version >= 1


def in_checkout(top: Path) -> bool:
    """Whether the working tree holds the marker, merged or not."""
    try:
        return valid((top / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False


def merged(top: Path) -> bool:
    """Whether the default branch, as last fetched, holds the marker."""
    return valid(read_blob(top, f"origin/{default_branch(top)}:{MARKER}"))


def _due(top: Path) -> bool:
    """This machine could connect and report here, and its person has not said no. Cheapest checks first."""
    try:
        if (cloud_spool.token_file().exists() or cloud_spool.quiet_file().exists()
                or not (top / MARKER).is_file() or cloud_send._pinned_older(top)):
            return False
        origin = run("git", "config", "--get", "remote.origin.url", cwd=top).stdout.strip()
        return bool(cloud_send._HOSTED.fullmatch(_normalize_origin(origin, base=top))
                    and run("git", "config", "--get", "remote.upstream.url", cwd=top).returncode  # not a fork
                    and merged(top))
    except (OSError, ValueError):  # an unreadable file or address must not stop forge next
        return False


def connect_reminder(top: Path) -> list[str]:
    """The two lines, for the one run in this checkout that creates the flag file. Call it only to print."""
    if any(os.environ.get(name) for name in _QUIET):
        return []
    asked = forge_dir(top) / "asked-connect"
    if asked.exists() or not _due(top):
        return []
    try:
        asked.open("x").close()
    except OSError:  # another run printed it, or it could never be marked as shown
        return []
    return CONNECT_REMINDER


def doctor_note(top: Path) -> str | None:
    return DOCTOR_NOTE if not any(os.environ.get(name) for name in _QUIET) and _due(top) else None
