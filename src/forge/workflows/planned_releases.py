"""`forge roadmap release`, and what `forge next` says about planned releases.

state/release_records.py holds the file format and its readers. This is not `forge release <tag>`,
which publishes a version. Nothing here refuses work because no release is planned.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from forge import __version__
from forge.state.release_records import (
    FOLDER,
    NAME,
    ONGOING,
    ONGOING_NAME,
    VERSION,
    current,
    day_words,
    ordered,
    parse,
    parse_day,
    read,
    scan,
    scan_ref,
    slug_of,
)
from forge.workflows import doctor_checks, plan_records, records
from forge.workflows import repo_runtime as repo

SINCE = "1.2.75"  # the first Forge release with planned releases
REMINDER = [
    "No release is planned for this repo, so all its work sits in Ongoing. Planning one falls to its "
    "GitHub admins, and you are one.",
    "Ask the owner for a release name and a target date, then run: "
    'forge roadmap release "<name>" --target <YYYY-MM-DD>',
]
_QUIET = ("FORGE_WORKER", "FORGE_RUNNER", "FORGE_BOX_GUEST", "CI")
_RELEASE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

REFUSALS = {
    "release_name": ("A release name is 1 to 40 letters, digits, spaces, dots, hyphens, or underscores, and "
                     "starts with a letter or digit. Ongoing is always there and cannot be planned, dated, "
                     "or closed.", 'forge roadmap release "v1.6"'),
    "release_date": ("{value} is not a date. Use year, month, day.",
                     'forge roadmap release "{name}" --target 2027-02-15'),
    "release_unknown": ("This repo has no open release called {name}. Open releases: {names}.", "forge board"),
    "release_closed": ("{name} is closed, so nothing moves in or out of it.", "forge board"),
    "not_on_roadmap": ("{key} is not on the roadmap (plans/roadmap.json).", "forge board"),
    "release_file": ("{rel} is not a release file Forge can read, so it was left as it is.",
                     "correct or remove it, then run the command again"),
    "release_version": ("{value} is not a version tag.",
                        'forge roadmap release "{name}" --close --version v1.6.0'),
    "release_form": ("Use one of --target, --no-target, --add, or --close at a time. --rest-to and "
                     "--version go with --close.", "forge roadmap release --help"),
}


# --- forge roadmap release ----------------------------------------------------------------


def release(args: argparse.Namespace) -> None:
    has_flags = any((
        args.target is not None,
        args.no_target,
        args.add is not None,
        args.close,
        args.rest_to is not None,
        args.version is not None,
    ))
    if args.name is None:
        if has_flags:
            repo.refuse(REFUSALS["release_form"])
        _list(repo.root())
        return
    if "FORGE_WORKER" in os.environ or "FORGE_RUNNER" in os.environ:
        raise repo.Refused("Only the owner or their coordinator can plan a release.",
                           "ask the owner to run forge roadmap release or give an explicit instruction")
    if (sum((args.target is not None, args.no_target, args.add is not None, args.close)) > 1
            or not args.close and (args.rest_to is not None or args.version is not None)):
        repo.refuse(REFUSALS["release_form"])
    name = args.name.strip()
    slug = slug_of(name)
    if not NAME.fullmatch(name) or not slug or slug == ONGOING and args.add is None:
        repo.refuse(REFUSALS["release_name"])
    top = repo.root()
    records.require_lane(top)
    found = read(top)
    if args.add is not None:
        _add(top, found, name, args.add)
    elif args.close:
        _close(top, found, name, args.rest_to, args.version)
    else:
        _plan(top, found, name, args.target, args.no_target)


def _list(top: Path) -> None:
    releases, unreadable = scan(top)
    open_releases = [one for one in releases if one["closed_at"] is None]
    open_slugs = {one["slug"] for one in open_releases}
    items = [item for item in repo.roadmap(top) if item.get("status") not in ("dropped", "superseded")]
    for one in open_releases:
        count = sum(1 for item in items if item.get("release") == one["slug"])
        goal = f"target {day_words(one['target'])}" if one["target"] else "no target date"
        noun = "story" if count == 1 else "stories"
        print(f"{one['name']} ({goal}): {count} {noun}")
    ongoing_count = sum(
        1 for item in items
        if (not item.get("release") or item.get("release") == ONGOING
            or (item.get("release") not in open_slugs and _story(top, item) == "open"))
    )
    noun = "story" if ongoing_count == 1 else "stories"
    print(f"{ONGOING_NAME}: {ongoing_count} {noun}")
    for rel in unreadable:
        print(f"Unreadable release file: {rel}")


def _open(found: list[dict[str, Any]], name: str) -> dict[str, Any]:
    one = next((one for one in found if one["slug"] == slug_of(name)), None)
    if one is None:
        repo.refuse(REFUSALS["release_unknown"], name=name,
                    names=", ".join(one["name"] for one in found if one["closed_at"] is None) or "none")
    if one["closed_at"] is not None:
        repo.refuse(REFUSALS["release_closed"], name=one["name"])
    return one


def _save(top: Path, one: dict[str, Any]) -> str:
    """Write the release's file, keeping any key a later Forge added."""
    rel = f"{FOLDER}/{one['slug']}.json"
    data = plan_records.json_of(plan_records._text(top / rel))
    data.update({key: one[key] for key in ("name", "target", "created_at", "closed_at", "version")})
    plan_records._write(top / rel, json.dumps(data, indent=2) + "\n")
    return rel


def _move(top: Path, keys: list[str], slug: str) -> str:
    """Put these roadmap items in a release; Ongoing is the absence of the key."""
    items = repo.roadmap(top)
    for item in items:
        if item["key"] in keys:
            item.pop("release", None)
            if slug != ONGOING:
                item["release"] = slug
    data = plan_records.json_of(plan_records._text(top / records.ROADMAP))
    data["items"] = items
    plan_records._write(top / records.ROADMAP, json.dumps(data, indent=2) + "\n")
    return records.ROADMAP


def _takes_new(found: list[dict[str, Any]]) -> str:
    now = current(found)
    return now["name"] if now else ONGOING_NAME


def _plan(top: Path, found: list[dict[str, Any]], name: str, target: str | None, no_target: bool) -> None:
    if target is not None and not parse_day(target):
        repo.refuse(REFUSALS["release_date"], value=repr(target), name=name)
    rel = f"{FOLDER}/{slug_of(name)}.json"
    one = next((one for one in found if one["slug"] == slug_of(name)), None)
    if one is None:
        if (top / rel).exists():
            repo.refuse(REFUSALS["release_file"], rel=rel)
        if no_target:
            _open(found, name)
        one = {"slug": slug_of(name), "name": name, "target": target, "created_at": repo.now(),
               "closed_at": None, "version": None}
        repo.commit_state(f"Plan the release {name}", _save(top, one), top=top)
        goal = f"target {day_words(target)}" if target else "no target date"
        print(f"Planned the release {name}, {goal}. New stories go into "
              f"{_takes_new(ordered([*found, one]))} once this branch merges.")
        return
    if one["closed_at"] is not None:
        repo.refuse(REFUSALS["release_closed"], name=one["name"])
    if target is None and not no_target:
        print(f"{one['name']} is already planned, "
              + (f"target {day_words(one['target'])}." if one["target"] else "no target date."))
        return
    one["target"] = target
    goal = f"the target {day_words(target)}" if target else "no target date"
    repo.commit_state(f"Give the release {one['name']} {goal}", _save(top, one), top=top)
    print(f"{one['name']} now has {goal}.")


def _story(top: Path, item: dict[str, Any]) -> str:
    """Whether a roadmap item's story is done, dropped, held or still open."""
    key, status = item["key"], item.get("status")
    if status in ("dropped", "superseded"):
        return "dropped"
    if status == "done" or plan_records.completed(top, key, plan_records.landed_ref(top)).get("status") == "done":
        return "done"
    state = plan_records.state_of(top, key, plan_records.plan_ref(top, key))
    if state.get("status") == "dropped":
        return "held" if (state.get("drop") or {}).get("later") else "dropped"
    return "open"


def _add(top: Path, found: list[dict[str, Any]], name: str, wanted: list[str]) -> None:
    into = ({"slug": ONGOING, "name": ONGOING_NAME} if slug_of(name) == ONGOING else _open(found, name))
    items = {item["key"]: item for item in repo.roadmap(top)}
    closed = {one["slug"]: one for one in found if one["closed_at"] is not None}
    keys = list(dict.fromkeys(wanted))
    for key in keys:
        if key not in items:
            repo.refuse(REFUSALS["not_on_roadmap"], key=key)
        held_by = closed.get(items[key].get("release"))
        # A story left open under a closed release is read as Ongoing, so it can still move.
        if held_by and _story(top, items[key]) != "open":
            repo.refuse(REFUSALS["release_closed"], name=held_by["name"])
    said = " and ".join(filter(None, [", ".join(keys[:-1]), keys[-1]]))
    if repo.commit_state(f"Add {said} to the release {into['name']}", _move(top, keys, into["slug"]), top=top):
        print(f"Added {said} to {into['name']}.")
    else:
        print(f"{into['name']} already has {said}.")


def _close(top: Path, found: list[dict[str, Any]], name: str, rest_to: str | None, version: str | None) -> None:
    one = _open(found, name)
    if version is not None and not VERSION.fullmatch(version):
        repo.refuse(REFUSALS["release_version"], value=repr(version), name=one["name"])
    stories: dict[str, list[str]] = {"done": [], "open": [], "dropped": [], "held": []}
    for item in repo.roadmap(top):
        if item.get("release") == one["slug"]:
            stories[_story(top, item)].append(item["key"])
    if rest_to is None:
        into = {"slug": ONGOING, "name": ONGOING_NAME}
    elif slug_of(rest_to) == one["slug"]:
        repo.refuse(REFUSALS["release_closed"], name=one["name"])
    elif slug_of(rest_to) == ONGOING:
        into = {"slug": ONGOING, "name": ONGOING_NAME}
    else:
        into = _open(found, rest_to)
    one.update(closed_at=repo.now(), version=version)
    changed = [_save(top, one)]
    done = len(stories["done"])
    said = [f"{done} {'story' if done == 1 else 'stories'} done"]
    if stories["open"]:
        changed.append(_move(top, stories["open"], into["slug"]))
        said.append(f"{len(stories['open'])} moved to {into['name']}")
    said += [f"{len(stories[state])} {state}" for state in ("dropped", "held") if stories[state]]
    repo.commit_state(f"Close the release {one['name']}", *changed, top=top)
    print(f"Closed {one['name']}: {', '.join(said)}. New stories now go into {_takes_new(found)}.")


# --- forge next ----------------------------------------------------------------------------


def _pinned_older(top: Path, first: str) -> bool:
    """True when forge.toml pins a release older than `first` and older than the installed Forge."""
    try:
        text = (top / "forge.toml").read_text(encoding="utf-8")
    except OSError:
        return False
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
    pin = match.group(1).lstrip("v") if match else ""
    release_ver, since_ver = _RELEASE.match(pin), _RELEASE.match(first)
    return bool(release_ver and since_ver and pin != __version__
                and tuple(map(int, release_ver.groups())) < tuple(map(int, since_ver.groups())))


def _active_roadmap_on_ref(top: Path, ref: str) -> list[dict[str, Any]]:
    text = plan_records.show(top, ref, records.ROADMAP)
    if not text:
        return []
    try:
        items = json.loads(text).get("items", [])
    except (ValueError, AttributeError):
        return []
    return [item for item in items if isinstance(item, dict) and item.get("status") not in ("dropped", "superseded")]


def _read_origin_url(top: Path) -> str:
    """Read remote.origin.url from common git config without spawning git for unambiguous configs."""
    try:
        common = repo._common_path(top)
        config_path = common / "config"
        text = config_path.read_text(encoding="utf-8", errors="replace")
        has_worktree_cfg = (common / "config.worktree").exists() or (top / ".git" / "config.worktree").exists()
    except (OSError, repo.Refused):
        text, has_worktree_cfg = "", True
    if (text and not has_worktree_cfg
            and not re.search(r"(?mi)^\s*\[include(?:If\b|\])|worktreeconfig\b", text)):
        urls: list[str] = []
        in_origin = False
        ambiguous = False
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", ";")):
                continue
            if stripped.startswith("["):
                in_origin = stripped.lower() == '[remote "origin"]'
                continue
            if in_origin and (match := re.match(r"url\s*=\s*(.+)$", stripped, re.I)):
                raw = match.group(1).strip()
                if any(ch in raw for ch in ('"', "\\", "#", ";")):
                    ambiguous = True
                    break
                urls.append(raw)
        if not ambiguous and len(urls) == 1:
            return urls[0]
    try:
        origin = repo.run("git", "config", "--get", "remote.origin.url", cwd=top)
    except (OSError, subprocess.SubprocessError, repo.Refused):
        return ""
    return origin.stdout.strip() if origin.returncode == 0 else ""


def _is_github_origin(top: Path) -> bool:
    url = repo.command_fact("origin url", top, lambda: _read_origin_url(top))
    match = doctor_checks._GITHUB_ORIGIN.fullmatch(url)
    host = (match["url_host"] or match["ssh_host"]).lower() if match else ""
    return bool(match and host in doctor_checks._GITHUB_HOSTS)


def _cached_releases(top: Path, ref: str) -> list[dict[str, Any]]:
    """Read committed releases at `ref` using the shared ls-tree fact and batch blob reader."""
    def read() -> list[dict[str, Any]]:
        try:
            all_paths = repo.command_fact(
                ("ls-tree", ref), top,
                lambda: repo.git("ls-tree", "-r", "-z", "--name-only", ref, cwd=top),
            ).split("\0")
        except (OSError, subprocess.SubprocessError, repo.Refused):
            return scan_ref(top, ref)[0]
        prefix = f"{FOLDER}/"
        paths = sorted(p for p in all_paths if p.startswith(prefix)
                       and "/" not in p[len(prefix):] and p.endswith(".json"))
        if not paths:
            return []
        specs = [f"{ref}:{rel}" for rel in paths]
        blobs = repo.blob_bytes(top, specs)
        found = []
        for rel in paths:
            raw = blobs.get(f"{ref}:{rel}")
            if raw is None:
                continue
            try:
                found.append(parse(Path(rel).stem, raw.decode("utf-8")))
            except (UnicodeDecodeError, ValueError):
                pass
        return ordered(found)

    return repo.command_fact(("planned releases", ref), top, read)


def next_line(top: Path) -> list[str]:
    ref = plan_records.landed_ref(top)
    open_releases = [one for one in _cached_releases(top, ref) if one["closed_at"] is None]
    return [
        f"Planned release {one['name']}, "
        + (f"target {day_words(one['target'])}." if one["target"] else "no target date.")
        for one in open_releases
    ]


def _admin(top: Path) -> bool | None:
    """Whether GitHub says this person is an admin of this repo; None when it did not say.
    It only decides who reads the reminder. It allows and refuses nothing."""
    if not shutil.which("gh"):
        return None
    try:
        done = repo.run("gh", "api", "repos/{owner}/{repo}", "--jq", "[.fork, .permissions.admin]",
                        cwd=top, timeout=3, retry_github=False)
    except (OSError, ValueError, subprocess.SubprocessError, repo.Refused):
        return None
    said = "" if done.returncode else done.stdout.strip()
    # A release planned in a fork reaches the real repo only by a pull request nobody asked for.
    return True if said == "[false,true]" else False if said == "[false,false]" or said.startswith("[true,") else None


def reminder(top: Path) -> list[str]:
    """Two lines, once per checkout, for a GitHub admin of a repo with stories and no open release."""
    if any(os.environ.get(name) for name in _QUIET):
        return []
    folder = repo.forge_dir(top)
    asked, asked_day, today = folder / "asked-release", folder / "asked-release-day", repo.now()[:10]
    try:
        if (asked.exists() or not (top / "forge.toml").is_file() or _pinned_older(top, SINCE)
                or asked_day.is_file() and asked_day.read_text(encoding="utf-8").strip() == today):
            return []
        ref = plan_records.landed_ref(top)
        if current(_cached_releases(top, ref)) is not None:
            return []
        if not _active_roadmap_on_ref(top, ref):
            return []
        if not _is_github_origin(top):
            return []
        admin = _admin(top)
        if admin is None:
            asked_day.write_text(today + "\n", encoding="utf-8")
            return []
        asked.open("x").close()
    except (OSError, ValueError):  # another run claimed it, or it could never be marked as shown
        return []
    return REMINDER if admin else []


COMMANDS = [
    {"words": "roadmap release", "run": "release", "changes_state": True,
     "help": "Plan a release, add stories to it, or close it",
     "args": [(("name",), {"nargs": "?"}),
              (("--target",), {"metavar": "YYYY-MM-DD", "help": "The owner's target date"}),
              (("--no-target",), {"action": "store_true", "help": "Clear the target date"}),
              (("--add",), {"nargs": "+", "metavar": "KEY",
                            "help": 'Add these stories; the name "Ongoing" takes them out of any release'}),
              (("--close",), {"action": "store_true", "help": "Close the release"}),
              (("--rest-to",), {"metavar": "NAME", "help": "With --close: where unfinished stories go"}),
              (("--version",), {"metavar": "TAG", "help": "With --close: the version tag it shipped as"})],
     "position": 237,
     "listing": '| `forge roadmap release "<name>"` | On the owner\'s instruction, plans a release, a named group of stories: `--target <YYYY-MM-DD>` or `--no-target` sets its date, `--add <KEY> ...` adds stories (`"Ongoing"` takes them out), and `--close` closes it, with `--rest-to "<other>"` for unfinished stories and `--version <tag>` for the tag it shipped as. With no name or flags, lists open releases and story counts. It publishes nothing |'},
]
