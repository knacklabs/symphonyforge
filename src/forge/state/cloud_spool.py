"""What Forge may tell Symphony Cloud: one allow-listed row per local event, kept in a local file.

Standard library only. This module opens no socket and starts no process, so recording an event
never waits on Cloud. It copies named keys only: a local key that is not named here cannot leave.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import stat
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from forge.state import slack_platform
from forge.state.item_records import ITEM
from forge.state.locks import _try_lock, _unlock

# The first release whose recording reaches the spool. A repository pinned below it does not report.
CLOUD_SINCE = "1.2.75"
DEFAULT_URL = "https://symphony.knacklabs.ai"
SPOOL_CAP = 2 * 1024 * 1024
MAX_BATCH_ROWS = 200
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
EFFORTS = ("low", "medium", "high", "xhigh", "max")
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
_MODEL = re.compile(
    r"^(?:"
    r"claude-(?:opus|sonnet|haiku)-\d+(?:[.-]\d+)*(?:-\d{8})?|"
    r"gpt-\d+(?:\.\d+)?(?:-(?:sol|astra|luna|mini|nano|turbo|pro|codex|preview|max|instant))*|"
    r"o[1-9](?:-(?:mini|pro|preview))?|"
    r"gemini-(?:\d+(?:\.\d+)?-(?:pro|flash|flash-lite|ultra)|helium|neon|carbon|hydrogen|argon)"
    r"(?:-(?:preview|exp|lite|pro|flash|high|xhigh|medium|low))*|"
    r"codex(?:-(?:mini|pro|\d+(?:\.\d+)*))?"
    r")$",
    re.I,
)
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
            "model": ("model", _OPTIONAL), "effort": (EFFORTS, _OPTIONAL),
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
_seen: dict[str, Any] = {"at": None, "token_id": None, "token_mtime": None, "bindings": {}}
_beats: dict[str, float] = {}


def config_dir() -> Path:
    """The user's Forge config folder, shared with forge-slack."""
    return slack_platform.config_dir()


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


def flush_file(folder: Path) -> Path:
    return folder / "cloud-flush.json"


def _spool_stem(prefix: str, token_id: str, origin_digest: str | None) -> str:
    if origin_digest:
        return f"{prefix}-{token_id}-{origin_digest[:8]}.jsonl"
    return f"{prefix}-{token_id}.jsonl"


def spool_file(folder: Path, token_id: str, origin_digest: str | None = None) -> Path:
    return folder / _spool_stem("cloud-spool", token_id, origin_digest)


def sending_file(folder: Path, token_id: str, origin_digest: str | None = None) -> Path:
    return folder / _spool_stem("cloud-sending", token_id, origin_digest)


def write_json_private(path: Path, data: dict[str, Any]) -> None:
    """Write JSON atomically with owner-only permissions on POSIX (0600) and Windows (NTFS ACL)."""
    slack_platform.ensure_private_dir(path.parent, allow_existing_posix=True)
    slack_platform.write_private_text(path, "cloud", json.dumps(data, indent=2) + "\n")


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_token() -> dict[str, Any]:
    """The token file, or {} when not connected, unreadable, or not owner-only."""
    path = token_file()
    try:
        with slack_platform.open_private_read(path, binary=False) as stream:
            token = json.load(stream)
    except (OSError, ValueError):
        return {}
    if not isinstance(token, dict):
        return {}
    usable = (isinstance(token.get("token"), str) and isinstance(token.get("base_url"), str)
              and isinstance(token.get("token_id"), str) and bool(_UUID.fullmatch(token["token_id"])))
    return token if usable else {}


def _clear_seen() -> None:
    _seen.update(at=None, token_id=None, token_mtime=None, bindings={})


def connected() -> str | None:
    """This machine's token id while connected. Always checks disconnect/ended sentinels live."""
    try:
        tfile = token_file()
        if not os.path.exists(tfile) or os.path.exists(ended_file()) or os.path.exists(quiet_file()):
            _clear_seen()
            return None
        mtime = os.stat(tfile).st_mtime_ns
    except OSError:
        _clear_seen()
        return None
    now = time.monotonic()
    if _seen["at"] is None or _seen["token_mtime"] != mtime or now - _seen["at"] >= CHECK_SECONDS:
        _seen.update(at=now, token_id=None, token_mtime=mtime, bindings={})
        try:
            _seen["token_id"] = read_token().get("token_id")
        except Exception:
            _log.debug("Symphony Cloud token not read", exc_info=True)
    return _seen["token_id"]


def binding(folder: Path, token_id: str) -> dict[str, Any] | None:
    """The checkout's saved match under this sign-in, or None while no sender has resolved it."""
    saved = read_json(binding_file(folder))
    known = saved.get("state") in ("tracked", "untracked") and saved.get("token_id") == token_id
    return saved if known else None


def origin_hash(origin_url: str) -> str:
    """SHA-256 hex digest identifying a checkout's configured origin remote."""
    return hashlib.sha256(origin_url.strip().encode("utf-8")).hexdigest()


def name_hash(token_id: str, owner: str, name: str) -> str:
    """Token-scoped repository hash matched against GET /api/forge/repos."""
    return hashlib.sha256(f"forge-repo:{token_id}:{owner.lower()}/{name.lower()}".encode("utf-8")).hexdigest()


def item_hash(name: str, key: str = "") -> str:
    """Hash an item or story name; keyed with HMAC-SHA256 when a connection key is provided."""
    if key:
        return hmac.new(key.encode("utf-8"), f"forge-item:{name}".encode("utf-8"),
                        hashlib.sha256).hexdigest()[:32]
    return hashlib.sha256(f"forge-item:{name}".encode("utf-8")).hexdigest()[:32]


def _run_kind(value: Any) -> str:
    return value if value in RUN_KINDS else "other"


def _finding_count(value: Any) -> int:
    if isinstance(value, list):
        return min(len(value), 1_000_000)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return min(value, 1_000_000)
    return 0


def project(event: dict[str, Any], bound: dict[str, Any] | None = None,
            *, key: str | None = None) -> dict[str, Any] | None:
    """The row one local event becomes, or None. Only the keys named here are ever read."""
    name, item = event.get("event"), event.get("item")
    if not isinstance(item, str):
        return None
    match = ITEM.fullmatch(item)
    if match is None:
        return None
    hash_key = str((bound or {}).get("token_id") or "") if key is None else key
    row: dict[str, Any] = {
        "id": event.get("id"), "type": None, "at": event.get("at"),
        "item": item_hash(item, hash_key),
        "story": None if match["fix"] else item_hash(match["key"], hash_key),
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
        row.update(type="review", review_round=event.get("review_round"), outcome=event.get("outcome"),
                   findings=_finding_count(event.get("findings")))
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
        return isinstance(value, str) and len(value) <= 64 and bool(_MODEL.fullmatch(value))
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
    row never costs a batch. Wait starts without a valid reason are rejected."""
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
    if clean["type"] == "wait" and clean.get("phase") == "start" and "reason" not in clean:
        return None
    return clean


def rows_for(events: list[dict[str, Any]], bound: dict[str, Any] | None,
             *, key: str | None = None) -> list[dict[str, Any]]:
    """Exactly what these local events would send."""
    return [row for event in events if (row := checked(project(event, bound, key=key))) is not None]


def _ensure_private_fd(path: Path, handle: int, *, created: bool) -> None:
    """Lock down and verify owner-only permissions on a newly created or reopened file descriptor."""
    if os.name != "nt":
        info = os.fstat(handle)
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(handle, 0o600)
            info = os.fstat(handle)
        slack_platform.private(path, info, stat.S_IFREG, 0o600)
        return
    if created:
        slack_platform.restrict_private_path(path, is_dir=False)
    try:
        slack_platform.private(path, os.fstat(handle), stat.S_IFREG, 0o600)
    except ValueError:
        slack_platform.restrict_private_path(path, is_dir=False)
        slack_platform.private(path, os.fstat(handle), stat.S_IFREG, 0o600)


@contextmanager
def spool_lock(folder: Path, wait: float = LOCK_WAIT) -> Iterator[bool]:
    """Try for the spool's lock for a moment. Yields whether it was taken; never blocks longer."""
    lock_path = folder / "cloud-spool.lock"
    slack_platform.reject_reparse_point(lock_path)
    created = not lock_path.exists()
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "r+b") as lock:
        _ensure_private_fd(lock_path, lock.fileno(), created=created)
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


def _write_all(handle: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(handle, view)
        if written <= 0:
            raise OSError("short write to cloud spool")
        view = view[written:]


def _current_binding(folder: Path, token_id: str) -> dict[str, Any] | None:
    """Read binding with disk-mtime cache invalidation so updates in-process take effect immediately."""
    key = str(folder)
    bpath = binding_file(folder)
    try:
        st = os.stat(bpath)
        stamp: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = None
    cached = _seen["bindings"].get(key)
    if cached is not None and cached[0] == stamp and cached[1] == token_id:
        return cached[2]
    bound = binding(folder, token_id)
    _seen["bindings"][key] = (stamp, token_id, bound)
    return bound


def note(folder: Path, events: list[dict[str, Any]], *, origin: str | None = None) -> bool:
    """Spool the rows these just-recorded events become. Returns True when rows were written.

    Never raises and never waits on a network. Requires a verified current origin hash matching a
    tracked binding in cloud-repo.json; never falls back to a cached binding or token-only spool."""
    try:
        token_id = connected()
        if token_id is None or not isinstance(origin, str) or not origin:
            return False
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
            return False
        bound = _current_binding(folder, token_id)
        if (bound is None or bound.get("state") != "tracked"
                or bound.get("token_id") != token_id or bound.get("origin") != origin):
            _seen["bindings"].pop(str(folder), None)
            return False
        origin_digest = origin
        rows = rows_for(fresh, bound, key=token_id)
        if not rows:
            return False
        spool = spool_file(folder, token_id, origin_digest)
        data = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows).encode("utf-8")
        with spool_lock(folder) as taken:
            if not taken:
                return False
            slack_platform.reject_reparse_point(spool)
            created = not spool.exists()
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            handle = os.open(spool, flags, 0o600)
            try:
                _ensure_private_fd(spool, handle, created=created)
                if os.fstat(handle).st_size >= SPOOL_CAP:
                    return False
                _write_all(handle, data)
                return True
            finally:
                os.close(handle)
    except Exception:  # Cloud is optional: nothing here may fail the command that recorded the event.
        _log.debug("Symphony Cloud spool skipped", exc_info=True)
        return False


def _matching_spools(folder: Path, prefix: str, token_id: str, origin_digest: str | None) -> list[Path]:
    if origin_digest is not None:
        return [folder / _spool_stem(prefix, token_id, origin_digest)]
    exact = f"{prefix}-{token_id}.jsonl"
    head = f"{prefix}-{token_id}-"
    return sorted(
        path for path in folder.glob(f"{prefix}-{token_id}*.jsonl")
        if path.name == exact or path.name.startswith(head)
    )


def waiting_rows(folder: Path, token_id: str, origin_digest: str | None = None) -> list[str]:
    """The exact lines that wait to be sent: batches in flight first, then spool files."""
    lines: list[str] = []
    for prefix in ("cloud-sending", "cloud-spool"):
        for path in _matching_spools(folder, prefix, token_id, origin_digest):
            try:
                lines += [line for line in path.read_text(encoding="utf-8").splitlines() if line]
            except OSError:
                pass
    return lines


def clear_stale_spools(folder: Path, *, keep_token_id: str = "", keep_origin_digest: str = "") -> list[Path]:
    """Delete spool/sending files not matching keep_token_id (and keep_origin_digest when given)."""
    removed: list[Path] = []
    keep_origin_suffix = f"-{keep_origin_digest[:8]}.jsonl" if keep_origin_digest else ""
    for prefix in ("cloud-spool", "cloud-sending"):
        for path in folder.glob(f"{prefix}-*.jsonl"):
            name = path.name
            token_match = bool(keep_token_id) and (
                name == f"{prefix}-{keep_token_id}.jsonl"
                or name.startswith(f"{prefix}-{keep_token_id}-")
            )
            origin_match = (not keep_origin_suffix) or name.endswith(keep_origin_suffix)
            if token_match and origin_match:
                continue
            try:
                path.unlink(missing_ok=True)
                removed.append(path)
            except OSError:
                continue
    return removed


def forget_repo(folder: Path) -> list[Path]:
    """Remove Cloud binding, flush state, and queued rows for one repository.

    Uses os.listdir() rather than Path.glob() because Python 3.11's glob silently swallows
    PermissionError when directory listing is denied (e.g. mode 0300). Returns private data
    files (or the folder itself if unreadable) that could not be removed."""
    remaining: list[Path] = []
    try:
        entries = os.listdir(folder)
    except FileNotFoundError:
        return remaining
    except OSError:
        return [folder]
    private_paths = [
        binding_file(folder),
        flush_file(folder),
        *(
            folder / name
            for name in entries
            if (name.startswith("cloud-spool-") or name.startswith("cloud-sending-"))
            and name.endswith(".jsonl")
        ),
    ]
    for path in private_paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            remaining.append(path)
    try:
        (folder / "cloud-spool.lock").unlink(missing_ok=True)
    except OSError:  # Windows keeps a lock file a live sender holds; private rows still go
        pass
    return remaining
