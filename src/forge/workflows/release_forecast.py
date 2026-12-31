"""When a planned release's work will be merged, from how many parts the last eight weeks merged.

The rule and its words are shared with Symphony Cloud. `tests/fixtures/release-forecast.json` holds the
vectors both must pass, so the arithmetic keeps its order: a chance reached exactly must be reached in both.
It counts parts, never points, and a target date a person typed changes nothing here.
"""
from __future__ import annotations

import functools
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from forge.state import release_records
from forge.state.release_records import ONGOING, ONGOING_NAME, day_words
from forge.workflows import board_trends, time_records
from forge.workflows import repo_runtime as repo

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
             ongoing: bool = False) -> Item:
    facts: Item = {"status": "", "likely": None, "cautious": None, "remaining_parts": remaining,
                   "ahead_parts": ahead, "beside_parts": beside, "unplanned_stories": unplanned,
                   "weeks_used": len(samples), "week_low": min(samples, default=None),
                   "week_high": max(samples, default=None)}
    left = remaining + ahead
    if closed:
        return {**facts, "status": "closed"}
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
    the last 50 with a start. Both read git's records, not the rows: a view that leaves out older work would
    otherwise give another date than the page that keeps it."""
    merged, timed = [], []
    for rel, date_ in history["dates"].items():
        if rel.startswith(".factory/stories/") and "/tasks/" in rel and (at := time_records.when(date_)):
            merged.append(at)
            begun = next((time_records.when(step.get("at")) for step in history["states"].get(rel, {}).get("steps") or []
                          if step.get("step") == "start"), None)
            if begun and begun <= at:
                timed.append((at, (at - begun).total_seconds() / 86400))
    starts = [start for start in board_trends.full_weeks(now, 8) if merged and min(merged) < start]
    return ([sum(start <= at < start + board_trends.WEEK for at in merged) for start in starts],
            [days for _, days in sorted(timed)[-50:]])


def collect(top: Path, history: Item, maps: list[Item], items: dict[str, Item], completed: dict[str, Item]) -> Item:
    """The board's `planned_releases`, with Ongoing last, and each story row's `planned_release`."""
    found, unreadable = release_records.scan(top)
    known = {one["slug"]: one for one in found}
    now = (time_records.when(repo.now()) or datetime.now(timezone.utc)).astimezone(timezone.utc)
    roadmap = {item["key"]: item for item in repo.roadmap(top)}
    totals = {slug: {"stories": dict.fromkeys(("total", "done", "unplanned", "dropped"), 0),
                     "parts": dict.fromkeys(("total", "merged", "in_progress", "to_do"), 0)}
              for slug in (*known, ONGOING)}
    stories = {plan["id"]: plan for plan in maps if plan.get("kind") != "fixes"}

    def slug_of(key: str, done: bool) -> str:
        one = known.get(roadmap.get(key, {}).get("release"))
        if one is None:
            return ONGOING
        if one["closed_at"]:  # a closed release holds what was finished by then; anything else is Ongoing's
            ended = time_records.when(completed.get(key, {}).get("finished"))
            if not done or ended and ended > time_records.when(one["closed_at"]):
                return ONGOING
        return one["slug"]

    for key in dict.fromkeys([*stories, *roadmap]):
        row = items.get(key)
        if key not in stories or roadmap.get(key, {}).get("status") in ("dropped", "superseded"):
            one = known.get(roadmap.get(key, {}).get("release"))
            slug = one["slug"] if one else ONGOING
            totals[slug]["stories"]["dropped"] += 1
        else:
            state = row["state"] if row else "done"
            slug = slug_of(key, state == "done")
            count, parts = totals[slug]["stories"], totals[slug]["parts"]
            count["total"] += 1
            count["done"] += state == "done"
            count["unplanned"] += state not in ("done", "building", "approved, not started")
            if state in ("done", "building", "approved, not started"):
                children = {part["id"]: part["state"] for part in (row or {}).get("children", [])}
                for part in stories[key]["parts"]:
                    at = children.get(part["id"]) or ("done" if part["status"] == "Merged" else "to do")
                    parts["total"] += 1
                    parts["merged" if state == "done" or at == "done" else
                          "to_do" if at == "to do" else "in_progress"] += 1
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
        first = [] if ongoing or closed_on else before
        facts = forecast(now.date(), samples, left(slug), ahead=sum(left(other["slug"]) for other in first),
                         beside=sum(left(other["slug"]) for other in before) if ongoing else left(ONGOING),
                         unplanned=count["unplanned"] + sum(totals[other["slug"]]["stories"]["unplanned"]
                                                            for other in first),
                         cycle=cycle, closed=bool(closed_on), ongoing=ongoing)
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
