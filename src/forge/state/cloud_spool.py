"""What Forge may tell Symphony Cloud: one allow-listed row per local event, kept in a local file.

Standard library only. This module opens no socket and starts no process, so recording an event
never waits on Cloud. It copies named keys only: a local key that is not named here cannot leave.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from forge.state.item_records import ITEM
from forge.state.locks import _try_lock, _unlock

# The first release whose recording reaches the spool. A repository pinned below it does not report.
CLOUD_SINCE = "1.2.74"
DEFAULT_URL = "https://symphony.knacklabs.ai"
SPOOL_CAP = 2 * 1024 * 1024
CHECK_SECONDS = 30.0  # how long one process trusts its last look at the token file
BEAT_SECONDS = 60.0
LOCK_WAIT = 0.05

RUN_KINDS = ("worker", "work", "read", "review", "test", "ci", "forge", "other")
CLOUD_OUTCOMES = ("completed", "failed", "interrupted", "cancelled", "clean", "blocked", "passed",
                  "rerun", "unknown", "other")
LINE_REASONS = ("memory_low", "load_high", "test_line_full", "test_places_full",
                "worker_places_full", "other")
WAIT_REASONS = ("merge", "review_loop", "size", "stuck", "merge_conflict", "approval", "question",
                "dependency", "other")
_TOKENS = ("input_tokens", "cached_input_tokens", "output_tokens")
_LANE = {"lane joined": "joined", "lane waiting": "waiting", "lane admitted": "admitted",
         "lane left": "left"}
_WAIT = {"owner wait start": ("start", "owner"), "worker question": ("start", "owner"),
         "owner wait end": ("end", "owner"), "dependency wait start": ("start", "dependency"),
         "dependency wait end": ("end", "dependency")}

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HASH = re.compile(r"[0-9a-f]{32}")
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})")  # as Cloud reads it
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*(/[A-Za-z0-9][A-Za-z0-9._:-]*)?")
_REQUIRED, _OPTIONAL = True, False
# Every key a row may carry, with its rule. Rules: a tuple is a fixed list; the names are below.
_ENVELOPE = {"id": ("uuid", _REQUIRED), "type": (None, _REQUIRED), "at": ("time", _REQUIRED),
             "item": ("hash", _REQUIRED), "story": ("story", _REQUIRED),
             "kind": (("story", "task", "fix"), _REQUIRED), "round": ("from_one", _OPTIONAL)}
_FIELDS: dict[str, dict[str, tuple[Any, bool]]] = {
    "lane": {"lane_id": ("uuid", _REQUIRED), "phase": (tuple(_LANE.values()), _REQUIRED),
             "lane": (("agents", "tests"), _REQUIRED), "run_kind": ("run_kind", _REQUIRED),
             "wait_reason": (LINE_REASONS, _OPTIONAL)},
    "run": {"run_id": ("uuid", _REQUIRED), "phase": (("start", "end"), _REQUIRED),
            "run_kind": ("run_kind", _REQUIRED), "family": ("name", _OPTIONAL),
            "model": ("model", _OPTIONAL), "effort": ("name", _OPTIONAL),
            "outcome": ("outcome", _OPTIONAL), **{key: ("tokens", _OPTIONAL) for key in _TOKENS}},
    "beat": {"run_id": ("uuid", _REQUIRED), "model": ("model", _OPTIONAL),
             **{key: ("tokens", _OPTIONAL) for key in _TOKENS},
             "done": ("count", _OPTIONAL), "total": ("count", _OPTIONAL)},
    "phase": {"phase": (("building", "fixing_findings"), _REQUIRED)},
    "review": {"review_round": ("from_one", _OPTIONAL),
               "outcome": (("clean", "blocked", "failed"), _REQUIRED), "findings": ("count", _REQUIRED)},
    "pr": {"number": ("number", _REQUIRED)},
    "wait": {"wait_id": ("uuid", _OPTIONAL), "phase": (("start", "end"), _REQUIRED),
             "wait_kind": (("owner", "dependency"), _REQUIRED), "reason": (WAIT_REASONS, _OPTIONAL)},
    "finished": {},
}

_log = logging.getLogger("forge.cloud")
_seen: dict[str, Any] = {"at": None, "token_id": None, "bindings": {}}
_beats: dict[str, float] = {}


def config_dir() -> Path:
    """The user's Forge config folder, the same one slack_platform.config_dir() names."""
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / "forge"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "forge"


def token_file() -> Path:
    return config_dir() / "cloud.json"


def ended_file() -> Path:
    """Present once Cloud has refused the token. Only connect and disconnect remove it."""
    return config_dir() / "cloud-needs-connect"


def quiet_file() -> Path:
    """Present once the person disconnected: they have said no, so Forge does not bring Cloud up again."""
    return config_dir() / "cloud-quiet"


def repos_file() -> Path:
    return config_dir() / "cloud-repos.json"


def binding_file(folder: Path) -> Path:
    return folder / "cloud-repo.json"


def spool_file(folder: Path, token_id: str) -> Path:
    return folder / f"cloud-spool-{token_id[:8]}.jsonl"


def sending_file(folder: Path, token_id: str) -> Path:
    return folder / f"cloud-sending-{token_id[:8]}.jsonl"


def flush_file(folder: Path) -> Path:
    return folder / "cloud-flush.json"


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_token() -> dict[str, Any]:
    """The token file, or {} when this machine is not connected or the file is unusable."""
    token = read_json(token_file())
    usable = (isinstance(token.get("token"), str) and isinstance(token.get("base_url"), str)
              and isinstance(token.get("token_id"), str) and _UUID.fullmatch(token["token_id"]))
    return token if usable else {}


def connected() -> str | None:
    """This machine's token id while it is connected, looked at once every CHECK_SECONDS. Never raises."""
    now = time.monotonic()
    if _seen["at"] is None or now - _seen["at"] >= CHECK_SECONDS:
        _seen.update(at=now, token_id=None, bindings={})
        try:
            if os.path.exists(token_file()) and not os.path.exists(ended_file()):
                _seen["token_id"] = read_token().get("token_id")
        except Exception:
            _log.debug("Symphony Cloud token not read", exc_info=True)
    return _seen["token_id"]


def binding(folder: Path, token_id: str) -> dict[str, Any] | None:
    """The checkout's saved match under this sign-in, or None while no sender has resolved it."""
    saved = read_json(binding_file(folder))
    known = saved.get("state") in ("tracked", "untracked") and saved.get("token_id") == token_id
    return saved if known else None


def item_hash(name: str) -> str:
    """Item and story names leave only as this unsalted hash, which Cloud can also compute."""
    return hashlib.sha256(("forge-item:" + name).encode("utf-8")).hexdigest()[:32]


def _run_kind(value: Any) -> str:
    return value if value in RUN_KINDS else "other"


def project(event: dict[str, Any], bound: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The row one local event becomes, or None. Only the keys named here are ever read."""
    name, item = event.get("event"), event.get("item")
    if not isinstance(item, str):
        return None
    match = ITEM.fullmatch(item)
    if match is None:
        return None
    row: dict[str, Any] = {
        "id": event.get("id"), "type": None, "at": event.get("at"), "item": item_hash(item),
        "story": None if match["fix"] else item_hash(match["key"]),
        "kind": "fix" if match["fix"] else "task" if match["task"] else "story"}
    if "round" in event:
        row["round"] = event["round"]
    if name in _LANE:
        row.update(type="lane", lane_id=event.get("lane_id"), phase=_LANE[name],
                   lane="tests" if event.get("kind") == "test" else "agents",
                   run_kind=_run_kind(event.get("kind")))
        if _LANE[name] in ("waiting", "admitted") and "wait_reason" in event:
            row["wait_reason"] = event["wait_reason"] if event["wait_reason"] in LINE_REASONS else "other"
    elif name in ("run start", "run end"):
        start = name == "run start"
        row.update(type="run", run_id=event.get("id" if start else "run_id"),
                   phase="start" if start else "end", run_kind=_run_kind(event.get("kind")))
        _copy(event, row, ("family", "model", "effort") + (() if start else _TOKENS))
        if not start and "outcome" in event:
            row["outcome"] = event["outcome"] if event["outcome"] in CLOUD_OUTCOMES else "other"
    elif name == "progress":
        row.update(type="beat", id=str(uuid.uuid4()), at=event.get("recorded_at"),
                   run_id=event.get("run_id"))
        _copy(event, row, ("model", *_TOKENS, "done", "total"))
    elif name == "work phase":
        row.update(type="phase", phase=event.get("phase"))
    elif name == "review result":
        found = event.get("findings")
        row.update(type="review", review_round=event.get("review_round"), outcome=event.get("outcome"),
                   findings=min(len(found), 1_000_000) if isinstance(found, list) else 0)
    elif name == "pull request published":
        # gh chooses where a pull request opens. A number from another repository is never filed.
        opened_in = event.get("repo")
        if (not bound or bound.get("state") != "tracked" or not isinstance(opened_in, str)
                or opened_in.lower() != f"{bound.get('owner')}/{bound.get('name')}".lower()):
            return None
        row.update(type="pr", number=event.get("number"))
    elif name in _WAIT:
        phase, wait_kind = _WAIT[name]
        row.update(type="wait", phase=phase, wait_kind=wait_kind)
        wait_id = event.get("wait_id") or (event.get("id") if phase == "start" else None)
        if wait_id is not None:
            row["wait_id"] = wait_id
        if phase == "start":
            reason = ("question" if name == "worker question" else "dependency" if wait_kind == "dependency"
                      else str(event.get("reason")).replace(" ", "_"))
            row["reason"] = reason if reason in WAIT_REASONS else "other"
    elif name == "item finished":
        row["type"] = "finished"
    else:
        return None
    return row


def _copy(event: dict[str, Any], row: dict[str, Any], keys: tuple[str, ...]) -> None:
    for key in keys:
        if event.get(key) is not None:
            row[key] = event[key]


def _whole(value: Any, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _passes(rule: Any, value: Any) -> bool:
    if isinstance(rule, tuple):
        return isinstance(value, str) and value in rule
    if rule == "uuid":
        return isinstance(value, str) and bool(_UUID.fullmatch(value))
    if rule == "hash":
        return isinstance(value, str) and bool(_HASH.fullmatch(value))
    if rule == "story":
        return value is None or (isinstance(value, str) and bool(_HASH.fullmatch(value)))
    if rule == "name":
        return isinstance(value, str) and bool(_NAME.fullmatch(value))
    if rule == "model":
        return (isinstance(value, str) and len(value) <= 64 and ".." not in value
                and bool(_MODEL.fullmatch(value)))
    if rule == "run_kind":
        return value in RUN_KINDS
    if rule == "outcome":
        return value in CLOUD_OUTCOMES
    if rule == "tokens":
        return _whole(value, 0, 100_000_000_000)
    if rule == "count":
        return _whole(value, 0, 1_000_000)
    if rule == "from_one":
        return _whole(value, 1, 1_000_000)
    if rule == "number":
        return _whole(value, 1, 2_147_483_647)
    if rule == "time":
        try:
            return (isinstance(value, str) and bool(_TIME.fullmatch(value))
                    and datetime.fromisoformat(value).tzinfo is not None)
        except ValueError:
            return False
    return False


def checked(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """The row as Cloud will accept it, rebuilt from the allow-list, or None when it must be dropped.

    A bad optional value is left out. A bad or missing required value drops the row, so one bad
    row never costs a batch."""
    if row is None or row.get("type") not in _FIELDS:
        return None
    clean: dict[str, Any] = {}
    for key, (rule, required) in {**_ENVELOPE, **_FIELDS[row["type"]]}.items():
        if key == "type":
            clean[key] = row["type"]
        elif key in row and _passes(rule, row[key]):
            clean[key] = row[key]
        elif required:
            return None
    return clean


def rows_for(events: list[dict[str, Any]], bound: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Exactly what these local events would send."""
    return [row for event in events if (row := checked(project(event, bound))) is not None]


@contextmanager
def spool_lock(folder: Path, wait: float = LOCK_WAIT) -> Iterator[bool]:
    """Try for the spool's lock for a moment. Yields whether it was taken; never blocks longer."""
    with (folder / "cloud-spool.lock").open("ab") as lock:
        deadline = time.monotonic() + wait
        taken = _try_lock(lock)
        while not taken and time.monotonic() < deadline:
            time.sleep(0.005)
            taken = _try_lock(lock)
        try:
            yield taken
        finally:
            if taken:
                _unlock(lock)


def note(folder: Path, events: list[dict[str, Any]]) -> None:
    """Spool the rows these just-recorded events become. Never raises and never waits on a network."""
    try:
        token_id = connected()
        if token_id is None:
            return
        now = time.monotonic()
        fresh = []
        for event in events:
            if event.get("event") == "progress":
                run_id = str(event.get("run_id"))
                if now - _beats.get(run_id, -BEAT_SECONDS) < BEAT_SECONDS:
                    continue
                _beats[run_id] = now
            fresh.append(event)
        if not fresh:
            return
        key = str(folder)
        if key not in _seen["bindings"]:
            _seen["bindings"][key] = binding(folder, token_id)
        bound = _seen["bindings"][key]
        if bound is not None and bound["state"] != "tracked":
            return
        rows = rows_for(fresh, bound)
        spool = spool_file(folder, token_id)
        if not rows or (spool.exists() and spool.stat().st_size >= SPOOL_CAP):
            return
        data = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows).encode("utf-8")
        with spool_lock(folder) as taken:
            if taken:
                handle = os.open(spool, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    os.write(handle, data)
                finally:
                    os.close(handle)
    except Exception:  # Cloud is optional: nothing here may fail the command that recorded the event.
        _log.debug("Symphony Cloud spool skipped", exc_info=True)


def waiting_rows(folder: Path, token_id: str) -> list[str]:
    """The exact lines that wait to be sent: the batch in flight first, then the spool."""
    lines: list[str] = []
    for path in (sending_file(folder, token_id), spool_file(folder, token_id)):
        try:
            lines += [line for line in path.read_text(encoding="utf-8").splitlines() if line]
        except OSError:
            pass
    return lines
