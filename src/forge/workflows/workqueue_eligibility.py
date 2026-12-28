"""Start-eligibility evaluation for unstarted approved story parts, below `workqueue`."""
from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from forge.git import transport
from forge.workflows import (
    approval,
    board_reads as board,
    dependency_time,
    plan_records,
    plan_scope,
    read_notes,
    repo_runtime as repo,
    stops,
    task_records as task,
    work_queue,
)
from forge.workflows.lane_state import _ordered as _ordered, _saved as _saved
from forge.workflows.work_queue import eligibility_history as eligibility_history

Item = dict[str, Any]
APPROVER_WAIT = (
    "Automatic start cannot verify the approver. "
    "Assign it to yourself with forge assign, or start it manually with forge task start."
)
_UNSET = object()


@dataclass(frozen=True)
class PartEligibility:
    """Structured eligibility for one unstarted story part, shared across queue, next and runner."""
    item: str
    story: str
    part: str
    blockers: tuple[str, ...]
    assignee: str | None
    who: str
    can_start_manually: bool
    can_start_automatically: bool
    stacked_base: str | None = None
    manual_error: repo.Refused | None = None
    hold: tuple[str, str] | None = None
    plan_wait: tuple[str, str] | None = None
    approver_wait: bool = False


@dataclass(frozen=True)
class EligibilityPlan:
    """Ordered unstarted-part eligibility and whether any eligible part waits on remote work."""
    parts: tuple[PartEligibility, ...]
    waiting_elsewhere: bool = False


def blocked_story(key: str, exc: Exception) -> PartEligibility:
    """Structured eligibility blocker for one story whose plan cannot be read or merged."""
    return PartEligibility(
        item=key,
        story=key,
        part="",
        blockers=(),
        assignee=None,
        who="approver",
        can_start_manually=False,
        can_start_automatically=False,
        manual_error=exc if isinstance(exc, repo.Refused) else None,
        plan_wait=work_queue.plan_blocker(exc),
    )


def story_blockers(
    top: Path, history: Item, keys: Iterable[str], prs: dict[str, Item], merged: set[str],
) -> dict[str, PartEligibility]:
    """Story-level plan blockers derived from start_eligibility."""
    return {
        entry.story: entry
        for entry in start_eligibility(
            top, history=history, candidates=keys, prs=prs, merged_prs=merged,
        ).parts
        if not entry.part and entry.plan_wait
    }


def ordered_ids(top: Path, ids: Iterable[str]) -> list[str]:
    return _ordered(_saved(top), ids)


def incomplete_task_checkout(top: Path, item: str, branch: str, tree: Path | None, history: Item | None = None) -> bool:
    """Whether a local task checkout has no committed task state on its local or remote branch."""
    if tree is None or not branch.startswith("task/"):
        return False
    rel = repo.state_path(item)
    if history is not None and "ref_states" in history:
        refs = history["ref_states"]
        return f"refs/heads/{branch}" in refs and rel not in refs.get(f"refs/heads/{branch}", {}) and rel not in refs.get(f"refs/remotes/origin/{branch}", {})
    return (task.show(branch, rel, top) is None and task.show(f"origin/{branch}", rel, top) is None
            and repo.run("git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", cwd=top).returncode == 0)


def _approval_current(key: str, record: Item, plan: str, path: Path | None) -> bool:
    if path is not None:
        return approval.waiting_digest(key, path) is None
    approved = (record.get("approval") or {}).get("hash")
    return not approved or approved == plan_records.approval_hash(plan)


def _plan_wait(top: Path, key: str, record: Item, plan: str, path: Path | None,
               history: Item | None) -> tuple[str, str] | None:
    main = history["landed"] if history is not None else plan_records.landed_ref(top)
    ref = plan_records.plan_ref(top, key, history)
    local_plan = path is not None and ref == f"story/{key}" and (path / "plans" / f"{key}.md").is_file()
    if local_plan:
        notes_path, state_path = path / "plans" / f"{key}.read.md", path / repo.state_path(key)
        notes = notes_path.read_text(encoding="utf-8") if notes_path.is_file() else ""
        saved = state_path.read_text(encoding="utf-8") if state_path.is_file() else ""
    elif history is not None:
        notes = board._read(top, path if path and ref == f"story/{key}" else ref, f"plans/{key}.read.md", history)
        saved = json.dumps(record)
    else:
        notes = plan_records.show(top, ref, f"plans/{key}.read.md") or ""
        saved = plan_records.show(top, ref, repo.state_path(key)) or json.dumps(record)
    try:
        if read_notes.rounds(notes, saved):
            read_notes.gate(key, f"plans/{key}.md", notes, repo.blob_hash(plan), plan, top)
    except repo.Refused:
        return "Waiting", "Wait for the updated plan to pass its review."
    if ref != main and plan_records.plan_behind(top, key, main, history):
        return "Needs you", "Bring the latest changes into the story plan."
    return None


def story_eligibility(
    top: Path,
    key: str,
    plan: str,
    record: Item,
    path: Path | None,
    parts: dict[str, Item],
    unstarted: Iterable[str],
    main: str,
    history: Item | None = None,
    *,
    busy: dict[str, list[str]] | None = None,
    owner_stops: dict[str, tuple[str, str]] | None = None,
    unavailable: set[str] | None = None,
    check_approval: bool = True,
    plan_wait: tuple[str, str] | None | object = _UNSET,
    check_viewer: bool = True,
    warn_login: bool = True,
    automatic_only: bool = False,
    in_flight: set[str] | None = None,
) -> dict[str, PartEligibility]:
    """Compute structured manual and automatic start eligibility for one story's unstarted parts."""
    names = list(unstarted)
    if not names:
        return {}
    if check_approval and not _approval_current(key, record, plan, path):
        return {}
    busy_map = task._started(main, top, history) if busy is None else busy
    story_wait = _plan_wait(top, key, record, plan, path, history) if plan_wait is _UNSET else plan_wait
    story_held = stops.stopped(top, key)
    story_owner = task.owner(plan)
    blocked_items = unavailable or set()
    active_children = in_flight or set()

    @cache
    def approver_ok() -> bool:
        return approval.runner_is_approver(top, key, record.get("approval") or {})

    @cache
    def viewer_login() -> str | None:
        return task.github_login(top, warn=warn_login)

    from forge.workflows import file_queue

    found: dict[str, PartEligibility] = {}
    queue_items = repo.command_fact(("file_queue items", main), top, lambda: file_queue.collect_items(top, main))
    for part in names:
        item = f"{key}/{part}"
        spec = parts[part]
        after = spec["after"] if "after" in spec else plan_scope.after_parts(top, key, spec, parts, history)
        scope = spec["scope"] if "scope" in spec else task.cell_list(spec.get("Scope", ""))
        explicit_pending = tuple(dep for dep in after
                                 if dep != item and (dep in active_children or not task._merged(main, dep, top)))
        queue_wait = file_queue.check_item(
            top, item, target_scope=scope, target_after=explicit_pending, main=main, items=queue_items,
        )
        pending_list = list(explicit_pending)
        if queue_wait is not None and queue_wait.blocker not in pending_list:
            pending_list.append(queue_wait.blocker)
        pending = tuple(pending_list)
        hold = (owner_stops.get(item) if owner_stops is not None
                else (("Held", "You paused this work.") if stops.stopped(top, item) else None))
        if story_held and hold is None:
            hold = ("Held", "You paused this work.")
        if automatic_only:
            stacked_base, manual_error = None, None
        else:
            stacked_base, manual_error = repo.command_fact(
                ("can start", item, tuple(after), tuple(scope), main), top,
                lambda item=item, after=after, scope=scope: dependency_time.can_start(
                    item, after, scope, busy_map, main, top))
        assignee = task.developer(spec) or story_owner
        who = assignee or "approver"
        manual_ready = hold is None and story_wait is None and manual_error is None
        auto_ready = (hold is None and story_wait is None and not explicit_pending
                      and queue_wait is None and item not in blocked_items)
        approver_wait = False
        if assignee:
            if check_viewer and (manual_ready or auto_ready):
                login = viewer_login()
                same_user = bool(login and assignee.casefold() == login.casefold())
                if manual_ready and login is not None and not same_user:
                    manual_ready = False
                if auto_ready and not same_user:
                    auto_ready = False
            elif not check_viewer:
                auto_ready = False
        elif auto_ready and not approver_ok():
            auto_ready = False
            approver_wait = True
        found[part] = PartEligibility(
            item=item,
            story=key,
            part=part,
            blockers=pending,
            assignee=assignee,
            who=who,
            can_start_manually=manual_ready,
            can_start_automatically=auto_ready,
            stacked_base=stacked_base,
            manual_error=manual_error,
            hold=hold,
            plan_wait=story_wait if isinstance(story_wait, tuple) else None,
            approver_wait=approver_wait,
        )
    return found


def _unstarted_row(entry: PartEligibility, title: Callable[[str], str]) -> tuple[str, str]:
    if entry.hold:
        return entry.hold
    if entry.plan_wait:
        return entry.plan_wait
    if entry.blockers or entry.manual_error:
        files = next((line.removeprefix("Scope overlap: ").rstrip(".")
                      for line in str(entry.manual_error or "").splitlines()
                      if line.startswith("Scope overlap: ")), "")
        blockers = ", ".join(f'“{title(dep)}”' for dep in entry.blockers)
        detail = f" before changing {files}" if files else ""
        return "Waiting", f"Wait for {blockers} to merge{detail}." if blockers else "Wait for earlier work to merge."
    if entry.approver_wait:
        return "Waiting", APPROVER_WAIT
    return "Can start now", "Start building."


def start_eligibility(
    top: Path,
    *,
    history: Item | None = None,
    local: Iterable[str] = (),
    unavailable: Iterable[str] = (),
    exclude: Iterable[str] = (),
    in_flight: Iterable[str] = (),
    candidates: Iterable[str] | None = None,
    record_waits: bool = False,
    prs: dict[str, Item] | None = None,
    merged_prs: set[str] | None = None,
) -> EligibilityPlan:
    """Return ordered eligibility for all unstarted approved story parts."""
    allowed = set(candidates) if candidates is not None else None
    if allowed is not None and not allowed:
        return EligibilityPlan((), waiting_elsewhere=False)
    with repo.command_cache(snapshot=True):
        if history is None:
            history = eligibility_history(top)
        else:
            transport.seed_history(top, history)
        return _start_eligibility(
            top, history=history, local=local, unavailable=unavailable, exclude=exclude,
            in_flight=in_flight, allowed=allowed, record_waits=record_waits, prs=prs, merged_prs=merged_prs,
        )


def _start_eligibility(
    top: Path,
    *,
    history: Item,
    local: Iterable[str] = (),
    unavailable: Iterable[str] = (),
    exclude: Iterable[str] = (),
    in_flight: Iterable[str] = (),
    allowed: set[str] | None = None,
    record_waits: bool = False,
    prs: dict[str, Item] | None = None,
    merged_prs: set[str] | None = None,
) -> EligibilityPlan:
    main = history["landed"]
    local_set, unavailable_set, exclude_set = set(local), set(unavailable), set(exclude)
    active_children = set(in_flight)
    merged_set, prs_map = merged_prs or set(), prs or {}
    try:
        busy = task._started(main, top, history)
    except subprocess.CalledProcessError as error:
        # A merge can delete a task ref between listing it and reading it.
        if error.cmd[:2] != ["git", "ls-tree"] or repo.run(
                "git", "show-ref", "--verify", "--quiet", error.cmd[4], cwd=top).returncode != 1:
            raise
        return EligibilityPlan((), waiting_elsewhere=True)
    trees = history["worktrees"] if history is not None and "worktrees" in history else plan_records.worktrees(top)
    plans = work_queue.story_plans(top, history)
    main_checkout = Path(board.repo_root(top))
    roadmap = {entry["key"]: entry.get("status") for entry in repo.roadmap(main_checkout)}
    owner_stops = {
        item: (("Held", "You paused this work.") if stops.stopped(top, item) else ("Needs you", reason))
        for item, reason, _ in stops.open_list(top)
    }
    event_history = board._event_history(top)[1] if record_waits else None
    by_item: dict[str, PartEligibility] = {}
    for key, (path, record, _) in plans.items():
        if roadmap.get(key) in ("dropped", "superseded"):
            continue
        if record.get("status") in ("done", "dropped"):
            continue
        plan, err = work_queue.read_plan(top, key, history)
        if err is not None:
            if allowed is None or key in allowed or any(i.startswith(f"{key}/") for i in allowed):
                by_item[key] = blocked_story(key, err)
            continue
        if not (record.get("approval") or record.get("status") == "approved"):
            continue
        if allowed is not None and not any(i.startswith(f"{key}/") for i in allowed):
            continue
        if not _approval_current(key, record, plan, path):
            continue
        story_title = record.get("title") or key
        doc: Item | None = None
        if (board._native_round(top, key, story_title, "Grill")
                or any(run.get("kind") == "read" for run in board.active_runs(top, key))):
            story_wait: tuple[str, str] | None = ("Waiting", "Wait for the updated plan to pass its review.")
            parts = {name: spec for name, spec in task.rows(task.sections(plan)).items()
                     if repo.ITEM.fullmatch(f"{key}/{name}")}
        else:
            try:
                doc = plan_records.parse(plan, top, history=history, key=key)
            except ValueError:
                story_wait = ("Needs you", "Fix the malformed story plan.")
                parts = {name: spec for name, spec in task.rows(task.sections(plan)).items()
                         if repo.ITEM.fullmatch(f"{key}/{name}")}
            else:
                parts = {row["id"]: row for row in doc["tasks"] if repo.ITEM.fullmatch(f"{key}/{row['id']}")}
                story_wait = _plan_wait(top, key, record, plan, path, history)
        unstarted = []
        for part in parts:
            item, branch = f"{key}/{part}", f"task/{key}-{part}"
            if allowed is not None and item not in allowed:
                continue
            if (item in busy or item in local_set or item in exclude_set
                    or (branch in trees and not incomplete_task_checkout(top, item, branch, trees[branch], history))
                    or branch in merged_set or branch in prs_map):
                continue
            if repo.state_path(item) in history["states"] if history is not None else task._merged(main, item, top):
                continue
            unstarted.append(part)
        entries = story_eligibility(
            top, key, plan, record, path, parts, unstarted, main, history,
            busy=busy, owner_stops=owner_stops, unavailable=unavailable_set,
            check_approval=False, plan_wait=story_wait, check_viewer=True,
            warn_login=False, automatic_only=not record_waits, in_flight=active_children,
        )
        if record_waits and story_wait is None and doc is not None and entries and event_history is not None:
            dependency_time.observe(
                top, key, plan, record, doc["tasks"], main,
                {part: list(entry.blockers) for part, entry in entries.items()},
                {part: (entry.stacked_base, entry.manual_error) for part, entry in entries.items()},
                event_history, record=True,
            )
        for entry in entries.values():
            by_item[entry.item] = entry
    ordered = tuple(by_item[item] for item in ordered_ids(top, by_item))
    elsewhere = {item for item in busy.keys() - local_set
                 if not stops.stopped(top, item) and not stops.parked(top, item)}
    viewer = task.github_login(top, warn=False) if any(entry.assignee for entry in ordered) else None
    waits = {
        entry.item: set(entry.blockers)
        for entry in ordered
        if entry.item not in unavailable_set and entry.hold is None and entry.plan_wait is None
        and not entry.approver_wait
        and (not entry.assignee or bool(viewer and entry.assignee.casefold() == viewer.casefold()))
    }
    active = (busy.keys() & (local_set | elsewhere)) - unavailable_set
    while stalled := {item for item, blockers in waits.items() if blockers - active - waits.keys()}:
        for item in stalled:
            del waits[item]
    return EligibilityPlan(parts=ordered, waiting_elsewhere=any(blockers & elsewhere for blockers in waits.values()))
