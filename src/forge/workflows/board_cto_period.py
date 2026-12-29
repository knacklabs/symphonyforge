"""Period selection, weekly trend buckets, and heaviest merges for the CTO board."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from forge.workflows import (
    board_merge_usage,
    board_reads,
    board_trends,
    repo_runtime as repo,
    time_records,
)

Item = dict[str, Any]


def _utc_day(label: Any) -> datetime | None:
    if isinstance(label, str) and len(label) == 10:
        try:
            return datetime.fromisoformat(f"{label}T00:00:00+00:00")
        except ValueError:
            return None
    return board_reads._when(label)


def _period_rows(
    ordered: list[Item],
    days: int | None,
    last: int,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
) -> tuple[list[Item], list[Item], tuple[datetime, datetime] | None, tuple[datetime, datetime] | None]:
    if date_from and date_to:
        start_day = datetime.fromisoformat(f"{date_from}T00:00:00+00:00").date()
        end_day = datetime.fromisoformat(f"{date_to}T00:00:00+00:00").date()
        span_days = (end_day - start_day).days + 1
        cur_start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=timezone.utc)
        cur_end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=timezone.utc) + timedelta(days=1)
        prior_start = cur_start - timedelta(days=span_days)
    elif days is not None:
        now = board_reads._when(repo.now()) or datetime.now(timezone.utc)
        end_day = now.astimezone(timezone.utc).date()
        start_day = end_day - timedelta(days=days - 1)
        cur_start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=timezone.utc)
        cur_end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=timezone.utc) + timedelta(days=1)
        prior_start = cur_start - timedelta(days=days)
    else:
        return ordered[:last], [], None, None
    current = [
        row for row in ordered
        if (merged := board_reads._when(row.get("merged_at"))) is not None and cur_start <= merged < cur_end
    ]
    prior = [
        row for row in ordered
        if (merged := board_reads._when(row.get("merged_at"))) is not None and prior_start <= merged < cur_start
    ]
    return current, prior, (cur_start, cur_end), (prior_start, cur_start)


def _inventory_covers_bounds(inventory: Item | None, start: datetime, end: datetime) -> tuple[bool, list[Item]]:
    weeks = inventory.get("weeks") if isinstance(inventory, dict) else None
    if not isinstance(weeks, list) or not weeks:
        return False, []
    parsed: list[tuple[datetime, datetime, Item]] = []
    for week in weeks:
        if not isinstance(week, dict):
            continue
        w_start = _utc_day(week.get("start"))
        if w_start is None:
            continue
        parsed.append((w_start, w_start + timedelta(days=7), week))
    if not parsed:
        return False, []
    overlapping = [entry for entry in parsed if entry[1] > start and entry[0] < end]
    if not overlapping:
        return False, []
    if any(entry[2].get("complete") is not True for entry in overlapping):
        return False, [entry[2] for entry in overlapping]
    min_start = min(entry[0] for entry in overlapping)
    max_end = max(entry[1] for entry in overlapping)
    return (min_start <= start and max_end >= end), [entry[2] for entry in overlapping]


def _period_pace(
    inventory: Item | None,
    selected: list[Item],
    pr_records: dict[str, Item],
    cur_bounds: tuple[datetime, datetime] | None,
    pace: Item,
) -> tuple[int | None, float | None, int | None, dict[str, int] | None, bool, list[Item] | None]:
    """Compute shipped PR count, gated_pct, active_devs, merge_mix, completeness, and merged PRs for one period."""
    if cur_bounds is None:
        return (
            pace["shipped_total"],
            pace["gated_pct"],
            pace["active_devs"],
            pace["merge_mix"],
            bool(pace["trends_incomplete"]),
            None,
        )
    start, end = cur_bounds
    covered, overlapping = _inventory_covers_bounds(inventory, start, end)
    if covered:
        seen: set[str] = set()
        period_prs: list[Item] = []
        mix = {"parts": 0, "fixes": 0, "stories": 0, "outside_forge": 0}
        authors: set[str] = set()
        through = 0
        total = 0
        for week in overlapping:
            for pr in week.get("prs") or []:
                if not isinstance(pr, dict) or pr.get("state", "MERGED") != "MERGED":
                    continue
                merged_at = board_reads._when(pr.get("mergedAt"))
                if merged_at is None or not (start <= merged_at < end):
                    continue
                dedupe = str(pr.get("number") or pr.get("headRefName") or "")
                if dedupe and dedupe in seen:
                    continue
                if dedupe:
                    seen.add(dedupe)
                period_prs.append(pr)
                total += 1
                author = pr.get("author") if isinstance(pr.get("author"), dict) else {}
                ident = str(author.get("login") or author.get("name") or "").strip().casefold()
                if ident:
                    authors.add(ident)
                if board_trends.through_forge(pr):
                    through += 1
                    branch = str(pr.get("headRefName") or "")
                    if branch.startswith("story/"):
                        mix["stories"] += 1
                    elif branch.startswith("fix/"):
                        mix["fixes"] += 1
                    elif branch.startswith("task/"):
                        mix["parts"] += 1
                    else:
                        mix["outside_forge"] += 1
                else:
                    mix["outside_forge"] += 1
        gated_pct = round(100.0 * through / total, 1) if total > 0 else None
        return total, gated_pct, len(authors), mix, False, period_prs
    has_incomplete_overlap = any(w.get("complete") is not True for w in overlapping)
    authors = set()
    for row in selected:
        branch = str(
            row.get("branch")
            or (f"fix/{row['id']}" if row.get("kind") == "fix" else f"task/{str(row['id']).replace('/', '-')}")
        )
        pr_author = (pr_records.get(branch) or {}).get("author")
        if not isinstance(pr_author, dict):
            pr_author = {}
        ident = str(
            pr_author.get("login")
            or row.get("started_by_login")
            or row.get("developer_login")
            or pr_author.get("name")
            or row.get("owner")
            or ""
        ).strip().casefold()
        if ident:
            authors.add(ident)
    return (
        None if has_incomplete_overlap else len(selected),
        None,
        None if has_incomplete_overlap else (len(authors) if authors else pace["active_devs"]),
        None,
        has_incomplete_overlap,
        None,
    )


def _period_weekly_trends(
    inventory: Item | None,
    cur_bounds: tuple[datetime, datetime] | None,
) -> Item | None:
    """Build weekly stacked throughput buckets covering only the selected period."""
    if cur_bounds is None or not isinstance(inventory, dict):
        return None
    start, end = cur_bounds
    _, overlapping = _inventory_covers_bounds(inventory, start, end)
    if not overlapping:
        return None
    if all(w.get("complete") is not True for w in overlapping) and not any(w.get("prs") for w in overlapping):
        return None
    ordered_weeks = sorted(
        (w for w in overlapping if _utc_day(w.get("start")) is not None),
        key=lambda w: str(w.get("start") or ""),
    )
    if not ordered_weeks:
        return None
    week_labels: list[str] = []
    team_buckets: list[Item | None] = []
    people_map: dict[str, Item] = {}
    for idx, week in enumerate(ordered_weeks):
        w_label = str(week.get("start") or "")[:10]
        week_labels.append(w_label)
        if week.get("complete") is not True:
            team_buckets.append(None)
            continue
        through = 0
        around = 0
        seen: set[str] = set()
        for pr in week.get("prs") or []:
            if not isinstance(pr, dict) or pr.get("state", "MERGED") != "MERGED":
                continue
            merged_at = board_reads._when(pr.get("mergedAt"))
            if merged_at is None or not (start <= merged_at < end):
                continue
            dedupe = str(pr.get("number") or pr.get("headRefName") or "")
            if dedupe and dedupe in seen:
                continue
            if dedupe:
                seen.add(dedupe)
            is_forge = board_trends.through_forge(pr)
            if is_forge:
                through += 1
            else:
                around += 1
            who = board_trends.person(pr.get("author"))
            key = str(who.get("login") or who.get("name") or "").strip().casefold()
            if key:
                entry = people_map.setdefault(key, {
                    "name": who.get("name") or who.get("login") or key,
                    "login": who.get("login"),
                    "through": {},
                    "around": {},
                })
                bucket = entry["through"] if is_forge else entry["around"]
                bucket[idx] = bucket.get(idx, 0) + 1
        team_buckets.append({"through": through, "around": around})
    people_rows: list[Item] = []
    for entry in sorted(people_map.values(), key=lambda p: (str(p["name"]).casefold(), str(p["login"] or "").casefold())):
        people_rows.append({
            "name": entry["name"],
            "login": entry["login"],
            "weeks": [
                None if team_buckets[i] is None else {
                    "through": entry["through"].get(i, 0),
                    "around": entry["around"].get(i, 0),
                }
                for i in range(len(week_labels))
            ],
        })
    return {"weeks": week_labels, "team": team_buckets, "people": people_rows}


def _period_heaviest_merges(
    inventory: Item | None,
    cur_bounds: tuple[datetime, datetime] | None,
) -> Item | None:
    """Group heaviest merges strictly within [start, end) without relying on board_merge_usage.facts(start=...)."""
    if not inventory or cur_bounds is None:
        return None
    start, end = cur_bounds
    covered, overlapping = _inventory_covers_bounds(inventory, start, end)
    if not overlapping:
        return None
    if all(w.get("complete") is not True for w in overlapping) and not any(w.get("prs") for w in overlapping):
        return None
    groups: dict[str | None, list] = {}
    seen: set[int] = set()
    partial = not covered
    for week in overlapping:
        if not week.get("complete") and (w_start := time_records.when(week.get("start"))):
            partial |= w_start < end and start < w_start + timedelta(weeks=1)
        for pr in week.get("prs") or []:
            number = pr.get("number")
            if (type(number) is not int or number in seen or pr.get("state") != "MERGED"
                    or not (at := time_records.when(pr.get("mergedAt"))) or not (start <= at < end)):
                continue
            seen.add(number)
            for model, index, row in board_merge_usage._reports(pr.get("body") or ""):
                row.update(title=pr.get("title"), url=pr.get("url"))
                groups.setdefault(model, []).append(((-row["tokens"], -at.timestamp(), -number, index), row))
    return {"partial": partial, "groups": [
        {"model": model, "rows": [row for _, row in sorted(groups[model], key=lambda entry: entry[0])[:10]]}
        for model in sorted(groups, key=lambda name: (name is None, (name or "").casefold(), name or ""))
    ]}
