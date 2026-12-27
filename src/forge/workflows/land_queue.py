"""Queue collection, child-completion, and summary helpers for forge land --all."""
from __future__ import annotations

import os
import time
from collections.abc import Callable
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any

from forge.workflows import codex, spotted, task
from forge.workflows import board_reads as board
from forge.workflows import ci_pools, close
from forge.workflows import lane_state as machine
from forge.workflows import repo_runtime as repo


def collect_queue_items(
    top: Path,
    only: set[str],
    left_out: set[str],
    *,
    default: str,
    hold: bool,
    in_close: tuple[str, ...],
    item_worktrees: Callable[[Path], Any],
    land_order: Callable[[Path, str], tuple[int, str]],
    completed_handback: Callable[[Path, str, str], bool],
    needs_merge_cleanup: Callable[[Path, str, dict[str, Any]], bool],
    say: Callable[[str], None],
) -> tuple[
    list[tuple[tuple[int, str], str, set[str], bool]],
    dict[str, tuple[Any, str, str]],
    dict[str, Any],
    dict[str, str],
    dict[str, Any],
    dict[str, Any],
    set[str],
    dict[str, tuple[int, str]],
    dict[str, int],
]:
    live = {run.get("item") for run in machine.entries() if run.get("repo_root") == top.as_posix()}
    changes, needs, stacked, branches, item_pools, item_meta = [], {}, {}, {}, {}, {}
    ready_to_merge: set[str] = set()
    prs = {pr.get("headRefName"): pr for pr in board._machine_prs(top)}
    for branch, tree in item_worktrees(top):
        found = task.branch_item(branch, tree)
        if not found:
            continue
        item, state = found
        if only and item not in only:
            continue
        state = board.at_ref(top, item, state, prs.get(branch))
        if state.get("status") == "dropped":
            continue
        age = land_order(tree, item)
        try:
            task.require_active(item, tree)
        except repo.Refused as error:
            problem, _, step = str(error).partition("\nNext: ")
            needs[item] = (age, problem, step)
            continue
        if state.get("stop"):  # close decides whether the owner recorded a choice
            try:
                close.check_stop(item, state, tree)
            except repo.Refused as error:
                problem, _, step = str(error).partition("\nNext: ")
                needs[item] = (age, problem, step)
                continue
            state = repo.read_state(item, tree) or state
        status = state.get("status")
        if status not in in_close and not completed_handback(tree, item, repo.git("rev-parse", "HEAD", cwd=tree)):
            say(f"Left out {item}: its builder is not done yet.")
            left_out.add(item)
        elif item in live or any(run.get("process") and codex._alive(run["process"]) is not False
                                 for run in board.active_runs(tree, item)):  # a live CI wait
            say(f"Left out {item}: another command works on it.")
            left_out.add(item)
        else:
            pr = close._pull_request(tree, branch)
            merged = bool(pr and pr.get("state") == "MERGED")
            if merged and not needs_merge_cleanup(tree, item, state):
                say(f"Left out {item}: its pull request already merged.")
                left_out.add(item)
            else:
                files = {path for path in repo.git("diff", "--name-only", "-z", "--no-renames",
                                                   f"origin/{default}...HEAD", cwd=tree).split("\0")
                         if path and path != spotted.PATH and not path.startswith(".factory/")}
                active_pr = prs.get(branch)
                is_ready = merged or board._item_readiness(item, state, tree, board._checks(
                    active_pr, repo.config(tree)["checks"])[0], pr=active_pr)[0] == "ready"
                if hold and is_ready and close.merger(tree, state) == "agent":
                    ready_to_merge.add(item)
                changes.append((age, item, files, is_ready))
                stacked[item] = ci_pools.item_dependencies(top, item, state)
                branches[item] = branch
                item_meta[item], item_pools[item] = ci_pools.land_pool_entry(
                    top, item, tree, state, base=f"origin/{default}", is_ready=is_ready, pr=active_pr, merged=merged)
    changes.sort()
    queued = {item: age for age, item, *_ in changes}
    dependencies = TopologicalSorter({
        item: [dep for dep in stacked[item] if dep in queued]
        for _, item, *_ in changes})
    dependencies.prepare()
    available = list(dependencies.get_ready())
    order: dict[str, int] = {}
    while available:
        item = min(available, key=queued.__getitem__)
        available.remove(item)
        order[item] = len(order)
        dependencies.done(item)
        available.extend(dependencies.get_ready())
    changes.sort(key=lambda change: order[change[1]])
    return changes, needs, stacked, branches, item_pools, item_meta, ready_to_merge, queued, order


def finish_queue_child(
    top: Path,
    default: str,
    age: Any,
    item: str,
    *,
    running: dict[str, Any],
    slots: dict[str, str],
    waiter: Any,
    collided: dict[str, int],
    finished: set[str],
    main_waits: dict[str, str],
    queued_prs: list[tuple[int, str]],
    ready_prs: list[tuple[int, str]],
    merged: list[str],
    needs: dict[str, Any],
    pending_evidence: dict[str, Any],
    order: dict[str, int],
    branches: dict[str, str],
    item_pools: dict[str, Any],
    item_meta: dict[str, Any],
    spawn_child: Callable[[Path, str, dict[str, str], Any], Any],
    merged_fn: Callable[[Path, str], bool],
    stop_fn: Callable[[str, Any, list[str], int | None], tuple[Any, str, str]],
    say: Callable[[str], None],
) -> None:
    child, reader, lines = running.pop(item)
    reader.join()
    slots.pop(item)
    child.stdin.close()
    # Two closes fetching at the same moment can collide on git's lock of a shared ref, and the
    # retry can collide again, so an item starts again up to twice.
    # A short network outage is retried the same way.
    lock = any("cannot lock ref" in line for line in lines)
    # Forge's own words after the gh read retries ran out count too.
    pending = any(line.startswith("Evidence is pending: ") for line in lines)
    net = pending or any(m in line for line in lines
                         for m in (*repo.NETWORK, repo.REFUSALS["no_github"][0]))
    if child.returncode and collided.get(item, 0) < 2 and (lock or net):
        if not lock:  # wait 10 s, then 30 s, so the two tries span a short outage
            time.sleep(float(os.environ.get("FORGE_NETWORK_RETRY_WAIT", "10")) * 3 ** collided.get(item, 0))
        collided[item] = collided.get(item, 0) + 1
        say(f"{item} met " + ("another change's git lock" if lock else
            "a wait for evidence" if pending else "a short network problem")
            + "; starting it again.")
        running[item] = spawn_child(top, item, slots, waiter)
        return
    finished.add(item)
    url = next((line.rsplit(": ", 1)[1] for line in lines
                if line.startswith(f"{item} is ready; a human merges")), None)
    wait_prefix = f"{item} waits for "
    fix = next((line.removeprefix(wait_prefix).partition(":")[0] for line in lines
                if line.startswith(wait_prefix)), None)
    if child.returncode == 0 and f"{item} waits for the shared check." in lines:
        main_waits[item] = "the shared check"
    elif child.returncode == 0 and fix:
        main_waits[item] = f"the fix {fix}"
    elif child.returncode == 0 and (queued_url := next((line.removeprefix(
            f"{item} is queued on GitHub: ") for line in lines
            if line.startswith(f"{item} is queued on GitHub: ")), None)) is not None:
        queued_prs.append((order[item], f"{item} {queued_url}"))
    elif child.returncode == 0 and url:
        ready_prs.append((order[item], f"{item} {url}"))
        say(f"{item} is ready for a human merge.")
    elif child.returncode == 0 and merged_fn(top, branches[item]):
        merged.append(item)
        ci_pools.refresh_land_pools(top, default, item_pools, item_meta, finished)
        say(f"{item} merged.")
    elif child.returncode == 0:  # exit 0 is not a merge: GitHub must say so
        after = next((line[len("Next: "):] for line in reversed(lines) if line.startswith("Next: ")),
                     f"forge land {item}")  # a subagent handoff names its own next step
        why = next((line.split(": ", 1)[1].rstrip(".") for line in lines if line.startswith("Fix round ")),
                   "its builder has the round")
        needs[item] = (age, f"{why}, so its pull request is not merged yet.", after)
        say(f"{item} stopped: {needs[item][1]}")
    elif pending:
        pending_evidence[item] = stop_fn(item, age, lines, child.returncode)
    else:
        needs[item] = stop_fn(item, age, lines, child.returncode)
        say(f"{item} stopped: {needs[item][1]}")


def print_queue_summary(
    *,
    merged: list[str],
    ready_prs: list[tuple[int, str]],
    queued_prs: list[tuple[int, str]],
    needs: dict[str, Any],
    main_waits: dict[str, str],
    pending_evidence: dict[str, Any],
    left_out: set[str],
    say: Callable[[str], None],
) -> int:
    stopped = sorted(needs, key=lambda item: needs[item][0])
    ordered_ready = [line for _, line in sorted(ready_prs)]  # queue order: bases before stacked fixes
    summary = (f"Merged ({len(merged)}): {', '.join(merged) or 'none'} · Ready to merge ({len(ordered_ready)}): "
               f"{', '.join(ordered_ready) or 'none'}")
    if queued_prs:
        summary += f" · Queued on GitHub ({len(queued_prs)}): " + ", ".join(
            line for _, line in sorted(queued_prs))
    say(summary + f" · Needs you ({len(stopped)}): {', '.join(stopped) or 'none'}"
        + (f" · Waiting ({len(main_waits) + len(pending_evidence)}): "
           + ", ".join([*main_waits, *pending_evidence]) if main_waits or pending_evidence else "")
        + (f" · Left out ({len(left_out)}): {', '.join(sorted(left_out))}" if left_out else ""))
    for item, reason in main_waits.items():
        say(f"- {item}: it waits for {reason}.")
    for item in stopped:
        say(f"- {item}: {needs[item][1]}\n  Next: {needs[item][2]}")
    for item, (_, reason, command) in pending_evidence.items():
        say(f"- {item}: {reason}\n  Next: {command}")
    return 1 if stopped or pending_evidence else 0
