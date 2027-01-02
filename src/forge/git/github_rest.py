"""GitHub REST API fallbacks for pull request reads when GraphQL is rate-limited or cooling down."""
from __future__ import annotations

import json
import re
import subprocess
from typing import Any, Callable

from forge.git import transport

_SUPPORTED_FIELDS = frozenset({
    "number",
    "state",
    "url",
    "title",
    "body",
    "isDraft",
    "headRefName",
    "headRefOid",
    "baseRefName",
    "baseRefOid",
    "mergedAt",
    "closedAt",
    "createdAt",
    "updatedAt",
    "mergeCommit",
    "mergedBy",
    "author",
    "isCrossRepository",
    "mergeable",
    "mergeStateStatus",
})
_DETAIL_FIELDS = frozenset({"mergeable", "mergeStateStatus", "mergedBy"})
_BATCH_FIELDS = ("number", "headRefName", "headRefOid", "baseRefName", "mergeable", "state", "mergeCommit")
_SIMPLE_JQ = re.compile(r"^\.([A-Za-z_][A-Za-z0-9_]*)$")
_REST_HTTP_ERROR = re.compile(r"\bHTTP\s+[45]\d\d\b", re.I)
_MERGEABLE_MAP = {True: "MERGEABLE", False: "CONFLICTING", None: "UNKNOWN"}
_VALID_STATES = frozenset({"open", "closed", "merged", "all"})
_STATE_RANK = {"OPEN": 0, "MERGED": 1, "CLOSED": 2}
_MAX_HEAD_HYDRATE = 5


def _pr_state(pr: dict[str, Any]) -> str:
    return "MERGED" if pr.get("merged_at") else (pr.get("state") or "").upper()


def _field_value(pr: dict[str, Any], field: str) -> Any:
    if field == "number":
        return pr.get("number")
    if field == "state":
        return _pr_state(pr)
    if field == "url":
        return pr.get("html_url") or pr.get("url") or ""
    if field == "title":
        return pr.get("title") or ""
    if field == "body":
        return pr.get("body") or ""
    if field == "isDraft":
        return bool(pr.get("draft", False))
    if field in ("headRefName", "headRefOid", "baseRefName", "baseRefOid", "isCrossRepository"):
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        if field == "headRefName":
            return head.get("ref") or ""
        if field == "headRefOid":
            return head.get("sha") or ""
        if field == "baseRefName":
            return base.get("ref") or ""
        if field == "baseRefOid":
            return base.get("sha") or ""
        head_repo = head.get("repo") if isinstance(head.get("repo"), dict) else {}
        base_repo = base.get("repo") if isinstance(base.get("repo"), dict) else {}
        head_full = head_repo.get("full_name")
        base_full = base_repo.get("full_name")
        return bool(head_full and base_full and head_full != base_full)
    if field == "mergedAt":
        return pr.get("merged_at")
    if field == "closedAt":
        return pr.get("closed_at")
    if field == "createdAt":
        return pr.get("created_at") or ""
    if field == "updatedAt":
        return pr.get("updated_at") or ""
    if field == "mergeCommit":
        sha = pr.get("merge_commit_sha")
        return {"oid": sha} if sha else None
    if field == "mergedBy":
        mb = pr.get("merged_by")
        return {"login": mb["login"]} if isinstance(mb, dict) and mb.get("login") else None
    if field == "author":
        user = pr.get("user")
        return {"login": user["login"]} if isinstance(user, dict) and user.get("login") else None
    if field == "mergeable":
        return _MERGEABLE_MAP.get(pr.get("mergeable"), "UNKNOWN")
    if field == "mergeStateStatus":
        return (pr.get("mergeable_state") or "unknown").upper()
    return None


def normalize_pr(pr: dict[str, Any], fields: tuple[str, ...] | list[str]) -> dict[str, Any]:
    return {field: _field_value(pr, field) for field in fields}


def _format_jq(value: Any) -> str:
    if value is None:
        return "null\n"
    if isinstance(value, bool):
        return "true\n" if value else "false\n"
    if isinstance(value, str):
        return f"{value}\n"
    if isinstance(value, (int, float)):
        return f"{value}\n"
    return json.dumps(value) + "\n"


def _parse_json_fields(raw: str) -> tuple[str, ...] | None:
    fields = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not fields or any(field not in _SUPPORTED_FIELDS for field in fields):
        return None
    return fields


def parse_read_command(args: tuple[str, ...]) -> dict[str, Any] | None:
    if len(args) < 3 or args[:2] != ("gh", "pr"):
        return None
    action = args[2]
    if action == "view":
        if len(args) < 4:
            return None
        selector = args[3]
        if not selector or selector.startswith("-") or "://" in selector:
            return None
        options = args[4:]
        fields: tuple[str, ...] | None = None
        jq_field: str | None = None
        i = 0
        while i < len(options):
            flag = options[i]
            if flag == "--json" and i + 1 < len(options):
                fields = _parse_json_fields(options[i + 1])
                if fields is None:
                    return None
                i += 2
            elif flag == "--jq" and i + 1 < len(options):
                match = _SIMPLE_JQ.match(options[i + 1].strip())
                if not match:
                    return None
                jq_field = match.group(1)
                i += 2
            else:
                return None
        if fields is None:
            return None
        if jq_field is not None and jq_field not in fields:
            return None
        return {"kind": "view", "selector": selector, "fields": fields, "jq_field": jq_field}

    if action == "list":
        options = args[3:]
        fields = None
        head: str | None = None
        base: str | None = None
        state = "open"
        limit = 30
        i = 0
        while i < len(options):
            flag = options[i]
            if flag == "--json" and i + 1 < len(options):
                fields = _parse_json_fields(options[i + 1])
                if fields is None:
                    return None
                i += 2
            elif flag == "--head" and i + 1 < len(options):
                head = options[i + 1]
                i += 2
            elif flag == "--base" and i + 1 < len(options):
                base = options[i + 1]
                i += 2
            elif flag == "--state" and i + 1 < len(options):
                state = options[i + 1].lower()
                if state not in _VALID_STATES:
                    return None
                i += 2
            elif flag == "--limit" and i + 1 < len(options):
                raw_limit = options[i + 1]
                if not re.fullmatch(r"\d+", raw_limit) or int(raw_limit) <= 0:
                    return None
                limit = int(raw_limit)
                i += 2
            else:
                return None
        if fields is None:
            return None
        if any(field in _DETAIL_FIELDS for field in fields) and not head:
            return None
        return {"kind": "list", "head": head, "base": base, "state": state, "limit": limit, "fields": fields}

    return None


def _parse_json_list(text: str) -> list[dict[str, Any]] | None:
    stripped = text.strip()
    if not stripped:
        return None
    decoder = json.JSONDecoder()
    items: list[dict[str, Any]] = []
    pos = 0
    try:
        while pos < len(stripped):
            value, end = decoder.raw_decode(stripped, pos)
            if not isinstance(value, list):
                return None
            for entry in value:
                if isinstance(entry, list):
                    if not all(isinstance(inner, dict) for inner in entry):
                        return None
                    items.extend(entry)
                elif isinstance(entry, dict):
                    items.append(entry)
                else:
                    return None
            pos = end
            while pos < len(stripped) and stripped[pos].isspace():
                pos += 1
    except ValueError:
        return None
    return items


def _call_rest_api(
    rest_args: tuple[str, ...],
    cwd,
    *,
    env: dict[str, str] | None,
    timeout: float | None,
    rate_limited_re: re.Pattern[str],
    on_core_rate_limit: Callable[[Any, str, list[dict[str, str]]], Any] | None,
) -> tuple[subprocess.CompletedProcess[str] | None, bool]:
    call_timeout = 60 if timeout is None else timeout
    while True:
        with transport.capture_gh_headers() as headers:
            done = transport.run(*rest_args, cwd=cwd, env=env, timeout=call_timeout)
        said = done.stderr + done.stdout
        if done.returncode == 0:
            return done, True
        if rate_limited_re.search(said):
            if on_core_rate_limit is not None:
                on_core_rate_limit(cwd, said, headers)
                continue
            return None, False
        if _REST_HTTP_ERROR.search(said):
            return done, False
        return None, False


def _fetch_single_pr(
    number: int | str,
    cwd,
    *,
    env: dict[str, str] | None,
    timeout: float | None,
    rate_limited_re: re.Pattern[str],
    on_core_rate_limit: Callable[[Any, str, list[dict[str, str]]], Any] | None,
) -> tuple[dict[str, Any] | None, subprocess.CompletedProcess[str] | None]:
    done, ok = _call_rest_api(
        ("gh", "api", f"repos/{{owner}}/{{repo}}/pulls/{number}"),
        cwd, env=env, timeout=timeout,
        rate_limited_re=rate_limited_re, on_core_rate_limit=on_core_rate_limit,
    )
    if not ok:
        return None, done
    try:
        pr = json.loads(done.stdout)
    except (ValueError, TypeError):
        return None, None
    return (pr, None) if isinstance(pr, dict) else (None, None)


def _fetch_branch_pulls(
    branch: str,
    state: str,
    *,
    cwd,
    base: str | None = None,
    per_page: int = 10,
    paginate: bool = False,
    env: dict[str, str] | None,
    timeout: float | None,
    rate_limited_re: re.Pattern[str],
    on_core_rate_limit: Callable[[Any, str, list[dict[str, str]]], Any] | None,
) -> tuple[list[dict[str, Any]] | None, subprocess.CompletedProcess[str] | None]:
    rest_args: list[str] = ["gh", "api"]
    if paginate:
        rest_args.append("--paginate")
    rest_args.extend([
        "repos/{owner}/{repo}/pulls",
        "--method", "GET",
        "--raw-field", f"state={state}",
        "--raw-field", f"per_page={per_page}",
    ])
    if branch:
        head_value = branch if ":" in branch else f"{{owner}}:{branch}"
        rest_args.extend(["--raw-field", f"head={head_value}"])
    if base:
        rest_args.extend(["--raw-field", f"base={base}"])
    done, ok = _call_rest_api(
        tuple(rest_args), cwd, env=env, timeout=timeout,
        rate_limited_re=rate_limited_re, on_core_rate_limit=on_core_rate_limit,
    )
    if not ok:
        return None, done
    parsed = _parse_json_list(done.stdout)
    if parsed is None:
        return None, None
    return parsed, None


def try_read_fallback(
    args: tuple[str, ...],
    cwd,
    *,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    rate_limited_re: re.Pattern[str],
    on_core_rate_limit: Callable[[Any, str, list[dict[str, str]]], Any] | None = None,
) -> subprocess.CompletedProcess[str] | None:
    spec = parse_read_command(args)
    if spec is None:
        return None
    fields: tuple[str, ...] = spec["fields"]
    needs_detail = any(field in _DETAIL_FIELDS for field in fields)

    if spec["kind"] == "view":
        selector: str = spec["selector"]
        if re.fullmatch(r"\d+", selector):
            pr, err = _fetch_single_pr(
                selector, cwd, env=env, timeout=timeout,
                rate_limited_re=rate_limited_re, on_core_rate_limit=on_core_rate_limit,
            )
            if pr is None:
                return err
        else:
            rows, err = _fetch_branch_pulls(
                selector, "open", cwd=cwd, per_page=10, env=env, timeout=timeout,
                rate_limited_re=rate_limited_re, on_core_rate_limit=on_core_rate_limit,
            )
            if rows is None:
                return err
            if not rows:
                rows, err = _fetch_branch_pulls(
                    selector, "all", cwd=cwd, per_page=10, env=env, timeout=timeout,
                    rate_limited_re=rate_limited_re, on_core_rate_limit=on_core_rate_limit,
                )
                if rows is None:
                    return err
            if not rows:
                return subprocess.CompletedProcess(
                    args, 1, "", f'no pull requests found for branch "{selector}"\n'
                )
            pr = min(
                rows,
                key=lambda row: (
                    _STATE_RANK.get(_pr_state(row), 3),
                    -(row.get("number") if isinstance(row.get("number"), int) else 0),
                ),
            )
            if needs_detail and isinstance(pr.get("number"), int):
                hydrated, err = _fetch_single_pr(
                    pr["number"], cwd, env=env, timeout=timeout,
                    rate_limited_re=rate_limited_re, on_core_rate_limit=on_core_rate_limit,
                )
                if hydrated is None:
                    return err
                pr = hydrated
        normalized = normalize_pr(pr, fields)
        jq_field: str | None = spec["jq_field"]
        out = _format_jq(normalized.get(jq_field)) if jq_field is not None else json.dumps(normalized) + "\n"
        return subprocess.CompletedProcess(args, 0, out, "")

    state: str = spec["state"]
    limit: int = spec["limit"]
    head: str | None = spec["head"]
    base: str | None = spec["base"]
    rest_state = "closed" if state == "merged" else state
    paginate = limit > 100 or state == "merged"
    rows, err = _fetch_branch_pulls(
        head or "", rest_state, cwd=cwd, base=base, per_page=100, paginate=paginate,
        env=env, timeout=timeout,
        rate_limited_re=rate_limited_re, on_core_rate_limit=on_core_rate_limit,
    )
    if rows is None:
        return err
    if state == "merged":
        rows = [row for row in rows if row.get("merged_at")]
    rows = rows[:limit]
    if needs_detail:
        if len(rows) > _MAX_HEAD_HYDRATE:
            return None
        hydrated_rows: list[dict[str, Any]] = []
        for row in rows:
            number = row.get("number")
            if not isinstance(number, int):
                hydrated_rows.append(row)
                continue
            hydrated, err = _fetch_single_pr(
                number, cwd, env=env, timeout=timeout,
                rate_limited_re=rate_limited_re, on_core_rate_limit=on_core_rate_limit,
            )
            if hydrated is None:
                return err
            hydrated_rows.append(hydrated)
        rows = hydrated_rows
    payload = [normalize_pr(row, fields) for row in rows]
    return subprocess.CompletedProcess(args, 0, json.dumps(payload) + "\n", "")


def rest_pull_batch(
    cwd,
    numbers,
    *,
    env: dict[str, str] | None = None,
    timeout: float | None = 60,
    rate_limited_re: re.Pattern[str],
    on_core_rate_limit: Callable[[Any, str, list[dict[str, str]]], Any] | None = None,
) -> subprocess.CompletedProcess[str] | None:
    repo_map: dict[str, dict[str, Any]] = {}
    for number in numbers:
        pr, err = _fetch_single_pr(
            number, cwd, env=env, timeout=timeout,
            rate_limited_re=rate_limited_re, on_core_rate_limit=on_core_rate_limit,
        )
        if pr is None:
            if err is not None:
                continue  # Individual HTTP error (e.g. 404): leave just that PR absent.
            return None
        repo_map[f"p{number}"] = normalize_pr(pr, _BATCH_FIELDS)
    return subprocess.CompletedProcess(
        ("gh", "api", "rest-batch"), 0, json.dumps({"data": {"repository": repo_map}}), ""
    )
