"""GitHub reads, quota recovery and admission for check waits."""
import hashlib
import json
import math
import os
import random
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from uuid import uuid4

from forge.git import github_rest, transport
from forge.state import Refused, locks
from forge.state.settings import REFUSALS

wait_for_reset = False  # Shared command setup enables this only for close, merge and land.
CONNECTION_FAILED = 75  # A retryable connection failed even after the read retries.
_SECONDARY_BACKOFF_BASE = 60.0
_SECONDARY_BACKOFF_CAP = 600.0
_SECONDARY_JITTER_FRACTION = 0.05
_SECONDARY_JITTER_CAP = 30.0
_SECONDARY_ATTEMPT_WINDOW = 900.0
_IDENTITY_TTL = 86400.0
_DEFAULT_IDENTITY_TTL = 300.0
_IDENTITY_FAIL_TTL = 60.0


def _gh_host() -> str:
    return (os.environ.get("GH_HOST") or "github.com").strip().lower() or "github.com"


def _gh_hosts_file() -> Path:
    if config := os.environ.get("GH_CONFIG_DIR"):
        return Path(config) / "hosts.yml"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / "GitHub CLI" / "hosts.yml"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "gh" / "hosts.yml"


def _sanitize_key(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]", "_", text).strip("._-") or "default"


def _hosts_yml_user(host: str) -> str | None:
    try:
        text = _gh_hosts_file().read_text(encoding="utf-8")
    except OSError:
        return None
    in_host = False
    host_indent = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if not in_host:
            header = re.match(r'^["\']?([^"\':]+)["\']?:\s*(?:#.*)?$', stripped)
            if header and header.group(1).strip().lower() == host:
                in_host = True
                host_indent = indent
            continue
        if indent <= host_indent:
            break
        match = re.match(r"user:\s*(.+)", stripped)
        if match:
            login = match.group(1).strip().strip("\"'")
            if login:
                return login
    return None


def _credential_key() -> str:
    host = _gh_host()
    prefix = f"{_sanitize_key(host)}-" if host != "github.com" else ""
    if token := os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
        digest = hashlib.sha256(f"{host}\0{token}".encode("utf-8")).hexdigest()[:16]
        return f"{prefix}token-{digest}"
    if login := _hosts_yml_user(host):
        return f"{prefix}user-{_sanitize_key(login)}"
    return f"{prefix}default"


def _github_state_root() -> Path:
    base = os.environ.get("APPDATA" if os.name == "nt" else "XDG_CONFIG_HOME")
    return Path(base or Path.home() / ("AppData/Roaming" if os.name == "nt" else ".config")) / "forge" / "github"


def _user_key(cwd=None) -> str:
    host = _gh_host()
    prefix = f"{_sanitize_key(host)}-" if host != "github.com" else ""
    cred = _credential_key()
    root = _github_state_root()
    root.mkdir(parents=True, exist_ok=True)
    cache = root / "identities.json"
    with locks._one_at_a_time(cache):
        try:
            saved = json.loads(cache.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                saved = {}
        except (OSError, ValueError, TypeError):
            saved = {}
        now = time.time()
        entry = saved.get(cred)
        if isinstance(entry, dict) and isinstance(entry.get("at"), (int, float)):
            user = entry.get("user")
            ttl = (_IDENTITY_FAIL_TTL if user is None
                   else _DEFAULT_IDENTITY_TTL if cred == f"{prefix}default"
                   else _IDENTITY_TTL)
            if 0 <= now - entry["at"] < ttl:
                return user if isinstance(user, str) and user else cred
        resolved = None
        try:
            done = transport.run("gh", "api", "user", cwd=cwd, timeout=15)
            if done.returncode == 0:
                data = json.loads(done.stdout)
                uid = data.get("id") if isinstance(data, dict) else None
                if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0:
                    resolved = f"{prefix}id-{uid}"
        except (Refused, OSError, ValueError, TypeError):
            resolved = None
        saved[cred] = {"user": resolved, "at": now}
        temp = cache.with_suffix(".tmp")
        temp.write_text(json.dumps(saved), encoding="utf-8")
        temp.replace(cache)
        return resolved or cred


def _github_state_dir(cwd=None) -> Path:
    folder = _github_state_root() / _user_key(cwd)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _quota(cwd, fresh=False):
    """One quota lookup per 45 seconds across repos for this GitHub user, including failures."""
    cache = _github_state_dir(cwd) / "github-quota.json"
    with locks._one_at_a_time(cache):
        try:
            saved = json.loads(cache.read_text(encoding="utf-8"))
            # A fresh reading still reuses a lookup that just failed: the endpoint refused us a moment ago.
            if 0 <= time.monotonic() - saved["at"] < 45 and (not fresh or not saved["resources"]):
                return saved["resources"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        done = transport.run("gh", "api", "rate_limit", cwd=cwd, timeout=60)
        try:
            resources = json.loads(done.stdout)["resources"] if done.returncode == 0 else {}
            if not isinstance(resources, dict):
                resources = {}
        except (ValueError, KeyError, TypeError):
            resources = {}
        temp = cache.with_suffix(".tmp")
        temp.write_text(json.dumps({"at": time.monotonic(), "resources": resources}), encoding="utf-8")
        temp.replace(cache)
        return resources


def _numbers(resources):
    """The quota a wait follows: remaining and limit for REST and GraphQL, with each reset time."""
    parts = []
    for label, name in (("REST", "core"), ("GraphQL", "graphql")):
        try:
            quota = resources[name]
            parts.append(f"{label} {quota['remaining']}/{quota['limit']}, resets "
                         + datetime.fromtimestamp(int(quota["reset"]), timezone.utc).strftime("%H:%M:%S UTC"))
        except (KeyError, TypeError, ValueError):
            parts.append(f"{label} unavailable")
    return "; ".join(parts)


def _wait_until(cwd, ready, say, fresh=False, wake=None, stream=None):
    """Shared quota wait: recheck every 15 seconds (the shared lookup is at most 45 seconds old,
    so the quota is read at least once a minute), print the numbers at least every two minutes.
    `wake` gives the monotonic time the wait ends, so the last sleep does not overshoot it."""
    said_at = None
    while True:
        resources = _quota(cwd, fresh)
        fresh = False
        if ready(resources):
            return
        if said_at is None or time.monotonic() - said_at >= 120:
            print(say(resources), file=stream, flush=True)
            said_at = time.monotonic()
        time.sleep(15 if wake is None else max(0, min(15, wake() - time.monotonic())))


@contextmanager
def check_wait(cwd, slot=None, *, poll, item="", write_ci_pool=None):
    """Keep quota admission separate from a borrowed land place."""
    repo_folder = transport.forge_dir(cwd)
    lock_folder = _github_state_dir(cwd)
    held = None
    lent = False
    recorded = False
    wait_id = f"{os.getpid()}-{uuid4().hex}"
    state = {}

    def report_pools(queued_pools, running_pools, unknown_queued, *, active=True):
        nonlocal recorded
        if write_ci_pool is None:
            raise ValueError("Pass write_ci_pool to report CI pools.")
        changed = write_ci_pool(repo_folder, wait_id, item, queued_pools, running_pools,
                                unknown_queued, waiting=active)
        recorded = active
        if changed and slot is not None and getattr(slot, "_pools", False):
            slot("pools")

    def release():
        nonlocal held
        if held is not None:
            locks._unlock(held)
            held.close()
            held = None

    def waiting(value):
        nonlocal lent
        if slot is not None and value != lent:
            if not value:
                release()  # Other land children may hold every land place while waiting for quota.
            lent = value
            slot(value)

    def admit():
        def ready(resources):
            nonlocal held
            limits = []
            for name, per_poll in (("core", 6), ("graphql", 2)):
                # One poll spends about three REST requests (pages and queue recovery) and
                # one GraphQL PR read; the numbers carry a margin of two. FORGE_CHECKS_POLL
                # sets how many polls run each minute.
                try:
                    quota = resources[name]
                    remaining = max(0, int(quota["remaining"]))
                    minutes = max(1, math.ceil((int(quota["reset"]) - time.time()) / 60))
                    # One place stays open while any quota remains. No wait polls faster than
                    # once a second, however FORGE_CHECKS_POLL is set (tests set it to 0.01).
                    limits.append(max(1 if remaining else 0,
                                      int(remaining // (minutes * per_poll * 60 / max(poll, 1)))))
                except (KeyError, TypeError, ValueError):
                    limits.append(1)  # An unavailable quota permits only one wait.
            state["allowed"] = min(limits)
            with locks._one_at_a_time(lock_folder / "github-check-waits"):
                # Renew before each poll. Count every holder, including places
                # above a newly reduced budget, before admitting another wait.
                release()
                paths = sorted(lock_folder.glob("github-check-wait-*.lock"))
                active, free = 0, None
                for path in paths:
                    with path.open("a+b") as candidate:
                        if locks._try_lock(candidate):
                            locks._unlock(candidate)
                            free = path
                        else:
                            active += 1
                state["active"] = active
                if active < state["allowed"]:
                    candidate = (free or lock_folder / f"github-check-wait-{len(paths)}.lock").open("a+b")
                    if locks._try_lock(candidate):
                        held = candidate
                        return True
                    candidate.close()
            return False

        _wait_until(cwd, ready, lambda resources: (
            "Waiting for GitHub API quota before another check wait. " + _numbers(resources)
            + f". Places in use {state['active']}, allowed {state['allowed']}. Checking again each minute."))

    try:
        admit()
        yield admit, waiting, report_pools
    finally:
        if recorded:
            report_pools(set(), set(), False, active=False)
        release()
        waiting(False)


def _parse_retry_after_value(raw: str, now: float) -> float | None:
    value = raw.strip()
    if not value:
        return None
    for candidate in (value, value.rstrip(").,;\"'")):
        if re.fullmatch(r"\d+(?:\.\d+)?", candidate):
            seconds = float(candidate)
            return seconds if seconds > 0 else None
        try:
            dt = parsedate_to_datetime(candidate)
        except (ValueError, TypeError, OverflowError):
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = dt.timestamp() - now
        return delta if delta > 0 else None
    return None


def _retry_after(text: str, now: float | None = None,
                 captured_headers: list[dict[str, str]] | None = None) -> float | None:
    current = time.time() if now is None else now
    for headers in reversed(captured_headers or ()):
        if raw := headers.get("retry-after"):
            if (parsed := _parse_retry_after_value(raw, current)) is not None:
                return parsed
    for _, headers, _ in reversed(response_parts(text)):
        if raw := headers.get("retry-after"):
            if (parsed := _parse_retry_after_value(raw, current)) is not None:
                return parsed
    return None


def _cooldown_path(cwd=None) -> Path:
    return _github_state_dir(cwd) / "github-cooldown.json"


def _read_cooldown(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _write_cooldown(path: Path, data: dict) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    temp.replace(path)


def _normalize_cooldown_map(saved: dict) -> dict[str, dict]:
    result: dict[str, dict] = {}
    for key in ("graphql", "core"):
        if isinstance(saved.get(key), dict):
            result[key] = saved[key]
    if "graphql" not in result and isinstance(saved.get("until"), (int, float)):
        result["graphql"] = {
            "until": saved["until"],
            "attempts": saved.get("attempts", 0),
            "updated_at": saved.get("updated_at", 0.0),
        }
    return result


def _record_cooldown(now: float, *, cwd=None, pool: str = "graphql",
                     retry_after: float | None = None, jitter: bool = True) -> float:
    """Record or reuse the shared secondary rate-limit cooldown for one quota pool."""
    path = _cooldown_path(cwd)
    with locks._one_at_a_time(path):
        pools = _normalize_cooldown_map(_read_cooldown(path))
        saved = pools.get(pool, {})
        existing_until = saved.get("until")
        updated_at = saved.get("updated_at")
        attempts = saved.get("attempts")
        if not isinstance(existing_until, (int, float)):
            existing_until = 0.0
        if not isinstance(updated_at, (int, float)):
            updated_at = 0.0
        if not isinstance(attempts, int) or attempts < 0:
            attempts = 0
        if existing_until > now:
            due = float(existing_until)
            if retry_after is not None and now + retry_after > due:
                due = now + retry_after
                pools[pool] = {"until": due, "attempts": max(1, attempts), "updated_at": now}
                _write_cooldown(path, pools)
            return due
        attempts = attempts + 1 if 0 <= now - updated_at <= _SECONDARY_ATTEMPT_WINDOW else 1
        if retry_after is not None:
            wait = retry_after
        else:
            base = min(_SECONDARY_BACKOFF_CAP, _SECONDARY_BACKOFF_BASE * (2 ** (attempts - 1)))
            extra = random.uniform(0.0, min(_SECONDARY_JITTER_CAP, base * _SECONDARY_JITTER_FRACTION)) if jitter else 0.0
            wait = base + extra
        due = now + wait
        pools[pool] = {"until": due, "attempts": attempts, "updated_at": now}
        _write_cooldown(path, pools)
        return due


def _clear_cooldown(waited_until: float, *, cwd=None, pool: str = "graphql") -> None:
    path = _cooldown_path(cwd)
    if not path.exists():
        return
    cutoff = max(time.time(), waited_until)
    with locks._one_at_a_time(path):
        pools = _normalize_cooldown_map(_read_cooldown(path))
        saved = pools.get(pool, {})
        until = saved.get("until")
        if isinstance(until, (int, float)) and until <= cutoff:
            pools.pop(pool, None)
            if pools:
                _write_cooldown(path, pools)
            else:
                path.unlink(missing_ok=True)


def _sleep_until_wall(due_wall: float, failed_at: float, failed_time: float, message: str, *,
                      stream=None) -> None:
    print(message, file=stream, flush=True)
    wake = failed_at + max(0.0, due_wall - failed_time)
    while True:
        remaining = wake - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(15.0, remaining))


def _active_cooldown_until(cwd=None, pool: str = "graphql") -> float | None:
    root = _github_state_root()
    if not root.is_dir() or not any(root.glob("*/github-cooldown.json")):
        return None
    saved = _normalize_cooldown_map(_read_cooldown(_cooldown_path(cwd))).get(pool, {})
    until = saved.get("until")
    if not isinstance(until, (int, float)) or until <= time.time():
        return None
    return float(until)


def _wait_for_shared_cooldown(cwd=None, pool: str = "graphql") -> float | None:
    until = _active_cooldown_until(cwd, pool=pool)
    if until is None:
        return None
    when = datetime.fromtimestamp(until, timezone.utc).strftime("%H:%M:%S UTC")
    _sleep_until_wall(
        until, time.monotonic(), time.time(),
        f"GitHub rate limit cooldown active. Wait until {when}, then continue.",
        stream=sys.stderr,
    )
    return until


def _wait_for_rate_limit_reset(cwd, name, said="", headers=None):
    failed_at, failed_time = time.monotonic(), time.time()
    retry_after = _retry_after(said, failed_time, captured_headers=headers) if (said or headers) else None
    if retry_after is not None:
        due = _record_cooldown(failed_time, cwd=cwd, pool=name, retry_after=retry_after)
        when = datetime.fromtimestamp(due, timezone.utc).strftime("%H:%M:%S UTC")
        _sleep_until_wall(
            due, failed_at, failed_time,
            f"GitHub rate limit reached. Wait until {when}, then continue.",
            stream=sys.stderr,
        )
        return due

    due, primary, shown = None, False, False  # `due`: wall-clock time the wait ends

    def ready(resources):
        nonlocal due, primary
        try:
            quota = resources[name]
            remaining, reset = int(quota["remaining"]), int(quota["reset"]) + 3
        except (ValueError, KeyError, TypeError, AttributeError):
            remaining, reset = None, 0  # An unavailable lookup still permits the retry backoff.
        if due is None:  # The reading taken just after the failure says which limit it was.
            primary = remaining == 0 and reset > failed_time
            due = reset if primary else _record_cooldown(failed_time, cwd=cwd, pool=name)
        if remaining is None and primary:  # A failed refresh falls back to the one-minute retry.
            primary, due = False, min(due, failed_time + 60)
        # The wall clock may not move with the monotonic one, so count the wait on the latter.
        return bool(primary and remaining) or time.monotonic() - failed_at >= due - failed_time

    def say(resources):
        nonlocal shown
        if shown:
            return f"Still waiting for GitHub API quota: {_numbers(resources)}. Checking again each minute."
        shown = True
        when = datetime.fromtimestamp(due, timezone.utc).strftime("%H:%M:%S UTC")
        return f"{_numbers(resources)}. GitHub rate limit reached. Wait until {when}, then continue."

    _wait_until(cwd, ready, say, fresh=True, stream=sys.stderr,
                wake=lambda: failed_at + due - failed_time)
    return None if primary else due


def _rest_pr_body(body_file: str, cwd, input: str | None) -> str | None:
    if body_file == "-":
        return input
    path = Path(body_file)
    if not path.is_absolute():
        path = Path(cwd or Path.cwd()) / path
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _rest_pr_fallback(args: tuple[str, ...], cwd, *, input: str | None = None) -> tuple[tuple[str, ...], str] | None:
    if len(args) < 5 or args[:2] != ("gh", "pr") or args[2] not in ("merge", "edit"):
        return None
    action, number, options = args[2], args[3], args[4:]
    if not re.fullmatch(r"\d+", number):
        return None
    payload: dict[str, str] = {}
    body_file: str | None = None
    squash = False
    i = 0
    if action == "merge":
        while i < len(options):
            flag = options[i]
            if flag == "--squash":
                squash = True
                i += 1
            elif flag in ("--subject", "--match-head-commit", "--body-file") and i + 1 < len(options):
                value = options[i + 1]
                if flag == "--subject":
                    payload["commit_title"] = value
                elif flag == "--match-head-commit":
                    payload["sha"] = value
                else:
                    body_file = value
                i += 2
            else:
                return None
        if not squash:
            return None
        payload["merge_method"] = "squash"
        if body_file is not None:
            body = _rest_pr_body(body_file, cwd, input)
            if body is None:
                return None
            payload["commit_message"] = body
        return (("gh", "api", "-X", "PUT", f"repos/{{owner}}/{{repo}}/pulls/{number}/merge", "--input", "-"),
                json.dumps(payload))

    while i < len(options):
        flag = options[i]
        if flag in ("--body-file", "--base") and i + 1 < len(options):
            value = options[i + 1]
            if flag == "--base":
                payload["base"] = value
            else:
                body_file = value
            i += 2
        else:
            return None
    if body_file is not None:
        body = _rest_pr_body(body_file, cwd, input)
        if body is None:
            return None
        payload["body"] = body
    if not payload:
        return None
    return (("gh", "api", "-X", "PATCH", f"repos/{{owner}}/{{repo}}/pulls/{number}", "--input", "-"),
            json.dumps(payload))


def _try_rest_pr_fallback(
    fallback: tuple[tuple[str, ...], str],
    cwd,
    *,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str] | None:
    rest_args, rest_payload = fallback
    call_timeout = 60 if timeout is None else timeout
    while True:
        with transport.capture_gh_headers() as headers:
            done = transport.run(*rest_args, cwd=cwd, input=rest_payload, env=env, timeout=call_timeout)
        said = done.stderr + done.stdout
        if not done.returncode:
            return done
        if RATE_LIMITED.search(said):
            _wait_for_rate_limit_reset(cwd, "core", said=said, headers=headers)
            continue
        if _REST_HTTP_ERROR.search(said):
            return done
        return None


def _on_core_rate_limit(cwd, said, headers):
    return _wait_for_rate_limit_reset(cwd, "core", said=said, headers=headers)


def _record_graphql_cooldown(cwd, said="", headers=None, retry_after=None) -> float:
    now = time.time()
    ra = retry_after if retry_after is not None else (_retry_after(said, now, captured_headers=headers) if (said or headers) else None)
    return _record_cooldown(now, cwd=cwd, pool="graphql", retry_after=ra)


def _error_status(text: str) -> int | None:
    match = _REST_HTTP_ERROR.search(text)
    return int(match.group(0).split()[-1]) if match else None


def _run_rest_fallback(args, cwd, write_fallback, *, env=None, timeout=None):
    _wait_for_shared_cooldown(cwd, pool="core")
    if write_fallback is not None:
        return _try_rest_pr_fallback(write_fallback, cwd, env=env, timeout=timeout)
    return github_rest.try_read_fallback(
        args, cwd, env=env, timeout=timeout,
        rate_limited_re=RATE_LIMITED,
        on_core_rate_limit=_on_core_rate_limit,
    )


def _core_cooldown_result(command, core_until: float):
    retry = max(0.0, core_until - time.time())
    done = subprocess.CompletedProcess(command, 1, "", "GitHub REST rate limit cooldown active.\n")
    return done, 429, "", None, retry, False


def _rest_watched_result(rest_done):
    said = rest_done.stderr + rest_done.stdout
    if rest_done.returncode == 0:
        return rest_done, 200, rest_done.stdout, None, None, False
    status = _error_status(said)
    retry = None
    if RATE_LIMITED.search(said):
        retry = _retry_after(said) or 0.0
    return rest_done, status, rest_done.stdout, None, retry, False


def run(args, execute, cwd, *, input=None, env=None, timeout=None):
    if not wait_for_reset or args[1:3] == ("api", "rate_limit"):
        return execute()
    name = "graphql" if args[1:3] == ("api", "graphql") or args[1:2] == ("pr",) else "core"
    write_fallback = _rest_pr_fallback(args, cwd, input=input) if name == "graphql" else None
    has_read_fallback = (name == "graphql" and write_fallback is None
                         and github_rest.parse_read_command(args) is not None)
    has_fallback = write_fallback is not None or has_read_fallback
    if has_fallback and _active_cooldown_until(cwd, pool="graphql") is not None:
        rest_done = _run_rest_fallback(args, cwd, write_fallback, env=env, timeout=timeout)
        if rest_done is not None:
            return rest_done
    waited_until = _wait_for_shared_cooldown(cwd, pool=name)

    while True:
        with transport.capture_gh_headers() as headers:
            done = execute()
        said = done.stderr + done.stdout
        if not done.returncode or not RATE_LIMITED.search(said):
            if waited_until is not None and not done.returncode:
                _clear_cooldown(waited_until, cwd=cwd, pool=name)
            return done
        if has_fallback:
            rest_done = _run_rest_fallback(args, cwd, write_fallback, env=env, timeout=timeout)
            if rest_done is not None:
                _record_graphql_cooldown(cwd, said=said, headers=headers)
                return rest_done
        waited_until = _wait_for_rate_limit_reset(cwd, name, said=said, headers=headers)


DIAL_FAILURE = re.compile(
    r'\b(?:Get|Post|Patch|Put|Delete) "[^"\r\n]+": (?:proxyconnect tcp: )?dial tcp[46]?:')

RATE_LIMITED = re.compile(
    r"\brate limit\b.*\bexceeded\b|\bexceeded\b.*\brate limit\b|\bHTTP\s+429\b", re.I | re.S)
_REST_HTTP_ERROR = re.compile(r"\bHTTP\s+[45]\d\d\b", re.I)
_HTTP = re.compile(r"^HTTP/\S+ (\d{3})[^\n]*\n", re.M)


def response_parts(text):
    """Separate headers from gh's JSON output. A paginated read can have several header blocks."""
    text = text.replace("\r\n", "\n")
    pages = []
    matches = list(_HTTP.finditer(text))
    for index, page in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        # Keep the status line's newline to also handle a response with no headers.
        lines, _, body = text[page.end() - 1:end].partition("\n\n")
        headers = {name.lower(): value.strip() for line in lines.splitlines()
                   for name, sep, value in [line.partition(":")] if sep}
        pages.append((int(page[1]), headers, body))
    return pages or [(None, {}, text)]


def watched_request(cwd, *args):
    """Leave rate scheduling to the shared reader, which sees the response headers."""
    command = ("gh", *args)
    is_pr_read = (len(args) >= 2 and args[:2] in (("pr", "view"), ("pr", "list"))
                  and github_rest.parse_read_command(command) is not None)
    core_handler = _on_core_rate_limit if wait_for_reset else None
    if is_pr_read and _active_cooldown_until(cwd, pool="graphql") is not None:
        if (core_until := _active_cooldown_until(cwd, pool="core")) is not None:
            return _core_cooldown_result(command, core_until)
        rest_done = github_rest.try_read_fallback(
            command, cwd, rate_limited_re=RATE_LIMITED, on_core_rate_limit=core_handler)
        if rest_done is not None:
            return _rest_watched_result(rest_done)
    done = request(command, lambda: transport.run(*command, cwd=cwd, timeout=60))
    pages = response_parts(done.stdout)
    status, headers, _ = pages[-1]
    body = "\n".join(page for _, _, page in pages)
    more = 'rel="next"' in pages[0][1].get("link", "")
    etag = headers.get("etag") if len(pages) == 1 and not more else None
    limited = (status == 429 or status == 403 and (
        "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0")
        or done.returncode and RATE_LIMITED.search(done.stderr + body))
    retry = None
    if limited:
        retry = 0
        if (parsed := _parse_retry_after_value(headers.get("retry-after", ""), time.time())) is not None:
            retry = parsed
        if headers.get("x-ratelimit-remaining") == "0":
            try:
                retry = max(retry, int(headers["x-ratelimit-reset"]) - time.time() + 3)
            except (KeyError, ValueError):
                pass
        if status is None and not retry:
            # gh pr view cannot print headers. Reuse GitHub's quota lookup for those reads.
            pool = "graphql" if args[:2] == ("api", "graphql") or args[0] == "pr" else "core"
            quota = _quota(cwd, fresh=True).get(pool, {})
            try:
                if int(quota["remaining"]) == 0:
                    retry = max(0, int(quota["reset"]) - time.time() + 3)
            except (KeyError, TypeError, ValueError):
                pass
        if is_pr_read:
            _record_graphql_cooldown(cwd, retry_after=retry or None)
            if (core_until := _active_cooldown_until(cwd, pool="core")) is not None:
                return done, status, body, etag, max(retry, core_until - time.time()), more
            rest_done = github_rest.try_read_fallback(
                command, cwd, rate_limited_re=RATE_LIMITED, on_core_rate_limit=core_handler)
            if rest_done is not None:
                return _rest_watched_result(rest_done)
    return done, status, body, etag, retry, more


def pull_batch(cwd, numbers):
    core_handler = _on_core_rate_limit if wait_for_reset else None
    if _active_cooldown_until(cwd, pool="graphql") is not None:
        if (core_until := _active_cooldown_until(cwd, pool="core")) is not None:
            return _core_cooldown_result(("gh", "api", "rest-batch"), core_until)
        rest_done = github_rest.rest_pull_batch(
            cwd, numbers, rate_limited_re=RATE_LIMITED, on_core_rate_limit=core_handler)
        if rest_done is not None:
            return _rest_watched_result(rest_done)
    fields = "number headRefName headRefOid baseRefName mergeable state mergeCommit { oid }"
    pulls = " ".join(f"p{number}: pullRequest(number:{number}) {{ {fields} }}" for number in numbers)
    query = ("query($owner:String!, $name:String!) { repository(owner:$owner, name:$name) { "
             + pulls + " } }")
    result = watched_request(cwd, "api", "graphql", "-F", "owner={owner}", "-F", "name={repo}",
                             "-f", "query=" + query, "--include")
    done, status, body, etag, retry, more = result
    if retry is not None:
        _record_graphql_cooldown(cwd, retry_after=retry or None)
        if (core_until := _active_cooldown_until(cwd, pool="core")) is not None:
            return done, status, body, etag, max(retry, core_until - time.time()), more
        rest_done = github_rest.rest_pull_batch(
            cwd, numbers, rate_limited_re=RATE_LIMITED, on_core_rate_limit=core_handler)
        if rest_done is not None:
            return _rest_watched_result(rest_done)
    return result


def request(args: tuple[str, ...], execute) -> subprocess.CompletedProcess[str]:
    """Retry reads, and writes only when the connection could not be opened."""
    if args[1:3] == ("api", "rate_limit"):
        return execute()  # Cache a failed lookup too; never spend retries on the quota endpoint.
    api = args[1:2] == ("api",)
    read = (args[1:3] in (("pr", "list"), ("pr", "view"), ("pr", "checks"),
                         ("run", "list"), ("run", "view"),
                         ("release", "list"), ("release", "view")))
    if api:
        # gh infers POST from fields; our GraphQL query is a read despite that POST.
        read = (not any(flag in args for flag in ("-f", "-F", "--field", "--raw-field", "--input"))
                or ("graphql" in args and any(re.match(r"query=\s*(?:\{|query\b)", arg)
                                              for arg in args)))
        if "--method" in args or "-X" in args:
            flag = "--method" if "--method" in args else "-X"
            read = args[args.index(flag) + 1].upper() == "GET"
    if not read and not wait_for_reset:
        return execute()
    jq = args[args.index("--jq") + 1] if "--jq" in args else None
    job_log = api and re.fullmatch(r"repos/[^/]+/[^/]+/actions/jobs/\d+/logs", args[-1])
    structured = (api and not job_log) or "--json" in args
    for pause in (1, 2, 4, None):
        done = execute()
        could_not_connect = done.returncode and DIAL_FAILURE.search(done.stderr)
        if not read:
            # An unreadable response could hide a successful write.
            if not could_not_connect or pause is None:
                return done
            time.sleep(pause)
            continue
        said = done.stderr + done.stdout
        pages = response_parts(done.stdout) if "--include" in args else []
        status = pages[-1][0] if pages else None
        if status in (304, 401, 403, 404, 429) or (done.returncode and re.search(
                r"\bHTTP\s+(?:401|403|404|429)\b", said, re.I)):
            return done
        unreadable = False
        if structured and done.returncode == 0:
            text = ("\n".join(body for _, _, body in pages) if pages else done.stdout).strip()
            try:
                if ((jq is None and api and "--paginate" in args and "--slurp" not in args)
                        or (jq is not None and jq.endswith("[]"))):
                    decoder = json.JSONDecoder()
                    while text:
                        _, end = decoder.raw_decode(text)
                        text = text[end:].lstrip()
                elif jq is None:
                    json.loads(text)
                else:
                    unreadable = text.startswith("<")
            except ValueError:
                unreadable = True
        # A subprocess timeout already exhausted the caller's time limit for the read.
        connection_failed = could_not_connect or (done.returncode and any(text in said for text in transport.NETWORK))
        transient = connection_failed or unreadable or (structured and (done.stdout.lstrip().startswith("<")
                                                   or done.stderr.lstrip().startswith("<"))) or (done.returncode and (
            re.search(r"\bHTTP\s+5\d\d\b", said, re.I)
            or re.search(r"\bunexpected EOF\b|\binvalid character\b", said, re.I)
            or "looking for beginning of value" in said
            or "unexpected end of JSON input" in said))
        if not transient:
            return done
        if pause is None:
            return subprocess.CompletedProcess(done.args, CONNECTION_FAILED if connection_failed else 1, "",
                                               REFUSALS["no_github"][0] + "\n")
        time.sleep(pause)
