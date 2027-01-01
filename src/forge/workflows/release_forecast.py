"""When a planned release's work will be merged, from how many parts the last eight weeks merged.

The rule and its words are shared with Symphony Cloud. `tests/fixtures/release-forecast.json` holds the
vectors both must pass, so the arithmetic keeps its order: a chance reached exactly must be reached in both.
It counts parts, never points, and a target date a person typed changes nothing here.
"""
from __future__ import annotations

import functools
import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from forge.state import item_records, release_records
from forge.state.release_records import ONGOING, ONGOING_NAME, day_words
from forge.workflows import board_trends, plan_records, time_records
from forge.workflows import repo_runtime as repo
from forge.workflows.work_queue import STATE

Item = dict[str, Any]
MIN_WEEKS, MIN_PARTS, MAX_PARTS, MAX_WEEKS = 4, 10, 20_000, 104


@functools.lru_cache(maxsize=256)
def weeks(total: int, level: float, samples: tuple[int, ...]) -> int | None:
    """The first week the chance that `total` parts are merged reaches `level`, if each coming week is as
    good as one of the sample weeks picked at random. None when 104 weeks are not enough."""
    chance = [1.0] + [0.0] * total
    for week in range(1, MAX_WEEKS + 1):
        after = [0.0] * (total + 1)
        for done, held in enumerate(chance):
            if held == 0:
                continue
            share = held / len(samples)
            for merged in samples:
                after[min(total, done + merged)] += share
        chance = after
        if chance[total] >= level - 1e-9:
            return week
    return None


def _floor(cycle: list[float], share: float) -> int:
    """Days one part takes, by nearest rank: a few parts left never finish sooner than a part does."""
    return math.ceil(sorted(cycle)[max(0, math.ceil(share * len(cycle)) - 1)]) if len(cycle) >= 10 else 0


def forecast(today: date, samples: list[int], remaining: int, *, ahead: int = 0, beside: int = 0,
             unplanned: int = 0, cycle: list[float] | None = None, closed: bool = False,
             ongoing: bool = False, empty: bool = False) -> Item:
    facts: Item = {"status": "", "likely": None, "cautious": None, "remaining_parts": remaining,
                   "ahead_parts": ahead, "beside_parts": beside, "unplanned_stories": unplanned,
                   "weeks_used": len(samples), "week_low": min(samples, default=None),
                   "week_high": max(samples, default=None)}
    if closed:
        return {**facts, "status": "closed"}
    if empty:
        return {**facts, "status": "empty"}
    # A finished open release does not wait behind an earlier unfinished release.
    if not ongoing and remaining == 0:
        return {**facts, "status": "unplanned" if unplanned else "done"}
    left = remaining + ahead
    if not left:
        return {**facts, "status": "ongoing" if ongoing else "unplanned" if unplanned else "done"}
    if len(samples) < MIN_WEEKS or sum(samples) < MIN_PARTS:
        return {**facts, "status": "not_enough_history"}
    if left + beside > MAX_PARTS:
        return {**facts, "status": "unknown"}
    monday = today - timedelta(days=today.weekday())

    def week_of(total: int, level: float, share: float) -> str | None:
        count = weeks(total, level, tuple(samples))
        if count is None:
            return None
        slowest = today + timedelta(days=_floor(cycle or [], share))
        return max(monday + timedelta(weeks=count), slowest - timedelta(days=slowest.weekday())).isoformat()

    return {**facts, "status": "ongoing" if ongoing else "partial" if unplanned else "estimate",
            "likely": week_of(left, 0.5, 0.5), "cautious": week_of(left + beside, 0.85, 0.85)}


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def words(facts: Item, *, merged: int = 0, ahead_name: str = "", closed_on: str = "") -> str:
    status, likely, cautious = facts["status"], facts["likely"], facts["cautious"]
    stories = facts["unplanned_stories"]
    if status == "closed":
        return f"Closed on {day_words(closed_on)}."
    if status == "empty":
        return "No stories are assigned to this release yet."
    if status == "done":
        return "All planned work is merged."
    if status == "unknown":
        return "No estimate: the plans in this release could not all be read."
    if status == "not_enough_history":
        return (f"Not enough history to estimate. It needs {MIN_WEEKS} full weeks and {MIN_PARTS} merged parts; "
                f"this project has {_count(facts['weeks_used'], 'week', 'weeks')} and "
                f"{_count(merged, 'part', 'parts')}.")
    if status == "unplanned":
        return ("No estimate: no unmerged work in this release has an approved plan yet. "
                f"{_count(stories, 'story waits', 'stories wait')} for a plan.")
    if status == "ongoing" and not facts["remaining_parts"]:
        return "Ongoing has no end date."
    lead = "Estimate for the work approved so far: merged" if status == "ongoing" else "Estimate: all work merged"
    if not likely:
        said = f"{lead} more than two years from now." if status == "ongoing" else f"{lead} is more than two years away."
    elif status == "partial":
        said = f"{lead} no earlier than the week of {day_words(likely)}."
    elif not cautious:
        said = f"{lead} likely in the week of {day_words(likely)}. The cautious date is more than two years away."
    elif likely == cautious:
        said = f"{lead} in the week of {day_words(likely)}."
    else:
        said = f"{lead} likely in the week of {day_words(likely)}, cautious the week of {day_words(cautious)}."
    if status == "ongoing":
        return f"{said} Ongoing has no end date."
    if status == "partial":
        said += f" {_count(stories, 'story has', 'stories have')} no approved plan and " + (
            "is not counted." if stories == 1 else "are not counted.")
    if facts["ahead_parts"]:
        said += f" This assumes {ahead_name} ({_count(facts['ahead_parts'], 'part', 'parts')} left) is finished first."
    if facts["beside_parts"]:
        said += (f" The cautious week allows for {_count(facts['beside_parts'], 'approved part', 'approved parts')} "
                 "in Ongoing.")
    return said


def target_state(target: str | None, today: date, facts: Item, closed_on: str = "") -> str:
    """How a person's target compares. Unplanned work can only make it later, so it is never "on track"."""
    if target is None:
        return "none"
    if closed_on:
        return "met" if closed_on <= target else "missed"
    if today.isoformat() > target:
        return "past_target"
    if facts["status"] == "done":
        return "on_track"

    def by_target(monday: str | None) -> bool:
        return monday is not None and (date.fromisoformat(monday) + timedelta(days=6)).isoformat() <= target

    if facts["status"] == "estimate" and by_target(facts["cautious"]):
        return "on_track"
    if facts["status"] == "estimate" and by_target(facts["likely"]):
        return "at_risk"
    return "late" if facts["status"] in ("estimate", "partial") and not by_target(facts["likely"]) else "unknown"


# --- the board ---------------------------------------------------------------------------


def _history(history: Item, now: datetime) -> tuple[list[int], list[float]]:
    """Parts merged in each of the last 8 full weeks since the first one, and the days from start to merge of
    the last 50 with a start. Reads git's landed records and skips dropped tasks."""
    merged, timed = [], []
    states = history.get("states") or {}
    for rel, date_ in history["dates"].items():
        if not (rel.startswith(".factory/stories/") and "/tasks/" in rel):
            continue
        state = states.get(rel) or {}
        if state.get("status") == "dropped":
            continue
        at = time_records.when(date_)
        if not at:
            continue
        merged.append(at)
        begun = next((time_records.when(step.get("at")) for step in state.get("steps") or []
                      if step.get("step") == "start"), None)
        if begun and begun <= at:
            timed.append((at, (at - begun).total_seconds() / 86400))
    starts = [start for start in board_trends.full_weeks(now, 8) if merged and min(merged) < start]
    return ([sum(start <= at < start + board_trends.WEEK for at in merged) for start in starts],
            [days for _, days in sorted(timed)[-50:]])


def _landed_doc(top: Path, landed: str, rel: str, history: Item) -> str:
    docs = history.get("docs") or {}
    cache_key = f"{landed}:{rel}"
    if cache_key in docs:
        return docs[cache_key]
    return plan_records.show(top, landed, rel) or ""


def _landed_roadmap(top: Path, landed: str, history: Item) -> dict[str, Item]:
    text = _landed_doc(top, landed, "plans/roadmap.json", history)
    if not text:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    raw = data.get("items") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return {}
    return {entry["key"]: entry for entry in raw if isinstance(entry, dict) and isinstance(entry.get("key"), str)}


def collect(top: Path, history: Item, items: dict[str, Item]) -> Item:
    """The board's `planned_releases`, with Ongoing last, and each story row's `planned_release`.

    Reads releases, roadmap, story plans, and task completion strictly from the landed default branch
    so unmerged local work-branch edits cannot shift the board's forecast."""
    landed = history.get("landed") or plan_records.landed_ref(top)
    found, unreadable = release_records.scan_ref(top, landed)
    known = {one["slug"]: one for one in found}
    now = (time_records.when(repo.now()) or datetime.now(timezone.utc)).astimezone(timezone.utc)
    roadmap = _landed_roadmap(top, landed, history)
    landed_states = history.get("states") or {}
    landed_dates = history.get("dates") or {}
    landed_stories = history.get("stories") or {}
    totals = {slug: {"stories": dict.fromkeys(("total", "done", "unplanned", "dropped"), 0),
                     "parts": dict.fromkeys(("total", "merged", "in_progress", "to_do"), 0)}
              for slug in (*known, ONGOING)}

    def slug_of(key: str, done: bool, finished: str | None) -> str:
        one = known.get(roadmap.get(key, {}).get("release"))
        if one is None:
            return ONGOING
        if one["closed_at"]:  # a closed release holds what was finished by then; anything else is Ongoing's
            ended = time_records.when(finished)
            closed_at = time_records.when(one["closed_at"])
            if not done or (ended and closed_at and ended > closed_at):
                return ONGOING
        return one["slug"]

    story_keys = dict.fromkeys([
        *roadmap,
        *landed_stories,
        *(match["key"] for rel in landed_states if (match := STATE.fullmatch(rel)) and match["key"]),
    ])
    for key in story_keys:
        rm = roadmap.get(key) or {}
        st = landed_stories.get(key) or landed_states.get(f".factory/stories/{key}/story.json") or {}
        row = items.get(key)
        if rm.get("status") in ("dropped", "superseded") or st.get("status") == "dropped":
            one = known.get(rm.get("release"))
            slug = one["slug"] if one else ONGOING
            totals[slug]["stories"]["dropped"] += 1
        else:
            plan_text = _landed_doc(top, landed, f"plans/{key}.md", history)
            task_specs = item_records.rows(item_records.sections(plan_text)) if plan_text else {}
            is_done = st.get("status") == "done" or rm.get("status") == "done"
            finished = st.get("finished") or rm.get("finished")
            if not is_done and key not in landed_stories and task_specs:
                task_rels = [f".factory/stories/{key}/tasks/{tid.strip('` ')}.json" for tid in task_specs]
                if all(rel in landed_dates for rel in task_rels):
                    done_state = plan_records.completed(top, key, landed)
                    if done_state.get("status") == "done":
                        is_done = True
                        finished = done_state.get("finished") or finished
            slug = slug_of(key, is_done, finished)
            count, parts = totals[slug]["stories"], totals[slug]["parts"]
            task_entries = [
                (tid.strip("` "), f".factory/stories/{key}/tasks/{tid.strip('` ')}.json")
                for tid in task_specs
            ]
            approved = bool(task_entries) and (
                is_done
                or bool(st.get("approval"))
                or st.get("status") == "approved"
                or any(rel in landed_states for _, rel in task_entries)
            )
            count["total"] += 1
            count["done"] += is_done
            count["unplanned"] += (not is_done and not approved)
            if approved:
                for _, rel in task_entries:
                    task_state = landed_states.get(rel) or {}
                    if task_state.get("status") == "dropped":
                        continue
                    task_merged = rel in landed_dates or task_state.get("status") == "merged"
                    parts["total"] += 1
                    parts["merged" if is_done or task_merged else
                          "in_progress" if task_state else "to_do"] += 1
        if row:
            row["planned_release"] = slug
    samples, cycle = _history(history, now)

    def left(slug: str) -> int:
        return totals[slug]["parts"]["total"] - totals[slug]["parts"]["merged"]

    shown, before = [], []
    for one in [*found, {"slug": ONGOING, "name": ONGOING_NAME, "target": None, "created_at": None,
                         "closed_at": None, "version": None}]:
        slug, ongoing = one["slug"], one["slug"] == ONGOING
        count, parts = totals[slug]["stories"], totals[slug]["parts"]
        closed_on = (time_records.when(one["closed_at"]).astimezone(timezone.utc).date().isoformat()
                     if one["closed_at"] else "")
        own_remaining = left(slug)
        first = [] if ongoing or closed_on or own_remaining == 0 else before
        facts = forecast(now.date(), samples, own_remaining, ahead=sum(left(other["slug"]) for other in first),
                         beside=sum(left(other["slug"]) for other in before) if ongoing else left(ONGOING),
                         unplanned=count["unplanned"] + sum(totals[other["slug"]]["stories"]["unplanned"]
                                                            for other in first),
                         cycle=cycle, closed=bool(closed_on), ongoing=ongoing,
                         empty=not ongoing and not closed_on and count["total"] == 0)
        facts["words"] = words(facts, merged=sum(samples), closed_on=closed_on, ahead_name=" and ".join(
            other["name"] for other in first if left(other["slug"])))
        status = ("ongoing" if ongoing else "closed" if closed_on else
                  "all_merged" if count["total"] and count["done"] == count["total"] else
                  "in_progress" if parts["merged"] or parts["in_progress"] else "not_started")
        shown.append({**one, "status": status, "stories": count, "parts": parts, "forecast": facts,
                      "target_state": None if ongoing else target_state(one["target"], now.date(), facts, closed_on)})
        if not ongoing and not closed_on:
            before.append(one)
    return {"planned_releases": shown,
            "planned_release_note": f"Forge could not read {', '.join(unreadable)}, so it is not shown."
            if unreadable else None}
