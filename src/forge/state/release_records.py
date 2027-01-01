"""Planned releases: a named group of stories, kept in git.

One file per release, `plans/releases/<slug>.json`, and one key, `release`, on a roadmap item. An
item without the key is in Ongoing, which is always there and has no file. The release new stories
go into is worked out, never stored: the open release planned first, or Ongoing when none is open.
"""
from __future__ import annotations

import json
import re
import subprocess
from datetime import date, datetime
from pathlib import Path
from typing import Any

FOLDER = "plans/releases"
ONGOING, ONGOING_NAME = "ongoing", "Ongoing"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")
VERSION = re.compile(r"v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z][0-9A-Za-z.+-]*)?")


def slug_of(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def _time(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else None


def parse_day(value: Any) -> date | None:
    try:
        return date.fromisoformat(value) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else None
    except (TypeError, ValueError):
        return None


def day_words(value: str) -> str:
    """15 Feb 2027, in English whatever this machine's language is."""
    at = date.fromisoformat(value)
    return f"{at.day} {'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()[at.month - 1]} {at.year}"


def parse(slug: str, text: str) -> dict[str, Any] | None:
    """A release file's facts, or None when it is not one. Keys Forge does not know are ignored."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    name, target, closed, version = (data.get(key) for key in ("name", "target", "closed_at", "version"))
    if (not isinstance(name, str) or not NAME.fullmatch(name) or slug_of(name) != slug or slug == ONGOING
            or not _time(data.get("created_at"))
            or (target is not None and not parse_day(target))
            or (closed is not None and not _time(closed))
            or (version is not None and not (isinstance(version, str) and VERSION.fullmatch(version)))):
        return None
    return {"slug": slug, "name": name, "target": target, "created_at": data["created_at"],
            "closed_at": closed, "version": version}


def scan(top: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """This checkout's releases, first planned first, and the files here that are not one."""
    found, unreadable = [], []
    for path in sorted((top / FOLDER).glob("*.json")):
        try:
            one = parse(path.stem, path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            one = None
        found.append(one)
        if one is None:
            unreadable.append(f"{FOLDER}/{path.name}")
    return ordered(found), unreadable


def scan_ref(top: Path, ref: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Releases committed at `ref`, first planned first, and the files there that are not one."""
    try:
        done = subprocess.run(
            ["git", "ls-tree", "-z", ref, f"{FOLDER}/"],
            cwd=top, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return [], []
    if done.returncode != 0 or not done.stdout:
        return [], []
    entries: list[tuple[str, str]] = []
    for record in done.stdout.split("\0"):
        if not record or "\t" not in record:
            continue
        meta, rel = record.split("\t", 1)
        parts = meta.split()
        if len(parts) == 3 and parts[1] == "blob" and rel.endswith(".json"):
            entries.append((parts[2], rel))
    entries.sort(key=lambda pair: pair[1])
    found, unreadable = [], []
    for oid, rel in entries:
        try:
            blob = subprocess.run(["git", "cat-file", "blob", oid], cwd=top, capture_output=True)
            one = parse(Path(rel).stem, blob.stdout.decode("utf-8")) if blob.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            one = None
        found.append(one)
        if one is None:
            unreadable.append(rel)
    return ordered(found), unreadable


def read(top: Path) -> list[dict[str, Any]]:
    return scan(top)[0]


def ordered(found: list[dict[str, Any] | None]) -> list[dict[str, Any]]:
    return sorted((one for one in found if one), key=lambda one: (_time(one["created_at"]), one["slug"]))


def current(found: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The release new stories go into; None is Ongoing."""
    return next((one for one in found if one["closed_at"] is None), None)


def label(top: Path) -> dict[str, str]:
    """The key a new roadmap item gets in this checkout: none while work goes into Ongoing."""
    now = current(read(top))
    return {"release": now["slug"]} if now else {}
