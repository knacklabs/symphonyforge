"""Review, CI, story-touch, and AI usage cost metrics for the CTO board."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import statistics
import sys
from typing import Any

from forge.workflows import (
    board_reads,
    item_usage,
    owner_touches,
    repo_runtime as repo,
    run_usage,
    story,
    time_records,
    usage_rates,
)

Item = dict[str, Any]

_ORIGINALS: dict[str, Any] = {}


def _seam(name: str, local: Any) -> Any:
    """Resolve a re-exported helper or constant from forge.workflows.board_cto when patched there."""
    mod = sys.modules.get("forge.workflows.board_cto")
    if mod is not None and name in mod.__dict__:
        current = mod.__dict__[name]
        if current is not _ORIGINALS.get(name):
            return current
    return local


def _is_non_ai_review(event: Item) -> bool:
    """True for mechanical, explicitly skipped, or failed-to-finish review results."""
    return bool(
        event.get("mechanical")
        or event.get("skipped")
        or event.get("mechanical_reason")
        or event.get("outcome") == "failed"
    )


def _single_review_outcome(events: list[Item], timings: list[Item]) -> str | None:
    """Resolve the finalized outcome of a single completed AI review round."""
    is_non_ai = _seam("_is_non_ai_review", _is_non_ai_review)
    results = [e for e in events if e.get("event") == "review result" and not is_non_ai(e)]
    dispositions = [e for e in events if e.get("event") == "review disposition" and not is_non_ai(e)]
    by_id: dict[str, str] = {}
    for event in dispositions:
        rid, outcome = event.get("review_id"), event.get("outcome")
        if isinstance(rid, str) and outcome in ("clean", "blocked"):
            by_id[rid] = outcome
    if results:
        last = results[-1]
        rid = last.get("id")
        if isinstance(rid, str) and rid in by_id:
            return by_id[rid]
        if last.get("outcome") in ("clean", "blocked"):
            return str(last["outcome"])
    if dispositions:
        outcome = dispositions[-1].get("outcome")
        if outcome in ("clean", "blocked"):
            return str(outcome)
    review_timings = [t for t in timings if t.get("step") == "review" and t.get("outcome") in ("clean", "blocked")]
    if review_timings:
        return str(review_timings[-1]["outcome"])
    return None


def _count_ci_failures(events: list[Item], timings: list[Item]) -> int:
    """Count each failed CI wait once across CI result events and CI wait timings."""
    seen: set[tuple[Any, Any]] = set()
    rounds_without_start: set[Any] = set()
    failures = 0
    for event in events:
        if event.get("event") == "CI result" and event.get("outcome") == "failed":
            start = event.get("start")
            rnd = event.get("round")
            if start is not None:
                key = (rnd, start)
                if key in seen:
                    continue
                seen.add(key)
            else:
                rounds_without_start.add(rnd)
            failures += 1
    for timing in timings:
        if timing.get("step") == "CI wait" and timing.get("outcome") == "failed":
            start = timing.get("start")
            rnd = timing.get("round")
            if start is not None:
                key = (rnd, start)
                if key in seen:
                    continue
                seen.add(key)
            elif rnd in rounds_without_start:
                continue
            else:
                rounds_without_start.add(rnd)
            failures += 1
    return failures


def _human_touch_count(top: Path, key: str, state: Item, events: list[Item]) -> int | None:
    """Match time_records.how_it_went() using the combined item state (including published touch_merge)."""
    tracked, touches = owner_touches.evidence(top, key, state, events=events)
    merge = state.get("touch_merge")
    if merge and merge != "automated":
        touches.add(merge)
    if tracked and merge:
        return len(touches)
    return None


def _has_non_failed_ai_review(entry: Item, events: list[Item]) -> bool:
    """True if a round entry lacking findings represents at least one non-failed AI review."""
    if entry.get("first") is not None:
        return True
    round_num = entry.get("round")
    worker_round = entry.get("worker_round")
    matching = [
        event for event in events
        if event.get("event") in ("review result", "review disposition")
        and (
            (round_num is not None and (event.get("review_round") == round_num or event.get("round") == round_num))
            or (worker_round is not None and event.get("round") == worker_round)
        )
    ]
    if not matching:
        return True
    is_non_ai = _seam("_is_non_ai_review", _is_non_ai_review)
    return any(not is_non_ai(event) for event in matching)


def _blocking_findings(events: list[Item], rounds: list[Item] = ()) -> tuple[int, int]:
    """Count confirmed blocking findings (`disposition == 'blocked'`) and unknown dispositions on blocked AI reviews."""
    is_non_ai = _seam("_is_non_ai_review", _is_non_ai_review)
    results = [e for e in events if e.get("event") == "review result" and not is_non_ai(e)]
    dispositions = [e for e in events if e.get("event") == "review disposition" and not is_non_ai(e)]
    by_id: dict[str, Item] = {}
    for event in dispositions:
        rid = event.get("review_id")
        if isinstance(rid, str):
            by_id[rid] = event
    finalized: list[Item] = []
    seen_ids: set[str] = set()
    for result in results:
        rid = result.get("id")
        if isinstance(rid, str) and rid in by_id:
            merged_event = dict(by_id[rid])
            if merged_event.get("round") is None and result.get("round") is not None:
                merged_event["round"] = result["round"]
            if merged_event.get("review_round") is None and result.get("review_round") is not None:
                merged_event["review_round"] = result["review_round"]
            finalized.append(merged_event)
            seen_ids.add(rid)
        else:
            finalized.append(result)
    for rid, event in by_id.items():
        if rid not in seen_ids:
            finalized.append(event)

    caught = 0
    unknown = 0
    event_rounds: set[Any] = set()
    for event in finalized:
        rnd = event.get("review_round") or event.get("round")
        if rnd is not None:
            event_rounds.add(rnd)
        if event.get("outcome") != "blocked":
            continue
        findings = event.get("findings")
        if not isinstance(findings, list):
            continue
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            disp = finding.get("disposition")
            if disp is None:
                unknown += 1
            elif disp == "blocked":
                caught += 1
    # Settled summary rounds no longer appear in events; count only confirmed blocking dispositions there.
    for entry in rounds:
        rnd = entry.get("round")
        if rnd is not None and rnd in event_rounds:
            continue
        findings = entry.get("findings")
        if not isinstance(findings, list):
            continue
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            disp = finding.get("disposition")
            if disp is None:
                unknown += 1
            elif disp == "blocked":
                caught += 1
    return caught, unknown


def _story_finished_at(parent: Item, story_state: Item, children: list[Item]) -> datetime | None:
    """Resolve a completed story's recorded finish date before falling back to parent merged_at."""
    finished = board_reads._when(story_state.get("finished"))
    if finished is not None:
        return finished
    step_dates = [
        at for step in story_state.get("steps") or []
        if isinstance(step, dict) and step.get("step") in ("done", "merged")
        and (at := board_reads._when(step.get("at"))) is not None
    ]
    if step_dates:
        return max(step_dates)
    merged_map = story_state.get("merged")
    if isinstance(merged_map, dict) and merged_map:
        mapped_dates = [at for raw in merged_map.values() if (at := board_reads._when(raw)) is not None]
        if len(mapped_dates) == len(merged_map):
            return max(mapped_dates)
    if children:
        child_dates = [at for child in children if (at := board_reads._when(child.get("merged_at"))) is not None]
        if len(child_dates) == len(children):
            return max(child_dates)
    return board_reads._when(parent.get("merged_at"))


def _story_metrics(
    top: Path,
    view: Item,
    bounds: tuple[datetime, datetime] | None,
    stories: dict[str, Item],
    states: dict[str, Item],
    best: dict[str, Item],
    events_by_item: dict[str, list[Item]],
    timings_by_item: dict[str, list[Item]],
    cached_prs: dict[str, Item],
    selected_data: dict[str, Item],
) -> tuple[int | None, float | None, int]:
    """Compute completed stories and bounded story touches within the 6-week window using cached records only."""
    if bounds is None:
        return None, None, 0
    window_start, window_end = bounds
    completed_count = 0
    story_touches: list[int] = []
    for parent in view.get("items") or []:
        if not isinstance(parent, dict) or parent.get("kind") != "story":
            continue
        if parent.get("stage") not in ("done", "merged") and parent.get("state") != "done":
            continue
        children = [
            child for child in parent.get("children") or []
            if isinstance(child, dict) and child.get("kind") == "task"
        ]
        story_id = str(parent.get("id") or "")
        story_rel = repo.state_path(story_id)
        raw_story = states.get(story_rel) or best.get(story_rel) or {}
        story_state = {**raw_story, **(stories.get(story_id) or {})}
        merged_at = _seam("_story_finished_at", _story_finished_at)(parent, story_state, children)
        if merged_at is None or not (window_start <= merged_at < window_end):
            continue
        completed_count += 1

        if not children:
            continue
        tracked, touches = owner_touches.evidence(
            top, story_id, story_state, events=events_by_item.get(story_id, []),
        )
        if not tracked:
            continue
        all_touches = set(touches)
        complete = True
        for child in children:
            child_key = str(child.get("id") or "")
            data = selected_data.get(child_key)
            if data is None:
                c_rel = repo.state_path(child_key)
                c_state = dict(states.get(c_rel) or best.get(c_rel) or {})
                c_state["status"] = "merged"
                c_branch = str(c_state.get("branch") or f"task/{child_key.replace('/', '-')}")
                pr = cached_prs.get(c_branch) or {}
                body = pr.get("body") if isinstance(pr.get("body"), str) else ""
                data = time_records.combined(
                    top,
                    child_key,
                    c_state,
                    body,
                    events=events_by_item.get(child_key, []),
                    timings=timings_by_item.get(child_key, []),
                    ended_at=pr.get("mergedAt") or child.get("merged_at"),
                )
            c_state = data.get("state") or {}
            c_events = data.get("events") or []
            c_tracked, c_touches = owner_touches.evidence(top, child_key, c_state, events=c_events)
            c_merge = c_state.get("touch_merge")
            if not (c_tracked and c_merge):
                complete = False
                break
            all_touches.update(c_touches)
            if c_merge != "automated":
                all_touches.add(c_merge)
        if complete:
            story_touches.append(len(all_touches))

    median_story_touches = round(statistics.median(story_touches), 1) if story_touches else None
    return completed_count, median_story_touches, len(story_touches)


_BILLABLE_TOKEN_FIELDS: tuple[str, ...] = (
    "uncached_input_tokens",
    "cache_read_tokens",
    "cache_write_5m_tokens",
    "cache_write_1h_tokens",
    "cache_write_tokens",
    "output_tokens",
)


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _time_split_pct(active_sum: float, wait_sum: float, unknown_sum: float) -> dict[str, int] | None:
    """Return integer active/waiting/untracked shares summing cleanly to 100."""
    total = active_sum + wait_sum + unknown_sum
    if total <= 0:
        return None
    raw = [
        ("active_pct", 100.0 * active_sum / total),
        ("waiting_pct", 100.0 * wait_sum / total),
        ("untracked_pct", 100.0 * unknown_sum / total),
    ]
    floors = {k: int(v) for k, v in raw}
    remainder = 100 - sum(floors.values())
    for k, _ in sorted(raw, key=lambda pair: -(pair[1] - int(pair[1])))[:remainder]:
        floors[k] += 1
    return floors


def _pct_delta(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None or previous <= 0:
        return None
    return round(100.0 * (current - previous) / previous, 1)


def _billable_tokens(mapping: Item) -> int:
    """Sum billable token fields without double-counting reasoning_tokens."""
    total = 0
    for field in _seam("_BILLABLE_TOKEN_FIELDS", _BILLABLE_TOKEN_FIELDS):
        value = mapping.get(field)
        if type(value) is int and value >= 0:
            total += value
    return total


def _has_measured_billable_tokens(mapping: Item) -> bool:
    return any(type(mapping.get(field)) is int and mapping[field] >= 0 for field in _seam("_BILLABLE_TOKEN_FIELDS", _BILLABLE_TOKEN_FIELDS))


def _usage_groups(events: list[Item], published: Item) -> list[Item]:
    # compact_usage handles settled runs and the time cutoff. Some snapshots also
    # identify individual attempts, which may share a run with an unsettled retry.
    settled = set(published.get("settled_attempts") or [])
    if settled:
        runs = {r["run_id"] for r in run_usage.attempts(events) if r["attempt_id"] in settled and r["run_id"]}
        events = [e for e in events if not (
            (e.get("event") == run_usage.EVENT and e.get("attempt_id") in settled)
            or (e.get("event") == "run end" and e.get("run_id") in runs)
        )]
    groups = item_usage.all_groups(item_usage.board_item_usage(events, published))
    if not (published.get("incomplete_history") and published.get("until")):
        return groups
    if settled or published.get("settled_runs") or published.get("open_attempts"):
        return groups

    # Old incomplete records can have a cutoff but no identities. Compare whole
    # groups instead of adding overlapping receipts to the published totals.
    def key(group: Item) -> tuple:
        return tuple(group.get(field) for field in ("model", "activity", "billing", "price_date"))

    best = {key(g): g for g in groups}
    for group in item_usage.all_groups(item_usage.board_item_usage(events)):
        prior = best.get(key(group))
        if prior is None or (
            group["attempts"] >= prior["attempts"]
            and group["attempts"] - group["unknown_attempts"] >= prior["attempts"] - prior["unknown_attempts"]
            and all((group["tokens"].get(f) or 0) >= (prior["tokens"].get(f) or 0) for f in _seam("_BILLABLE_TOKEN_FIELDS", _BILLABLE_TOKEN_FIELDS))
        ):
            best[key(group)] = group
    return list(best.values())


def _item_usage_summary(events: list[Item], published_usage: Item | None) -> Item:
    groups = _seam("_usage_groups", _usage_groups)(events, published_usage or {})
    incomplete = bool((published_usage or {}).get("incomplete_history"))
    billable = _seam("_billable_tokens", _billable_tokens)
    has_measured = _seam("_has_measured_billable_tokens", _has_measured_billable_tokens)
    tokens = sum(billable(g.get("tokens") or {}) for g in groups if isinstance(g.get("tokens"), dict))
    measured = any(
        has_measured(g.get("tokens") or {})
        for g in groups
        if isinstance(g.get("tokens"), dict)
    )
    rates = _seam("usage_rates", usage_rates)
    estimate = rates.estimate_cost(groups, has_legacy_unknown=incomplete)
    equivalent_estimate = rates.estimate_cost(
        groups, has_legacy_unknown=incomplete, include_non_api=True,
    )
    return {
        "groups": groups,
        "incomplete_history": incomplete,
        "tokens": tokens,
        "measured": measured,
        "estimate": estimate,
        "equivalent_estimate": equivalent_estimate,
    }


def _story_read_usage(
    top: Path,
    selected_rows: list[Item],
    stories: dict[str, Item],
    history: Item,
    events_by_item: dict[str, list[Item]],
) -> tuple[list[Item], bool, int]:
    """Read each unique parent story's own cold-read usage snapshot exactly once."""
    parent_keys: list[str] = []
    seen: set[str] = set()
    for row in selected_rows:
        if row.get("kind") != "task":
            continue
        key = str(row.get("id") or "")
        parent_key, sep, _ = key.partition("/")
        if sep and parent_key and parent_key not in seen:
            seen.add(parent_key)
            parent_keys.append(parent_key)
    if not parent_keys:
        return [], False, 0

    completed_keys = {
        k for k, st in stories.items()
        if isinstance(st, dict) and st.get("status") == "done"
    }
    landed = history.get("landed")
    all_groups: list[Item] = []
    any_incomplete = False
    for story_key in parent_keys:
        where = landed if story_key in completed_keys else story.plan_ref(top, story_key, history)
        notes = board_reads._read(top, where, f"plans/{story_key}.read.md", history)
        saved = item_usage.parse_read_usage(story._record(notes)[0].get("usage"))
        snapshot = item_usage.board_item_usage(
            events_by_item.get(story_key, []),
            saved,
            is_read_snapshot=True,
        )
        if snapshot:
            all_groups.extend(item_usage.all_groups(snapshot))
            if snapshot.get("incomplete_history"):
                any_incomplete = True
    merged_groups = item_usage.merge_groups(all_groups) if all_groups else []
    read_groups = [g for g in merged_groups if g.get("activity") == "read"]
    billable = _seam("_billable_tokens", _billable_tokens)
    tokens = sum(
        billable(g.get("tokens") or {})
        for g in read_groups
        if isinstance(g.get("tokens"), dict)
    )
    return read_groups, any_incomplete, tokens


def _model_billing(groups: list[Item]) -> str:
    billings = {str(g.get("billing") or "unknown") for g in groups if (g.get("attempts") or 0) > 0}
    if not billings:
        return "unknown"
    if len(billings) == 1:
        only = next(iter(billings))
        return only if only in ("api_key", "plan", "unknown") else "unknown"
    return "mixed"


def _rework_cost_metrics(
    rework_receipts_by_item: list[list[Item]],
    total_tokens: int,
    rates: Any,
    billable: Any,
    has_measured: Any,
) -> dict[str, Any]:
    first_pass_tokens = 0
    rework_tokens = 0
    first_pass_groups: list[Item] = []
    rework_groups: list[Item] = []
    rework_tax_measured_items = 0
    for receipts in rework_receipts_by_item:
        item_has_tagged = False
        for receipt in receipts:
            rnd = receipt.get("round")
            if type(rnd) is not int or rnd < 1:
                continue
            if not has_measured(receipt):
                continue
            tok = billable(receipt)
            item_has_tagged = True
            group = {
                "activity": receipt.get("activity") or "build",
                "model": receipt.get("model"),
                "billing": receipt.get("billing") or "unknown",
                "price_date": receipt.get("price_date") or str(receipt.get("ended_at") or receipt.get("at") or "")[:10],
                "attempts": 1,
                "unknown_attempts": 0,
                "duration_seconds": float(receipt.get("duration_seconds") or 0.0),
                "tokens": {
                    field: int(receipt.get(field) or 0)
                    for field in (
                        "uncached_input_tokens", "cache_read_tokens",
                        "cache_write_5m_tokens", "cache_write_1h_tokens",
                        "cache_write_tokens", "output_tokens",
                    )
                },
            }
            if rnd == 1:
                first_pass_tokens += tok
                first_pass_groups.append(group)
            else:
                rework_tokens += tok
                rework_groups.append(group)
        if item_has_tagged:
            rework_tax_measured_items += 1

    round_tagged_tokens = first_pass_tokens + rework_tokens
    rework_tax_pct = (
        round(100.0 * rework_tokens / round_tagged_tokens, 1)
        if round_tagged_tokens > 0
        else None
    )

    def _cost_share(include_non_api: bool) -> float | None:
        if not first_pass_groups and not rework_groups:
            return None
        f_est = rates.estimate_cost(first_pass_groups, has_legacy_unknown=False, include_non_api=include_non_api)
        r_est = rates.estimate_cost(rework_groups, has_legacy_unknown=False, include_non_api=include_non_api)
        valid_states = {"complete", "empty"}
        if first_pass_groups and f_est["status"] not in valid_states:
            return None
        if rework_groups and r_est["status"] not in valid_states:
            return None
        f_usd = float(f_est["usd"] or 0.0)
        r_usd = float(r_est["usd"] or 0.0)
        total_usd = f_usd + r_usd
        return round(100.0 * r_usd / total_usd, 1) if total_usd > 0 else None

    return {
        "first_pass_tokens": first_pass_tokens,
        "rework_tokens": rework_tokens,
        "round_tagged_tokens": round_tagged_tokens,
        "rework_tax_pct": rework_tax_pct,
        "rework_cost_pct": _cost_share(include_non_api=False),
        "equivalent_rework_cost_pct": _cost_share(include_non_api=True),
        "rework_tax_coverage_pct": (
            round(100.0 * round_tagged_tokens / total_tokens, 1) if total_tokens > 0 else None
        ),
        "rework_tax_measured_items": rework_tax_measured_items,
    }


def _build_ai_cost(
    item_usages: list[Item],
    rework_receipts_by_item: list[list[Item]],
    story_read_groups: list[Item],
    story_reads_incomplete: bool,
    story_reads_tokens: int,
    items_analyzed: int,
    stories_completed: int | None = None,
) -> Item:
    merge_groups_all: list[Item] = []
    merge_incomplete = False
    merge_tokens = 0
    measured_usage_items = 0
    priced_items = 0
    plan_only_items = 0
    merge_priced_usd = 0.0
    equiv_priced_items = 0
    merge_equiv_usd = 0.0

    for usage in item_usages:
        merge_groups_all.extend(usage["groups"])
        if usage["incomplete_history"]:
            merge_incomplete = True
        merge_tokens += usage["tokens"]
        if usage["measured"]:
            measured_usage_items += 1
        est = usage["estimate"]
        if est["usd"] is not None:
            priced_items += 1
            merge_priced_usd += float(est["usd"])
        elif est["status"] == "on_plan":
            plan_only_items += 1
        equiv_est = usage["equivalent_estimate"]
        if equiv_est["usd"] is not None:
            equiv_priced_items += 1
            merge_equiv_usd += float(equiv_est["usd"])

    rates = _seam("usage_rates", usage_rates)
    story_reads_est = rates.estimate_cost(
        story_read_groups,
        has_legacy_unknown=story_reads_incomplete,
    )
    story_reads_equiv = rates.estimate_cost(
        story_read_groups,
        has_legacy_unknown=story_reads_incomplete,
        include_non_api=True,
    )
    team_groups = item_usage.merge_groups(merge_groups_all, story_read_groups)
    team_incomplete = merge_incomplete or story_reads_incomplete
    team_est = rates.estimate_cost(team_groups, has_legacy_unknown=team_incomplete)
    team_equiv = rates.estimate_cost(
        team_groups,
        has_legacy_unknown=team_incomplete,
        include_non_api=True,
    )
    total_tokens = merge_tokens + story_reads_tokens

    act_buckets: dict[str, list[Item]] = {}
    for group in team_groups:
        act = group.get("activity")
        if act in ("build", "review", "read"):
            act_buckets.setdefault(act, []).append(group)
    billable = _seam("_billable_tokens", _billable_tokens)
    has_measured = _seam("_has_measured_billable_tokens", _has_measured_billable_tokens)
    model_billing = _seam("_model_billing", _model_billing)
    by_activity: list[Item] = []
    for act in sorted(act_buckets):
        groups = act_buckets[act]
        est = rates.estimate_cost(groups, has_legacy_unknown=False)
        equiv_est = rates.estimate_cost(groups, has_legacy_unknown=False, include_non_api=True)
        tok = sum(billable(g.get("tokens") or {}) for g in groups if isinstance(g.get("tokens"), dict))
        by_activity.append({
            "activity": act,
            "tokens": tok,
            "cost_usd": est["usd"],
            "cost_status": est["status"],
            "equivalent_cost_usd": equiv_est["usd"],
            "equivalent_cost_status": equiv_est["status"],
            "attempts": est["attempts"],
            "reported_attempts": max(0, est["attempts"] - est["unknown_attempts"]),
            "unknown_attempts": est["unknown_attempts"],
            "plan_attempts": est["plan_attempts"],
        })

    model_buckets: dict[str, list[Item]] = {}
    for group in team_groups:
        raw_model = group.get("model")
        model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else "unknown"
        model_buckets.setdefault(model, []).append(group)
    model_rows: list[Item] = []
    for model, groups in model_buckets.items():
        est = rates.estimate_cost(groups, has_legacy_unknown=False)
        equiv_est = rates.estimate_cost(groups, has_legacy_unknown=False, include_non_api=True)
        tok = sum(billable(g.get("tokens") or {}) for g in groups if isinstance(g.get("tokens"), dict))
        model_rows.append({
            "model": model,
            "tokens": tok,
            "cost_usd": est["usd"],
            "cost_status": est["status"],
            "equivalent_cost_usd": equiv_est["usd"],
            "equivalent_cost_status": equiv_est["status"],
            "attempts": est["attempts"],
            "reported_attempts": max(0, est["attempts"] - est["unknown_attempts"]),
            "unknown_attempts": est["unknown_attempts"],
            "billing": model_billing(groups),
        })
    model_rows.sort(
        key=lambda entry: (
            -max(entry["cost_usd"] or 0.0, entry["equivalent_cost_usd"] or 0.0),
            -entry["tokens"],
            entry["model"].casefold(),
        )
    )
    by_model = model_rows[:6]

    rework_info = _rework_cost_metrics(rework_receipts_by_item, total_tokens, rates, billable, has_measured)
    round_tagged_tokens = rework_info["round_tagged_tokens"]

    story_div = stories_completed if isinstance(stories_completed, int) and stories_completed > 0 else None
    cost_per_story_usd = (
        round(team_est["usd"] / story_div, 2)
        if story_div and team_est["usd"] is not None
        else None
    )
    equiv_cost_per_story_usd = (
        round(team_equiv["usd"] / story_div, 2)
        if story_div and team_equiv["usd"] is not None
        else None
    )

    return {
        "status": team_est["status"],
        "total_cost_usd": team_est["usd"],
        "merge_cost_usd": round(merge_priced_usd, 2) if priced_items > 0 else None,
        "cost_per_merge_usd": round(merge_priced_usd / priced_items, 2) if priced_items > 0 else None,
        "cost_per_story_usd": cost_per_story_usd,
        "equivalent_cost_usd": team_equiv["usd"],
        "equivalent_cost_status": team_equiv["status"],
        "equivalent_merge_cost_usd": round(merge_equiv_usd, 2) if equiv_priced_items > 0 else None,
        "equivalent_cost_per_merge_usd": round(merge_equiv_usd / equiv_priced_items, 2) if equiv_priced_items > 0 else None,
        "equivalent_cost_per_story_usd": equiv_cost_per_story_usd,
        "priced_items": priced_items,
        "equivalent_priced_items": equiv_priced_items,
        "plan_only_items": plan_only_items,
        "measured_usage_items": measured_usage_items,
        "usage_coverage_pct": round(100.0 * measured_usage_items / items_analyzed, 1) if items_analyzed > 0 else None,
        "story_reads_tokens": story_reads_tokens,
        "story_reads_cost_usd": story_reads_est["usd"],
        "story_reads_cost_status": story_reads_est["status"],
        "story_reads_equivalent_cost_usd": story_reads_equiv["usd"],
        "story_reads_equivalent_cost_status": story_reads_equiv["status"],
        "total_tokens": total_tokens,
        "tokens_per_merge": round(merge_tokens / measured_usage_items) if measured_usage_items > 0 else None,
        "by_activity": by_activity,
        "by_model": by_model,
        "first_pass_tokens": rework_info["first_pass_tokens"],
        "rework_tokens": rework_info["rework_tokens"],
        "round_tagged_tokens": round_tagged_tokens,
        "rework_tax_pct": rework_info["rework_tax_pct"],
        "rework_cost_pct": rework_info["rework_cost_pct"],
        "equivalent_rework_cost_pct": rework_info["equivalent_rework_cost_pct"],
        "rework_tax_coverage_pct": rework_info["rework_tax_coverage_pct"],
        "merge_token_coverage_pct": round(100.0 * round_tagged_tokens / merge_tokens, 1) if merge_tokens else None,
        "rework_tax_measured_items": rework_info["rework_tax_measured_items"],
    }


_ORIGINALS.update({
    name: globals()[name]
    for name in (
        "_BILLABLE_TOKEN_FIELDS",
        "_billable_tokens",
        "_has_measured_billable_tokens",
        "_is_non_ai_review",
        "_model_billing",
        "_story_finished_at",
        "_usage_groups",
        "usage_rates",
    )
})
