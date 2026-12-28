"""Executive CTO summary and deterministic quality retrospective for the board."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import statistics
from typing import Any

from forge.workflows import (
    backfill,
    board_cto_metrics,
    board_cto_people,
    board_facts,
    board_merge_usage,
    board_reads,
    board_trends,
    item_usage,
    owner_touches,
    repo_runtime as repo,
    run_usage,
    story,
    time_records,
    usage_rates,
)
from forge.workflows.board_cto_metrics import (
    _BILLABLE_TOKEN_FIELDS,
    _billable_tokens,
    _blocking_findings,
    _build_ai_cost,
    _count_ci_failures,
    _has_measured_billable_tokens,
    _has_non_failed_ai_review,
    _human_touch_count,
    _is_non_ai_review,
    _is_num,
    _item_usage_summary,
    _model_billing,
    _pct_delta,
    _single_review_outcome,
    _story_finished_at,
    _story_metrics,
    _story_read_usage,
    _time_split_pct,
    _usage_groups,
)

Item = dict[str, Any]

CATEGORIES: tuple[str, ...] = (
    "Test / proof",
    "Not done / scope",
    "Simpler / over-engineering",
    "Correctness / bug",
    "Docs / sync",
    "Other",
)

_CATEGORY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Test / proof", re.compile(r"\b(test\w*|unproven|proof|fixture\w*|assert\w*|coverage|flak\w*|mock\w*|stub\w*)\b", re.I)),
    ("Not done / scope", re.compile(r"\b(not done|scope\w*|missing|omit\w*|incomplete|unimplemented|criteri(?:on|a)|done when|out of scope|remaining)\b", re.I)),
    ("Simpler / over-engineering", re.compile(r"\b(simpl\w*|over-?engineer\w*|unneeded|unnecessary|dead code|unused|duplicat\w*|bloat\w*|complex\w*|cleanup|redundant\w*)\b", re.I)),
    ("Docs / sync", re.compile(r"\b(docs?|documentation|readme|skill\.md|brief\.md|sync\w*|release notes|changelog|comment\w*|wording|copy)\b", re.I)),
    ("Correctness / bug", re.compile(
        r"\b(bugs?|broken|wrong|fail\w*|error\w*|crash\w*|deadlock\w*|races?|leak\w*|corrupt\w*|invalid|"
        r"regress\w*|stale|double|overflow\w*|null|none|mismatch\w*|incorrect|trap\w*|"
        r"guard\w*|gates?|caches?|locks?|timeouts?|order\w*|retr(?:y|ies|ied)|hooks?|states?|"
        r"edge cases?|security|permissions?|escap\w*|pars\w*|paths?)\b",
        re.I,
    )),
)

_HASH_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
_BACKTICK_RE = re.compile(r"`[^`]*`")
_FORGE_CMD_RE = re.compile(
    r"\bforge[ \t]+(?:start|work|close|merge|land|read|next|board|fix|task|story|sync|init|doctor|"
    r"upgrade|release|status|test|stop|lanes|ask|spec|decision|roadmap|adopt|setup|handback|hook)\b"
    r"(?:[ \t]+--?[a-z0-9_-]+)*"
)
_FLAG_RE = re.compile(r"(?:^|\s)--[a-z][a-z0-9_-]*", re.I)
_RANK_RE = re.compile(r"\b(rank|ranked|top|best|worst)\b", re.I)


def _clean_title(text: str) -> str:
    """Strip commit hashes, CLI commands, flags, and forbidden ranking words while preserving prose."""
    cleaned = _BACKTICK_RE.sub("", text or "")
    cleaned = _FORGE_CMD_RE.sub("", cleaned)
    cleaned = _FLAG_RE.sub(" ", cleaned)
    cleaned = _HASH_RE.sub("", cleaned)
    cleaned = _RANK_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" -–—:·")
    return cleaned or "Merged change"


def _categorize(title: str) -> str:
    for bucket, pattern in _CATEGORY_RULES:
        if pattern.search(title or ""):
            return bucket
    return "Other"


def _merged_rows(view: Item) -> list[Item]:
    rows = [row for parent in view.get("items") or [] for row in (parent, *(parent.get("children") or []))]
    merged = [
        row for row in rows
        if row.get("kind") in ("task", "fix")
        and (row.get("stage") == "merged" or bool(row.get("merged_at")))
    ]
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(
        merged,
        key=lambda row: (board_reads._when(row.get("merged_at")) or epoch, str(row.get("id") or "")),
        reverse=True,
    )


def _utc_day(label: Any) -> datetime | None:
    if isinstance(label, str) and len(label) == 10:
        try:
            return datetime.fromisoformat(f"{label}T00:00:00+00:00")
        except ValueError:
            return None
    return board_reads._when(label)


def _window_bounds(week_labels: Any) -> tuple[datetime, datetime] | None:
    if not isinstance(week_labels, list) or not week_labels:
        return None
    start = _utc_day(week_labels[0])
    last = _utc_day(week_labels[-1])
    if start is None or last is None:
        return None
    return start, last + timedelta(days=7)


def _merge_mix(inventory: Item | None, week_labels: Any) -> dict[str, int] | None:
    if not isinstance(inventory, dict) or not isinstance(week_labels, list) or not week_labels:
        return None
    wanted = {str(label)[:10] for label in week_labels}
    weeks = inventory.get("weeks")
    if not isinstance(weeks, list):
        return None
    matched = [
        week for week in weeks
        if isinstance(week, dict)
        and str(week.get("start") or "")[:10] in wanted
        and week.get("complete") is True
    ]
    if len(matched) != len(wanted):
        return None
    mix = {"parts": 0, "fixes": 0, "stories": 0, "outside_forge": 0}
    for week in matched:
        for pr in week.get("prs") or []:
            if not isinstance(pr, dict) or pr.get("state", "MERGED") != "MERGED":
                continue
            if board_trends.through_forge(pr):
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
    return mix


def _throughput(view: Item, inventory: Item | None) -> Item:
    trends = (view.get("team") or {}).get("trends")
    team_weeks = trends.get("team") if isinstance(trends, dict) else None
    week_labels = trends.get("weeks") if isinstance(trends, dict) else None
    bounds = _window_bounds(week_labels)
    incomplete = (
        not isinstance(trends, dict)
        or not isinstance(team_weeks, list)
        or not team_weeks
        or any(not isinstance(week, dict) for week in team_weeks)
        or (isinstance(week_labels, list) and len(week_labels) != len(team_weeks))
    )
    if incomplete:
        return {
            "trends_incomplete": True,
            "shipped_total": None,
            "weeks_counted": None,
            "merges_per_week": None,
            "gated_pct": None,
            "pace_delta_pct": None,
            "active_devs": None,
            "merges_per_active_dev_week": None,
            "merge_mix": None,
            "window_bounds": bounds,
        }
    weeks_counted = len(team_weeks)
    through = sum(int(week.get("through") or 0) for week in team_weeks)
    around = sum(int(week.get("around") or 0) for week in team_weeks)
    shipped_total = through + around
    merges_per_week = round(shipped_total / weeks_counted, 1) if weeks_counted > 0 else None
    gated_pct = round(100.0 * through / shipped_total, 1) if shipped_total > 0 else None

    pace_delta_pct = None
    if weeks_counted >= 6:
        prior_3 = sum(
            int(week.get("through") or 0) + int(week.get("around") or 0)
            for week in team_weeks[-6:-3]
        )
        recent_3 = sum(
            int(week.get("through") or 0) + int(week.get("around") or 0)
            for week in team_weeks[-3:]
        )
        if prior_3 > 0 and not _baseline_missing_pr_history(view, (week_labels or [])[-6:-3], team_weeks[-6:-3]):
            pace_delta_pct = round(100.0 * (recent_3 - prior_3) / prior_3, 1)

    active_devs = 0
    trend_people = trends.get("people") if isinstance(trends, dict) else None
    if isinstance(trend_people, list):
        for person in trend_people:
            if not isinstance(person, dict):
                continue
            p_weeks = person.get("weeks")
            if not isinstance(p_weeks, list):
                continue
            merged_count = sum(
                int(w.get("through") or 0) + int(w.get("around") or 0)
                for w in p_weeks
                if isinstance(w, dict)
            )
            if merged_count > 0:
                active_devs += 1

    merges_per_active_dev_week = (
        round(shipped_total / (active_devs * weeks_counted), 1)
        if active_devs > 0 and weeks_counted > 0
        else None
    )
    return {
        "trends_incomplete": False,
        "shipped_total": shipped_total,
        "weeks_counted": weeks_counted,
        "merges_per_week": merges_per_week,
        "gated_pct": gated_pct,
        "pace_delta_pct": pace_delta_pct,
        "active_devs": active_devs,
        "merges_per_active_dev_week": merges_per_active_dev_week,
        "merge_mix": _merge_mix(inventory, week_labels),
        "window_bounds": bounds,
    }


def _baseline_missing_pr_history(view: Item, labels: list[str], weeks: list[Item]) -> bool:
    """An empty GitHub week is suspect only if Git records a merge in it."""
    empty = [
        start for label, week in zip(labels, weeks)
        if not (week.get("through") or week.get("around")) and (start := _utc_day(label))
    ]
    return bool(empty) and any(
        start <= merged < start + timedelta(days=7)
        for row in _merged_rows(view)
        if (merged := board_reads._when(row.get("merged_at")))
        for start in empty
    )


def _restore_folded(rows: list[Item], local: list[Item], summary: Item | None) -> list[Item]:
    """combined() already merged both sources except for rows before the time summary's cut."""
    if not summary:
        return rows
    until = time_records.when(summary["until"])
    earlier = [row for row in local if time_records._settled(row, summary["round"], until)]
    return [*earlier, *rows]


def _cached_prs(top: Path, inventory: Item | None) -> dict[str, Item]:
    """Read merged PR records from stale-tolerant already-loaded sources without per-branch calls."""
    prs: dict[str, Item] = {}
    for pr in backfill.people(top):
        branch = pr.get("headRefName")
        if isinstance(branch, str) and branch:
            prs[branch] = pr
    for pr in board_facts.merged_prs(inventory):
        branch = pr.get("headRefName")
        if isinstance(branch, str) and branch:
            existing = prs.get(branch)
            if existing is None or (isinstance(pr.get("body"), str) and pr["body"]):
                prs[branch] = pr
    return prs


def _pr_records(top: Path, cached: dict[str, Item], branches: set[str]) -> dict[str, Item]:
    """Extend cached PR records with older-week fallback for selected branches missing bodies."""
    records = dict(cached)
    missing = {
        branch for branch in branches
        if branch and not (isinstance((records.get(branch) or {}).get("body"), str) and records[branch]["body"])
    }
    if missing:
        for branch, pr in board_facts.merged_before_weeks(top, missing).items():
            if isinstance(branch, str) and isinstance(pr, dict):
                records[branch] = pr
    return records


def _analyze_selected_merges(
    top: Path,
    selected_meta: list[tuple[Item, str, Item, str]],
    selected_data: dict[str, Item],
    pr_records: dict[str, Item],
    events_by_item: dict[str, list[Item]],
    timings_by_item: dict[str, list[Item]],
) -> Item:
    cycle_values: list[float] = []
    active_values: list[float] = []
    wait_values: list[float] = []
    unknown_values: list[float] = []
    flow_working_sum = 0.0
    flow_total_sum = 0.0
    measured_flow_items = 0
    partial_flow_items = 0
    split_active_sum = 0.0
    split_wait_sum = 0.0
    split_unknown_sum = 0.0

    touch_counts: list[int] = []
    unknown_human_touches = 0
    reviewed_items = 0
    first_pass_clean = 0
    unknown_review_outcome = 0
    total_extra_rounds = 0
    total_ci_failures = 0
    ci_failed_items = 0
    blocking_findings_caught = 0
    unknown_blocking_dispositions = 0
    partial_history = False
    categories = {bucket: 0 for bucket in CATEGORIES}
    rework_candidates: list[tuple[int, int, str, Item]] = []
    item_usages: list[Item] = []
    rework_receipts_by_item: list[list[Item]] = []
    people_items: list[Item] = []

    for row, key, _, branch in selected_meta:
        data = selected_data[key]
        combined_state = data.get("state") or {}
        events = data.get("events") or []
        timings = data.get("timings") or []
        full_events = [
            {**event, "item": key} if event.get("event") == run_usage.EVENT and not event.get("item") else event
            for event in _restore_folded(events, events_by_item.get(key, []), data.get("summary"))
        ]
        full_timings = _restore_folded(timings, timings_by_item.get(key, []), data.get("summary"))
        rounds = data.get("rounds") or []

        total_seconds = data.get("total_seconds")
        if total_seconds is None:
            total_seconds = row.get("total_seconds")
        if total_seconds is None and isinstance(row.get("item_time"), dict):
            total_seconds = row["item_time"].get("total_seconds")
        working_seconds = data.get("working_seconds")
        waiting_seconds = data.get("waiting_seconds")
        unknown_seconds = data.get("unknown_seconds")

        if _is_num(total_seconds) and total_seconds >= 0:
            cycle_values.append(float(total_seconds))
        if _is_num(working_seconds) and working_seconds >= 0:
            active_values.append(float(working_seconds))
        if _is_num(waiting_seconds) and waiting_seconds >= 0:
            wait_values.append(float(waiting_seconds))
        if _is_num(unknown_seconds) and unknown_seconds >= 0:
            unknown_values.append(float(unknown_seconds))

        if (
            _is_num(total_seconds) and total_seconds > 0
            and _is_num(working_seconds)
            and _is_num(waiting_seconds)
            and _is_num(unknown_seconds)
        ):
            split_active_sum += max(0.0, float(working_seconds))
            split_wait_sum += max(0.0, float(waiting_seconds))
            split_unknown_sum += max(0.0, float(unknown_seconds))
            if unknown_seconds == 0:
                measured_flow_items += 1
                flow_working_sum += float(working_seconds)
                flow_total_sum += float(total_seconds)
            elif unknown_seconds > 0:
                partial_flow_items += 1

        touches = _human_touch_count(top, key, combined_state, events)
        if touches is None:
            unknown_human_touches += 1
        else:
            touch_counts.append(touches)

        excluded_reviews = sum(
            1 for event in events
            if event.get("event") == "review result" and _is_non_ai_review(event)
        )
        represented = max(0, sum(time_records._reviews(entry) for entry in rounds) - excluded_reviews)

        item_reviewed = False
        item_first_pass_clean = False
        if represented > 1:
            reviewed_items += 1
            item_reviewed = True
        elif represented == 1:
            outcome = _single_review_outcome(full_events, full_timings)
            if outcome == "clean":
                reviewed_items += 1
                first_pass_clean += 1
                item_reviewed = True
                item_first_pass_clean = True
            elif outcome == "blocked":
                reviewed_items += 1
                item_reviewed = True
            else:
                unknown_review_outcome += 1

        caught, unknown_disp = _blocking_findings(full_events, rounds)
        blocking_findings_caught += caught
        unknown_blocking_dispositions += unknown_disp

        extra_rounds = max(0, represented - 1)
        total_extra_rounds += extra_rounds

        ci_failures = _count_ci_failures(full_events, full_timings)
        total_ci_failures += ci_failures
        if ci_failures > 0:
            ci_failed_items += 1

        for entry in rounds:
            findings = entry.get("findings")
            if isinstance(findings, list):
                for finding in findings:
                    if isinstance(finding, dict):
                        categories[_categorize(str(finding.get("title") or ""))] += 1
            elif findings is None and time_records._reviews(entry) > 0 and _has_non_failed_ai_review(entry, events):
                partial_history = True

        if extra_rounds > 0 or ci_failures > 0:
            title = _clean_title(str(row.get("title") or key))
            rework_candidates.append((
                -extra_rounds,
                -ci_failures,
                title.casefold(),
                {"title": title, "extra_rounds": extra_rounds, "ci_failures": ci_failures},
            ))

        item_usage_info = _item_usage_summary(full_events, data.get("usage"))
        item_usages.append(item_usage_info)
        rework_receipts_by_item.append(run_usage.attempts(full_events))

        people_items.append({
            "row": row,
            "pr": pr_records.get(branch),
            "total_seconds": total_seconds,
            "reviewed": item_reviewed,
            "first_pass_clean": item_first_pass_clean,
            "touches": touches,
            "usage": item_usage_info,
        })

    rework_candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return {
        "cycle_values": cycle_values,
        "active_values": active_values,
        "wait_values": wait_values,
        "unknown_values": unknown_values,
        "flow_working_sum": flow_working_sum,
        "flow_total_sum": flow_total_sum,
        "measured_flow_items": measured_flow_items,
        "partial_flow_items": partial_flow_items,
        "time_split": _time_split_pct(split_active_sum, split_wait_sum, split_unknown_sum),
        "touch_counts": touch_counts,
        "unknown_human_touches": unknown_human_touches,
        "reviewed_items": reviewed_items,
        "first_pass_clean": first_pass_clean,
        "unknown_review_outcome": unknown_review_outcome,
        "total_extra_rounds": total_extra_rounds,
        "total_ci_failures": total_ci_failures,
        "ci_failed_items": ci_failed_items,
        "blocking_findings_caught": blocking_findings_caught,
        "unknown_blocking_dispositions": unknown_blocking_dispositions,
        "partial_history": partial_history,
        "categories": categories,
        "rework_items": [item[3] for item in rework_candidates[:5]],
        "item_usages": item_usages,
        "rework_receipts_by_item": rework_receipts_by_item,
        "people_items": people_items,
    }


def _prepare_selected(
    top: Path,
    rows: list[Item],
    states: dict[str, Item],
    best: dict[str, Item],
    cached_prs: dict[str, Item],
    events_by_item: dict[str, list[Item]],
    timings_by_item: dict[str, list[Item]],
) -> tuple[list[tuple[Item, str, Item, str]], dict[str, Item], dict[str, Item]]:
    meta: list[tuple[Item, str, Item, str]] = []
    for row in rows:
        key = str(row["id"])
        rel = repo.state_path(key)
        state = dict(states.get(rel) or best.get(rel) or {})
        state["status"] = "merged"
        branch = str(
            state.get("branch")
            or (f"fix/{key}" if row.get("kind") == "fix" else f"task/{key.replace('/', '-')}")
        )
        meta.append((row, key, state, branch))
    pr_records = _pr_records(top, cached_prs, {branch for _, _, _, branch in meta})
    data: dict[str, Item] = {}
    for row, key, state, branch in meta:
        pr = pr_records.get(branch) or {}
        body = pr.get("body") if isinstance(pr.get("body"), str) else ""
        data[key] = time_records.combined(
            top,
            key,
            state,
            body,
            events=events_by_item.get(key, []),
            timings=timings_by_item.get(key, []),
            ended_at=pr.get("mergedAt") or row.get("merged_at"),
        )
    return meta, pr_records, data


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


def _period_trends(
    top: Path,
    view: Item,
    prior_rows: list[Item],
    prior_bounds: tuple[datetime, datetime] | None,
    stories: dict[str, Item],
    states: dict[str, Item],
    best: dict[str, Item],
    history: Item,
    cached_prs: dict[str, Item],
    events_by_item: dict[str, list[Item]],
    timings_by_item: dict[str, list[Item]],
    *,
    cur_stories: int | None,
    cur_merges: int,
    cur_cycle: float | None,
    cur_autonomy: float | None,
    cur_ai: Item,
) -> dict[str, float | None]:
    if not prior_rows or prior_bounds is None:
        return {
            "stories_delta_pct": None,
            "merges_delta_pct": None,
            "cycle_delta_pct": None,
            "autonomy_delta_pct": None,
            "cost_per_pr_delta_pct": None,
            "cost_per_story_delta_pct": None,
        }
    p_meta, p_prs, p_data = _prepare_selected(
        top, prior_rows, states, best, cached_prs, events_by_item, timings_by_item,
    )
    p_an = _analyze_selected_merges(top, p_meta, p_data, p_prs, events_by_item, timings_by_item)
    p_stories, _, _ = _story_metrics(
        top, view, prior_bounds, stories, states, best, events_by_item, timings_by_item, cached_prs, p_data,
    )
    p_cycle = round(statistics.median(p_an["cycle_values"]), 1) if p_an["cycle_values"] else None
    p_touches = p_an["touch_counts"]
    p_autonomy = (
        round(100.0 * sum(1 for c in p_touches if c <= 1) / len(p_touches), 1)
        if p_touches else None
    )
    p_read_groups, p_reads_inc, p_reads_tok = _story_read_usage(top, prior_rows, stories, history, events_by_item)
    p_ai = _build_ai_cost(
        p_an["item_usages"], p_an["rework_receipts_by_item"], p_read_groups, p_reads_inc, p_reads_tok,
        len(prior_rows), stories_completed=p_stories,
    )
    use_direct_pr = (
        cur_ai["status"] == "complete"
        and p_ai["status"] == "complete"
        and cur_ai["cost_per_merge_usd"] is not None
        and p_ai["cost_per_merge_usd"] is not None
    )
    cur_cost_pr = cur_ai["cost_per_merge_usd"] if use_direct_pr else cur_ai["equivalent_cost_per_merge_usd"]
    p_cost_pr = p_ai["cost_per_merge_usd"] if use_direct_pr else p_ai["equivalent_cost_per_merge_usd"]
    use_direct_story = (
        cur_ai["status"] == "complete"
        and p_ai["status"] == "complete"
        and cur_ai["cost_per_story_usd"] is not None
        and p_ai["cost_per_story_usd"] is not None
    )
    cur_cost_story = cur_ai["cost_per_story_usd"] if use_direct_story else cur_ai["equivalent_cost_per_story_usd"]
    p_cost_story = p_ai["cost_per_story_usd"] if use_direct_story else p_ai["equivalent_cost_per_story_usd"]
    return {
        "stories_delta_pct": _pct_delta(cur_stories, p_stories),
        "merges_delta_pct": _pct_delta(cur_merges, len(prior_rows)),
        "cycle_delta_pct": _pct_delta(cur_cycle, p_cycle),
        "autonomy_delta_pct": _pct_delta(cur_autonomy, p_autonomy),
        "cost_per_pr_delta_pct": _pct_delta(cur_cost_pr, p_cost_pr),
        "cost_per_story_delta_pct": _pct_delta(cur_cost_story, p_cost_story),
    }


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


def summary(
    top: Path,
    view: Item,
    *,
    last: int = 30,
    days: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    history: Item | None = None,
    row_authors: dict[str, tuple[str | None, str | None]] | None = None,
) -> Item:
    """Build the CTO executive summary and deterministic quality retrospective."""
    merged_fields = (
        board_facts.FIELDS
        if "reviews" in board_facts.FIELDS.split(",")
        else f"{board_facts.FIELDS},reviews"
    )
    inventory = board_facts.prs(top, people=True, merged_fields=merged_fields)
    pace = _throughput(view, inventory)
    cached_prs = _cached_prs(top, inventory)
    ordered = _merged_rows(view)
    selected, prior_rows, cur_bounds, prior_bounds = _period_rows(
        ordered, days, last, date_from=date_from, date_to=date_to,
    )
    effective_days = (cur_bounds[1] - cur_bounds[0]).days if cur_bounds is not None else days
    has_period = cur_bounds is not None

    if history is None:
        history = board_reads._machine_history(top)
    stories = history.get("stories") or {}
    states = history.get("states") or {}
    best = history.get("best") or {}
    events_by_item = board_reads._event_history(top)[1]
    timings_by_item: dict[str, list[Item]] = {}
    for timing in time_records.read(top, "timings"):
        item_key = timing.get("item")
        if isinstance(item_key, str):
            timings_by_item.setdefault(item_key, []).append(timing)

    selected_meta, pr_records, selected_data = _prepare_selected(
        top, selected, states, best, cached_prs, events_by_item, timings_by_item,
    )
    analyzed = _analyze_selected_merges(
        top, selected_meta, selected_data, pr_records, events_by_item, timings_by_item,
    )
    story_bounds = cur_bounds if cur_bounds is not None else pace["window_bounds"]
    completed_stories, median_story_touches, stories_with_touches = _story_metrics(
        top, view, story_bounds, stories, states, best, events_by_item, timings_by_item, cached_prs, selected_data,
    )
    touch_counts = analyzed["touch_counts"]
    tracked_touch_items = len(touch_counts)
    measured_flow_items = analyzed["measured_flow_items"]
    flow_total_sum = analyzed["flow_total_sum"]
    flow_efficiency_pct = (
        round(100.0 * analyzed["flow_working_sum"] / flow_total_sum, 1)
        if measured_flow_items > 0 and flow_total_sum > 0
        else None
    )
    story_read_groups, story_reads_incomplete, story_reads_tokens = _story_read_usage(
        top, selected, stories, history, events_by_item,
    )
    ai_cost = _build_ai_cost(
        analyzed["item_usages"],
        analyzed["rework_receipts_by_item"],
        story_read_groups,
        story_reads_incomplete,
        story_reads_tokens,
        len(selected),
        stories_completed=completed_stories,
    )
    (
        period_shipped_total,
        period_gated_pct,
        period_active_devs,
        period_merge_mix,
        period_incomplete,
        period_prs,
    ) = _period_pace(
        inventory, selected, pr_records, cur_bounds, pace,
    )
    people = board_cto_people.build_people(
        view,
        analyzed["people_items"],
        trends_incomplete=pace["trends_incomplete"],
        weeks_counted=pace["weeks_counted"],
        shipped_total=pace["shipped_total"],
        row_authors=row_authors,
        period_days=effective_days,
        period_incomplete=period_incomplete,
        period_prs=period_prs,
    )
    reviewed_items = analyzed["reviewed_items"]
    first_pass_clean = analyzed["first_pass_clean"]
    median_cycle = round(statistics.median(analyzed["cycle_values"]), 1) if analyzed["cycle_values"] else None
    autonomy_pct = (
        round(100.0 * sum(1 for c in touch_counts if c <= 1) / tracked_touch_items, 1)
        if tracked_touch_items > 0
        else None
    )
    trends_out = _period_trends(
        top, view, prior_rows, prior_bounds, stories, states, best, history, cached_prs,
        events_by_item, timings_by_item,
        cur_stories=completed_stories,
        cur_merges=period_shipped_total if (has_period and period_shipped_total is not None) else len(selected),
        cur_cycle=median_cycle,
        cur_autonomy=autonomy_pct,
        cur_ai=ai_cost,
    )
    weekly_trends = _period_weekly_trends(inventory, cur_bounds) if has_period else None
    heaviest_merges = _period_heaviest_merges(inventory, cur_bounds) if has_period else None
    shipped_out = period_shipped_total if has_period else pace["shipped_total"]
    period_from = cur_bounds[0].date().isoformat() if cur_bounds is not None else None
    period_to = (cur_bounds[1] - timedelta(days=1)).date().isoformat() if cur_bounds is not None else None

    return {
        "period_days": effective_days,
        "period_from": period_from,
        "period_to": period_to,
        "trends_incomplete": period_incomplete if has_period else pace["trends_incomplete"],
        "shipped_total": shipped_out,
        "weeks_counted": round(effective_days / 7, 1) if effective_days is not None else pace["weeks_counted"],
        "merges_per_week": (
            round(shipped_out * 7.0 / effective_days, 1)
            if effective_days is not None and shipped_out is not None
            else (None if has_period else pace["merges_per_week"])
        ),
        "gated_pct": period_gated_pct,
        "pace_delta_pct": trends_out["merges_delta_pct"] if has_period else pace["pace_delta_pct"],
        "active_devs": period_active_devs,
        "merges_per_active_dev_week": (
            round(shipped_out * 7.0 / (period_active_devs * effective_days), 1)
            if effective_days is not None and shipped_out is not None and period_active_devs
            else (None if has_period else pace["merges_per_active_dev_week"])
        ),
        "merge_mix": period_merge_mix,
        "weekly_trends": weekly_trends,
        "heaviest_merges": heaviest_merges,
        "completed_stories_6w": completed_stories,
        "stories_completed": completed_stories,
        "trends": trends_out,
        "median_cycle_seconds": median_cycle,
        "median_active_seconds": round(statistics.median(analyzed["active_values"]), 1) if analyzed["active_values"] else None,
        "median_wait_seconds": round(statistics.median(analyzed["wait_values"]), 1) if analyzed["wait_values"] else None,
        "median_unknown_seconds": round(statistics.median(analyzed["unknown_values"]), 1) if analyzed["unknown_values"] else None,
        "time_split": analyzed["time_split"],
        "flow_efficiency_pct": flow_efficiency_pct,
        "measured_flow_items": measured_flow_items,
        "partial_flow_items": analyzed["partial_flow_items"],
        "median_human_touches": round(statistics.median(touch_counts), 1) if touch_counts else None,
        "total_human_touches": sum(touch_counts),
        "unknown_human_touches": analyzed["unknown_human_touches"],
        "tracked_touch_items": tracked_touch_items,
        "zero_touch_pct": (
            round(100.0 * sum(1 for c in touch_counts if c == 0) / tracked_touch_items, 1)
            if tracked_touch_items > 0
            else None
        ),
        "autonomous_merge_pct": autonomy_pct,
        "median_story_touches": median_story_touches,
        "stories_with_touches": stories_with_touches,
        "items_analyzed": len(selected),
        "reviewed_items": reviewed_items,
        "first_pass_clean": first_pass_clean,
        "first_pass_clean_rate": round(100.0 * first_pass_clean / reviewed_items, 1) if reviewed_items > 0 else None,
        "unknown_review_outcome": analyzed["unknown_review_outcome"],
        "total_extra_rounds": analyzed["total_extra_rounds"],
        "total_ci_failures": analyzed["total_ci_failures"],
        "ci_failed_items": analyzed["ci_failed_items"],
        "blocking_findings_caught": analyzed["blocking_findings_caught"],
        "unknown_blocking_dispositions": analyzed["unknown_blocking_dispositions"],
        "blocking_findings_incomplete": analyzed["unknown_blocking_dispositions"] > 0 or analyzed["partial_history"],
        "partial_history": analyzed["partial_history"],
        "categories": analyzed["categories"],
        "rework_items": analyzed["rework_items"],
        "ai_cost": ai_cost,
        "people": people,
    }
