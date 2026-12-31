"""Finished item totals for the board's on-demand UTC date range."""
from __future__ import annotations

import copy
import functools
import json
import os
import re
import statistics
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from forge import __version__
from forge.workflows import repo_runtime as repo
from forge.workflows import (
    approval, board_facts, board_graph, board_reads, codex, item_time, item_usage,
    lane_state as machine, native, plan_scope, releases, review_cause,
    status_facts, story, task, time_records,
)
from forge.workflows.board_reads import (
    STATE, STATUS, _checks, _day, _display_names, _event_history, _machine_history,
    _machine_prs, _read, _read_rounds, _rollup, _stage_seconds, _starters, _step,
    _steps, _when, active_runs, repo_root,
)

Item = dict[str, Any]
_IGNORED_FORGE_FILES = re.compile(
    r"(-cache\.json|-cache\.lock|^test-results-.*\.txt|^known-issues-pr-\d+\.json|"
    r"^check-wait-.*\.(?:json|guard)|^github-check-wait-.*\.lock|"
    r"^(?:work-intake|land|test)-.*\.log|prs-week-[\d-]+\.json|viewer-login\.json|"
    r"known-issues\.json|board-snapshot\.json|\.guard|\.tmp|\.new)$"
)
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")


def _branch_owner(ref: str, story_keys: set[str], fix_slugs: set[str],
                  custom: dict[str, str]) -> str | None:
    if owner := custom.get(ref):
        return owner
    short = ref.removeprefix("refs/heads/").removeprefix("refs/remotes/origin/").removeprefix("origin/")
    if owner := custom.get(short):
        return owner
    if short.startswith("fix/"):
        slug = short[4:]
        return slug if slug in fix_slugs else None
    if short.startswith("story/"):
        key = short[6:]
        return key if key in story_keys else None
    if short.startswith("task/"):
        parts = short[5:].split("-")
        for end in range(len(parts) - 1, 0, -1):
            candidate = "-".join(parts[:end])
            if candidate in story_keys:
                return candidate
    return None


def _forge_file_owners(rel: str, all_owns: set[str]) -> list[str]:
    parts = rel.split("/")
    if parts[0] == "threads" and len(parts) >= 3:
        kind = parts[1]
        if kind == "task" and parts[2] in all_owns:
            return [parts[2]]
        if kind in ("fix", "read", "story"):
            stem = Path(parts[2]).stem
            if stem in all_owns:
                return [stem]
    if parts[0] in ("approvals", "ready") and len(parts) >= 2:
        stem = Path(parts[1]).stem
        if stem in all_owns:
            return [stem]
    if rel.startswith("approval-offered-") and rel.endswith(".txt"):
        key = rel.removeprefix("approval-offered-").removesuffix(".txt")
        if key in all_owns:
            return [key]
    return [token for token in dict.fromkeys(_TOKEN_RE.findall(rel)) if token in all_owns]


def _repo_name(root: str) -> str:
    """Hosted origin repository name when available, otherwise the main worktree folder name."""
    fallback = Path(root).name
    done = repo.run("git", "remote", "get-url", "origin", cwd=Path(root))
    if done.returncode != 0:
        return fallback
    origin = done.stdout.strip()
    if not origin or Path(origin).is_absolute() or re.match(r"^[A-Za-z]:[\\/]", origin):
        return fallback
    if "://" not in origin:
        host, colon, path = origin.partition(":")
        if not colon or not host or "/" in host or "\\" in host:
            return fallback
        origin = f"ssh://{host}/{path}"
    parsed = urlsplit(origin)
    if parsed.scheme not in ("https", "http", "ssh", "git") or not parsed.hostname:
        return fallback
    parts = [part for part in parsed.path.strip("/").removesuffix(".git").split("/") if part]
    return parts[-1] if parts else fallback


def report(top: Path, query: dict[str, list[str]], *,
           load_summary: Any | None = None) -> Item:
    preset = query.get("preset", [""])[0]
    end = board_reads._when(repo.now()).date()
    start = None
    if preset == "custom":
        first, last = query.get("from", [""])[0], query.get("to", [""])[0]
        try:
            start, end = date.fromisoformat(first), date.fromisoformat(last)
        except ValueError:
            return {"error": "Enter both dates in YYYY-MM-DD format."}
        if (first, last) != (start.isoformat(), end.isoformat()) or start > end:
            return {"error": "Enter dates in YYYY-MM-DD format with the earlier date first."}
    elif preset in ("last-7-days", "last-30-days"):
        start = end - timedelta(days=6 if preset == "last-7-days" else 29)
    elif preset != "this-release":
        return {"error": "Choose a date range."}

    if load_summary is not None:
        view, sources, history = load_summary()
    else:
        history = board_reads._machine_history(top)
        sources = {}
        view = machine_board(top, history, trim=False, summary=True, time_sources=sources)
    incomplete = False
    if not start and view["releases"]:
        tagged = board_reads._when(releases.latest_date(top, view["releases"]))
        if tagged:
            start = tagged.date()
        else:
            incomplete = True

    def lookup(*args: str) -> dict[str, Item]:
        nonlocal incomplete
        rows = board_facts._listing(top, "merged", *args, fields="headRefName,mergedAt,body")
        if rows is None or len(rows) >= 1000:
            incomplete = True
        return {row["headRefName"]: row for row in rows or [] if isinstance(row.get("headRefName"), str)}

    prs = lookup("--search", f"merged:{start or '*'}..{end}")
    parents = view["items"]
    completed = {}
    merged_at_by_key: dict[str, Any] = {}
    for parent in parents:
        for row in [parent, *parent["children"]]:
            key = row["id"]
            _, branch, _ = sources[key]
            merged_at = (prs.get(branch, {}).get("mergedAt") if row["kind"] != "story" else None) or row.get("merged_at")
            merged_at_by_key[key] = merged_at
            if at := board_reads._when(merged_at):
                completed[key] = at
    if start is None:
        start = min((at.date() for at in completed.values()), default=end)
    selected = {key for key, at in completed.items() if start <= at.date() <= end}
    events = board_reads._event_history(top)[1]
    timings: dict[str, list[Item]] = {}
    for timing in time_records.read(top, "timings"):
        timings.setdefault(timing.get("item"), []).append(timing)

    def account(row: Item) -> Item:
        nonlocal incomplete
        key = row["id"]
        state, branch, body = sources[key]
        if row["kind"] != "story":
            state = {**state, "status": "merged"}
            # A selected story owns all its parts, even outside the requested dates.
            if key not in selected and branch not in prs and not body:
                prs.update(lookup("--head", branch))
            if repo.state_path(key) in history["states"] and not (prs.get(branch, {}).get("body") or body):
                incomplete = True
        pr = prs.get(branch, {})
        return time_records.combined(top, key, state, pr.get("body") or body,
            events=events.get(key, []), timings=timings.get(key, []),
            ended_at=pr.get("mergedAt") or merged_at_by_key.get(key))

    items = []
    counts = dict.fromkeys(("story", "task", "fix"), 0)
    seconds = dict.fromkeys(item_time.CAUSES, 0)
    missing = 0
    for parent in parents:
        for row in [parent] if parent["id"] in selected else parent["children"]:
            if row["id"] not in selected:
                continue
            data = account(row)
            elapsed = data["item_time"]
            if row["kind"] == "story":
                notes = board_reads._read(top, history["landed"], f"plans/{row['id']}.read.md", history)
                reads = board_facts.read_history(notes, history["past notes"])
                elapsed = item_time.story_account([data, *map(account, row["children"])], reads,
                                                  end=completed[row["id"]])
            counts[row["kind"]] += 1
            if elapsed["total_seconds"] is None:
                missing += 1
            else:
                for cause, value in elapsed["seconds"].items():
                    seconds[cause] += value
            items.append({**{field: row[field] for field in ("id", "kind", "title")},
                          "merged_at": merged_at_by_key.get(row["id"]), "item_time": elapsed})
    items.sort(key=lambda row: row["id"])
    items.sort(key=lambda row: completed[row["id"]], reverse=True)
    return {"from": str(start), "to": str(end), "seconds": seconds, "total_seconds": sum(seconds.values()),
            "counts": counts, "items": items, "incomplete": incomplete, "missing_elapsed_count": missing}


@repo.command_cache(snapshot=True)
def machine_board(top: Path, history: Item | None = None, trim: bool = True, cache: Item | None = None,
                  reads: tuple[Any, Any] | None = None, *, summary: bool = False,
                  time_sources: dict[str, tuple[Item, str, str]] | None = None,
                  row_authors: dict[str, tuple[str | None, str | None]] | None = None) -> Item:
    """Stories and fixes, with tasks one level down. No invented run times or occurrence ids.
    `trim` leaves out work finished more than seven days ago; the page keeps it. With the live page's
    `cache`, only rows whose inputs changed are derived again, listed in `cache["rebuilt"]`."""
    from forge.workflows import workqueue
    from forge.workflows import board_item_time_rows as rows, escapes, known_issues, nextstep, releases, time_records
    from forge.workflows import release_forecast

    snapshot = _when(repo.now())
    lanes = item_time.live_lanes(top)
    repo.forge_dir(top)
    repo.default_branch(top)
    trees = story.worktrees(top)
    configuration = functools.cache(lambda path: nextstep._report_config(path, {}))
    ctx = rows.collect_board_context(top, history, trim, reads, trees)
    history, landed, completed = ctx["history"], ctx["landed"], ctx["completed"]
    best, merged, tips = ctx["best"], ctx["merged"], ctx["tips"]
    readiness: dict[str, Item] = {}
    person_waits: dict[str, list[Item]] = {}
    owners: dict[str, Any] = {}

    @functools.cache
    def story_read(key: str) -> tuple[str, Item]:
        """A story's plan read and task rows: the same for the story and each of its parts."""
        where = landed if key in completed else story.plan_ref(top, key, history)  # finished: the landed plan
        if where == f"story/{key}":
            where = trees.get(where) or where
        notes = _read(top, where, f"plans/{key}.read.md", history)
        plan = story._plan(top, key, landed if key in completed else None, history)
        owners[key] = task.owner(plan)
        assignments = task.rows(task.sections(plan))
        if not story._record(notes)[0]:
            return "none", assignments
        text = _read(top, where, f"plans/{key}.md", history)
        digest = repo.blob_hash(text)
        try:
            story.gate(key, f"plans/{key}.md", notes, digest, text, top)
            return "passed", assignments
        except repo.Refused:
            return "blocked", assignments

    people = "" if cache is None else repo.blob_hash(json.dumps(sorted(map(str, ctx["names"].items()))))
    starters = {} if cache is None else _starters(top)
    buckets = (rows.build_owner_cache_indexes(
        top, cache, ctx, lanes, branch_owner_fn=_branch_owner,
        forge_file_owners_fn=_forge_file_owners, ignored_files_re=_IGNORED_FORGE_FILES)
        if cache is not None else {})

    @functools.cache
    def owner_digest(own: str) -> str:
        """Hash an owner's shared collections once so multi-task stories stay O(N)."""
        return repo.blob_hash(json.dumps([
            buckets["local"].get(own, ()), buckets["docs"].get(own, ()), completed.get(own),
            buckets["people"].get(own, ()), buckets["tips"].get(own, ()), buckets["by_branch"].get(own, ()),
            buckets["merged"].get(own, ()), buckets["dates"].get(own, ()), buckets["best"].get(own, ()),
            buckets["by_item"].get(own, ()), buckets["timings"].get(own, ()), buckets["files"].get(own, ()),
            buckets["lanes"].get(own, ()),
        ], sort_keys=True, default=str))

    def row(item: str, kind: str, title: str, state: Item, where: Path | str) -> Item:
        own = item.split("/")[0]
        observed = readiness.get(own, {}).get("dependency_events", {}).get(item)
        if cache is None:
            return rows.derive_row(
                top, item, kind, title, state, where, observed, ctx, summary=summary, cache=cache,
                snapshot=snapshot, configuration=configuration, story_read=story_read, owners=owners,
                readiness=readiness, person_waits=person_waits, time_sources=time_sources, row_authors=row_authors)
        inputs = json.dumps([
            observed, item, kind, title, state, str(where),
            tips.get(str(where)) if where != landed else None,
            tips.get(landed) if kind == "story" else None,
            starters.get(repo.state_path(item)), people, owner_digest(own)], sort_keys=True, default=str)
        kept, inputs = cache["rows"].get(item), repo.blob_hash(inputs)
        if kept and kept[0] == inputs:
            made, ready, waits, owner = copy.deepcopy(kept[1])
            if owner is not None:  # the story's owner, which its unstarted parts read after the rows
                owners.setdefault(own, owner)
            if facts := made.get("accounting_facts"):
                made.update(item_time.account(top, item, *facts[:3], now=snapshot, ended_at=None,
                                              summary=facts[3], dependency_phase=item_time.dependency_phase(item, readiness)))
            if made["idle_since"] and (now := _when(repo.now())) and _when(made["idle_since"]):
                made["idle_seconds"] = max(0, (now - _when(made["idle_since"])).total_seconds())
                made["stalled"] = made["idle_seconds"] > 86400
        else:
            made = rows.derive_row(
                top, item, kind, title, state, where, observed, ctx, summary=summary, cache=cache,
                snapshot=snapshot, configuration=configuration, story_read=story_read, owners=owners,
                readiness=readiness, person_waits=person_waits, time_sources=time_sources, row_authors=row_authors)
            ready, waits = readiness.get(item), person_waits.get(item)
            cache["rebuilt"].append(item)
            running = made["worker"] or made["tests"] or made["activity"]["status"] == "running"
            kept = [made, ready, waits, owners.get(own)]
            cache["rows"][item] = None if running else (inputs, copy.deepcopy(kept))
        if ready is not None:
            readiness[item] = ready
        if waits is not None:
            person_waits[item] = waits
        return made

    items, maps, team, recent = rows.assemble_items_and_maps(
        top, ctx, row, summary=summary, snapshot=snapshot, owners=owners,
        readiness=readiness, person_waits=person_waits)
    time_records.save_body_validation(top)
    root = repo_root(top)
    return {"version": __version__, "repo_root": root, "repo_name": _repo_name(root),
            **({} if summary else {"daily_start_to_merge": time_records.daily_median(list(items.values()), viewer=ctx["viewer"])}),
            **releases.collect(top, history, maps, items, ctx["tag_refs"]),
            **release_forecast.collect(top, history, maps, items, completed),
            "known_issues": known_issues.collect(top, {
                "/".join(filter(None, (match["key"] or match["fix"], match["task"]))): (state, where)
                for rel, state, where in (
                    [(rel, state, where) for rel, (state, where) in best.items() if rel not in merged]
                    + [(rel, state, where) for rel, state, where in history["copies"] if where == landed])
                if (match := STATE.fullmatch(rel))}, landed),
            "viewer": ctx["viewer"], "signoff": nextstep.signoff(top, configuration(top)),
            "items": list(items.values()),
            "queue": workqueue.rows(top, history, ctx["github"], ctx["prs"],
                                    any(entry["reason"] == "failed run" for entry in team["needs_you"])),
            "dependency_maps": maps, "team": team, "events": recent,
            "review_repeats": review_cause.summary(ctx["recorded"], ctx["timings"]),
            "escapes": escapes.collect(top, history),
            "lanes": machine.view(read_only=True), "machine": machine.load()}
