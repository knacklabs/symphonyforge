"""Cohesive interval, attempt, and round-summary helpers for time_records.item."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from forge.adapters.process_control import _alive
from forge.workflows.event_log import when


def collect_spans(
    events: list[dict[str, Any]],
    timings: list[dict[str, Any]],
    *,
    merged: bool,
    end: datetime | None,
    complete_since: datetime | None,
    work_category: Callable[[int | None], str],
) -> tuple[list[tuple[datetime, datetime, str, int | None]], list[tuple[datetime, datetime]]]:
    """Build raw activity and wait spans plus closed owner-wait spans from events and timings."""
    spans: list[tuple[datetime, datetime, str, int | None]] = []
    closed_owner_spans: list[tuple[datetime, datetime]] = []

    run_ends = {e.get("run_id"): e for e in events if e.get("event") == "run end"}
    last_progress = {e.get("run_id"): e.get("at") for e in events if e.get("event") == "progress"}
    for e in events:
        if e.get("event") != "run start":
            continue
        finish = run_ends.get(e.get("id"))
        a = when(e.get("at"))
        if finish and finish.get("end_known", True):
            b = when(finish.get("at"))
        elif not finish and not merged and e.get("process") and _alive(e["process"]) is True:
            b = end
        else:
            b = when(last_progress.get(e.get("id")))
        category = {"work": work_category(e.get("round")),
                    "worker": work_category(e.get("round")),
                    "test": "own_tests", "review": "reviewing", "ci": "waiting_for_ci"}.get(e.get("kind"))
        if a and b and category:
            spans.append((a, b, category, e.get("round")))

    for t in timings:
        step = t.get("step")
        category = {"worker round": work_category(t.get("round")),
                    "test run": "own_tests", "review": "reviewing", "CI wait": "waiting_for_ci"}.get(step)
        # Test timing includes queue time; use its actual process interval when recorded.
        if step == "test run" and (t.get("outcome") == "skipped" or any(
                e.get("event") == "run start" and e.get("kind") == "test"
                and e.get("round") == t.get("round") for e in events)):
            continue
        a, seconds = when(t.get("start")), t.get("seconds")
        if a and isinstance(seconds, (int, float)) and seconds >= 0 and category:
            spans.append((a, a + timedelta(seconds=seconds), category, t.get("round")))

    for index, e in enumerate(events):
        if e.get("event") == "lane joined":
            finish = next((f for f in events if f.get("lane_id") == e.get("lane_id")
                           and f.get("event") in ("lane admitted", "lane left")), None)
            a = when(e.get("at"))
            b = when(finish.get("at")) if finish and finish.get("end_known", True) else None
            if finish is None and not merged and e.get("process") and _alive(e["process"]) is True:
                b = end
            if a and b:
                spans.append((a, b, "waiting_in_line", e.get("round")))
            elif a and end:
                spans.append((a, end, "unknown", e.get("round")))
        elif e.get("event") == "hold":
            finish = next((f for f in events[index + 1:] if f.get("event") in
                           ("owner decision", "resume", "hold")), None)
            a, b = when(e.get("at")), when(finish.get("at")) if finish else end
            if a and b:
                spans.append((a, b, "waiting_for_owner", e.get("round")))
                if finish:
                    closed_owner_spans.append((a, b))
        elif e.get("event") in ("owner wait start", "worker question"):
            finish = next((f for f in events if f.get("event") == "owner wait end"
                           and f.get("wait_id") == e.get("id")), None)
            a, b = when(e.get("at")), when(finish.get("at")) if finish else end
            if e.get("event") == "worker question" and not finish and (
                    not a or not complete_since or a < complete_since):
                continue  # Earlier workers answered questions without recording their end.
            if a and b:
                spans.append((a, b, "waiting_for_owner", e.get("round")))
                if finish:
                    closed_owner_spans.append((a, b))
    return spans, closed_owner_spans


def build_attempts(
    events: list[dict[str, Any]],
    timings: list[dict[str, Any]],
    *,
    start: datetime | None,
) -> list[dict[str, Any]]:
    """Group events and timings into chronologically ordered review/work attempts."""
    # A worker turn can contain several closes. Each review result keeps its own line.
    # Usage attempts carry the review round, not the worker round (as item_time.history_events skips them).
    round_events = [e for e in events if e.get("event") != "usage attempt"]
    numbers: list[int | None] = sorted(
        {r["round"] for r in [*round_events, *timings] if isinstance(r.get("round"), int)}
    )
    if (any(e.get("event") == "review result" and e.get("round") is None for e in events)
            or any(t.get("round") is None and when(t.get("start")) for t in timings)):
        numbers.append(None)

    attempts: list[dict[str, Any]] = []
    for worker_round in numbers:
        reviews = [(index, e) for index, e in enumerate(events)
                   if e.get("round") == worker_round and e.get("event") == "review result"]
        reviewed = [t for t in timings if t.get("round") == worker_round and t.get("step") == "review"]
        records = [r for r in [*round_events, *timings] if r.get("round") == worker_round]
        began = min((at for r in records if (at := when(r.get("at") or r.get("start")))), default=start)
        observed: list[dict[str, Any]] = [{"index": None, "result": {}, "timing": timing} for timing in reviewed]
        # Results were added after timing-only releases; match recorded starts, never positions.
        for index, result in reversed(reviews):
            at = when(result.get("at"))
            match = next((one for one in reversed(observed) if not one["result"]
                          and at and (a := when(one["timing"].get("start"))) and a <= at), None)
            if match is None:
                observed.append({"index": index, "result": result, "timing": {}})
            else:
                match.update(index=index, result=result)
        observed.sort(key=lambda one: (when(one["timing"].get("start"))
                      or when(one["result"].get("at")) or began,
                      one["index"] if one["index"] is not None else -1))
        previous = None
        for current in observed or [{"index": None, "result": {}, "timing": {}}]:
            index, result, timing = current["index"], current["result"], current["timing"]
            if previous is not None:
                prior = previous["index"]
                prior_at = when(previous["result"].get("at"))
                if prior_at is None and (a := when(previous["timing"].get("start"))):
                    prior_at = a + timedelta(seconds=previous["timing"].get("seconds", 0))
                trigger = next((e for e in events[prior + 1 if prior is not None else 0:index]
                                if e.get("round") == worker_round and e.get("kind") in ("test", "review")
                                and e.get("event") in ("lane joined", "run start")
                                and (at := when(e.get("at"))) and (prior_at is None or at >= prior_at)), {})
                starts = [at for value in (previous["result"].get("at"),
                                          trigger.get("at"), timing.get("start"), result.get("at"))
                          if (at := when(value))]
                began = min(starts) if starts else None
            attempts.append({"worker_round": worker_round, "number": result.get("review_round"),
                             "result": result, "start": began,
                             "review_timings": [timing] if timing else []})
            previous = current

    attempts.sort(key=lambda current: (current["start"] is None, current["start"]))
    return attempts


def accumulate_intervals(
    events: list[dict[str, Any]],
    spans: list[tuple[datetime, datetime, str, int | None]],
    closed_owner_spans: list[tuple[datetime, datetime]],
    attempts: list[dict[str, Any]],
    *,
    state: dict[str, Any],
    merged: bool,
    start: datetime | None,
    end: datetime | None,
    complete_since: datetime | None,
    attempt: Callable[..., int | None],
    categories: tuple[str, ...],
) -> tuple[
    dict[str, float | None],
    dict[int, dict[str, float]],
    dict[int, float],
    set[int],
    list[dict[str, Any]],
    set[int],
    datetime | None,
]:
    """Flatten overlapping spans into prioritized intervals and per-category / per-attempt totals."""
    totals: dict[str, float | None] = dict.fromkeys(categories)
    if state.get("touch_tracking") is True and (complete_since or merged):
        totals["waiting_for_owner"] = 0
    per_attempt: dict[int, dict[str, float]] = {}
    owner_done: dict[int, float] = {}
    owner_open: set[int] = set()
    for event in events:
        if (not merged and event.get("event") in ("owner wait start", "worker question")
                and not any(e.get("event") == "owner wait end" and e.get("wait_id") == event.get("id") for e in events)
                and (at := when(event.get("at")))
                and (event.get("event") == "owner wait start" or complete_since and at >= complete_since)
                and (index := attempt(event.get("round"), at)) is not None):
            owner_open.add(index)
    for a, b, category, number in spans:
        if b >= a and category != "unknown":
            totals[category] = 0
            if (index := attempt(number, a)) is not None:
                per_attempt.setdefault(index, {}).setdefault(category, 0)
                if category == "waiting_for_owner" and index not in owner_open:
                    owner_done.setdefault(index, 0)
    recorded_end = max((b for _, b, _, _ in spans), default=None)
    if not merged and end and recorded_end:
        end = max(end, recorded_end)  # Completed monotonic durations are more precise than now's whole seconds.
    bound = end or recorded_end
    intervals: list[dict[str, Any]] = []
    unknown_rounds: set[int] = set()
    if start and bound:
        points = sorted({start, bound, *[max(start, min(bound, p)) for a, b, _, _ in spans for p in (a, b)],
                         *([max(start, min(bound, complete_since))] if complete_since else []),
                         *[at for e in events if e.get("event") == "review result"
                           and (at := when(e.get("at"))) and start <= at <= bound],
                         *[max(start, min(bound, r["start"])) for r in attempts if r["start"]]})
        priority = ("own_tests", "waiting_in_line", "waiting_for_ci", "reviewing",
                    "fixing_findings", "building", "waiting_for_owner", "unknown")
        for a, b in zip(points, points[1:]):
            covering = [(category, number) for x, y, category, number in spans if x <= a and y >= b]
            category, number = min(covering, key=lambda c: priority.index(c[0])) if covering else ("unknown", None)
            if category == "building":
                reviewed = next((e for e in reversed(events) if e.get("event") == "review result"
                                 and e.get("round") == number and (at := when(e.get("at"))) and at <= a), {})
                if reviewed.get("outcome") == "blocked":
                    category = "fixing_findings"
            intervals.append({"start": a.isoformat(), "end": b.isoformat(), "category": category,
                              "kind": "working" if category in categories[:4] else
                                      "waiting" if category in categories[4:7] else "unknown"})
            if category == "unknown":
                if (index := attempt(number, a, idle=number is None)) is not None:
                    unknown_rounds.add(index)
                continue
            seconds = (b - a).total_seconds()
            totals[category] = (totals[category] or 0) + seconds
            # Idle time has no run's round tag; it belongs to the latest started round.
            if (index := attempt(number, a, idle=category == "nothing_running")) is not None:
                by_category = per_attempt.setdefault(index, {})
                by_category[category] = by_category.get(category, 0) + seconds
                if category == "waiting_for_owner":
                    finished_wait = merged or any(x <= a and y >= b for x, y in closed_owner_spans)
                    if finished_wait or merged:
                        owner_done[index] = owner_done.get(index, 0) + seconds
                    else:
                        owner_open.add(index)
    totals = {k: round(v, 3) if v is not None else None for k, v in totals.items()}
    return totals, per_attempt, owner_done, owner_open, intervals, unknown_rounds, end


def build_rounds(
    events: list[dict[str, Any]],
    timings: list[dict[str, Any]],
    attempts: list[dict[str, Any]],
    *,
    summary: dict[str, Any] | None,
    attempt: Callable[..., int | None],
    per_attempt: dict[int, dict[str, float]],
    owner_done: dict[int, float],
    owner_open: set[int],
    unknown_rounds: set[int],
    complete_since: datetime | None,
    work_category: Callable[[int | None], str],
    duration_fn: Callable[[float | None], str],
    mark_fn: Callable[[dict[str, Any]], str],
) -> tuple[list[dict[str, Any]], dict[str, None], bool]:
    """Assemble human-readable per-round summary rows and repeat-finding history."""
    # A published summary carries the finding history of the rounds it replaced.
    rounds: list[dict[str, Any]] = []
    seen = dict.fromkeys((summary or {}).get("seen", []))
    first_review = next((r for r in attempts if r["result"] or r["review_timings"]), {})
    known_history = summary["known"] if summary else first_review.get("number") == 1
    timing_rows: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for timing in timings:
        step = timing.get("step")
        if (step in ("worker round", "test run", "review", "CI wait")
                and (at := when(timing.get("start")))
                and (index := attempt(timing.get("round"), at)) is not None):
            timing_rows.setdefault((index, step), []).append(timing)

    for index, current in enumerate(attempts):
        number, worker_round, result = current["number"], current["worker_round"], current["result"]
        findings = result.get("findings") if isinstance(result.get("findings"), list) else None
        comparable = findings is not None and (known_history or all(
            mark_fn(f) in seen for f in findings))
        fresh = sum(mark_fn(f) not in seen for f in findings) if comparable else None
        observed_repeats = sum(mark_fn(f) in seen for f in findings or [])
        repeats = observed_repeats if comparable or observed_repeats else None
        for mark in map(mark_fn, findings or []):  # A repeat moves to the newest end.
            seen.pop(mark, None)
            seen[mark] = None
        if (result or current["review_timings"]) and findings is None:
            known_history = False
        steps: list[str] = []
        # A fallback can run another tool in the same turn; use its latest start.
        worker = next((e for e in reversed(events) if e.get("event") == "run start"
                       and e.get("kind") in ("work", "worker") and e.get("effort")
                       and (at := when(e.get("at")))
                       and attempt(e.get("round"), at) == index), None)
        if worker is None:
            worker = next((t for t in reversed(timing_rows.get((index, "worker round"), []))
                           if t.get("effort")), {})
        # A worker has a known turn number before close assigns a review number.
        # Keep earlier reviews with unknown ordinals unknown, as before.
        if number is None and not (result or current["review_timings"]) and (
                worker or timing_rows.get((index, "worker round"))):
            number = worker_round
        if effort := worker.get("effort"):
            steps.append(f"built at {effort}" + (" requested" if worker.get("requested") else ""))
        for step, label in (("worker round", "work"), ("test run", "tests"), ("review", "review"), ("CI wait", "CI")):
            rows = current["review_timings"] if step == "review" else timing_rows.get((index, step), [])
            if not rows:
                continue
            if step == "worker round":
                label = work_category(worker_round).replace("_", " ")
            outcomes = []
            for timing in rows:
                outcome = timing.get("outcome") or "unknown"
                if step == "CI wait" and outcome == "failed":
                    matched = sum(e.get("event") == "CI result" and e.get("outcome") == "failed"
                                  and e.get("round") == worker_round and e.get("start") == timing.get("start")
                                  for e in events)
                    failed = sum(t.get("step") == step and t.get("outcome") == "failed"
                                 and t.get("round") == worker_round and t.get("start") == timing.get("start")
                                 for t in timings)
                    if matched != failed:
                        outcome = "unknown"
                outcomes.append(str(outcome).replace("_", " "))
            if len(outcomes) > 3:  # Many retries name their first and last result.
                outcomes = [outcomes[0], f"{len(outcomes) - 2} more", outcomes[-1]]
            categories = {"worker round": ("building", "fixing_findings"), "test run": ("own_tests",),
                          "review": ("reviewing",), "CI wait": ("waiting_for_ci",)}[step]
            times = [per_attempt.get(index, {}).get(c) for c in categories]
            seconds = sum(t for t in times if t is not None) if any(t is not None for t in times) else None
            steps.append(f"{label} {', then '.join(outcomes)} ({duration_fn(round(seconds, 3) if seconds is not None else None)})")
        if not timing_rows.get((index, "worker round")):
            steps.extend(f"{category.replace('_', ' ')} {duration_fn(seconds)}"
                         for category in ("building", "fixing_findings")
                         if (seconds := per_attempt.get(index, {}).get(category)))
        for category, label in (("waiting_in_line", "in line"), ("waiting_for_owner", "waiting for the owner")):
            seconds = (owner_done.get(index) if category == "waiting_for_owner"
                       else per_attempt.get(index, {}).get(category))
            if seconds is not None:
                steps.append(f"{label} {duration_fn(round(seconds, 3))}")
            if category == "waiting_for_owner" and index in owner_open:
                steps.append(f"{label} (ongoing)")
        titles = "; ".join(f"{f.get('priority') or 'unknown'} {f.get('title') or 'unknown'} ({f.get('file') or 'unknown'})"
                           for f in findings or [])
        steps.append(f"findings: {fresh if fresh is not None else 'unknown'} new, {repeats if repeats is not None else 'unknown'} repeated"
                     + (f" — {titles}" if titles else ""))
        rounds.append({"round": number, "worker_round": worker_round,
                       "reviewed": bool(result or current["review_timings"]),
                       "line": f"Round {number if number is not None else 'unknown'}: " + "; ".join(steps),
                       "findings": findings, "new_findings": fresh, "repeat_findings": repeats,
                       "seconds": {c: round(v, 3) for c, v in per_attempt.get(index, {}).items()},
                       "seconds_known": bool(complete_since and current["start"]
                                             and current["start"] >= complete_since
                                             and index not in unknown_rounds)})
    return rounds, seen, known_history
