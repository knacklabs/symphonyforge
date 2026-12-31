"""forge land: build a started task or fix, close it, run fix rounds, then merge or hand it off.

Each step is the existing command, run in-process, so a rerun continues from what the records show.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable
from contextlib import contextmanager, nullcontext, suppress
from graphlib import TopologicalSorter
from pathlib import Path

from forge import __version__
from forge.state import score
from forge.workflows import ask_tool, codex, mainred, owner_choices, review, round_notes, spotted, stops, task, worker
from forge.workflows import repo_runtime as repo
from forge.adapters import runner_events
from forge.workflows import plan_records as story
from forge.workflows import board_reads as board
from forge.workflows import lane_state as machine
from forge.workflows import checks, ci_pools, close, land_outcome, land_repair, merge, merge_checks, pins
from forge.workflows.pins import _release_lock, checkout_command, release_for_handoff

NEEDS_CHOICE = 3
REFUSALS = {
    "rerun": ("GitHub has not started the re-run of {check}.", "forge land {item}"),
    "one_or_all": ("Give one change or --all, not both and not neither.",
                   "forge land <item>, or forge land --all"),
    "one_run": ("A land run already works in this repo.", "wait for it to end, then forge land --all"),
    "item_locked": merge_checks.REFUSALS["item_locked"],
    "note_all": ("Give one change with --note.", 'forge land <item> --note "<text>"'),
    "tool_all": ("Give one change with --tool.", "forge land <item> --tool <family>"),
}
# A child of forge land --all: lend its queue place while close waits for CI.
QUEUED = "FORGE_LAND_QUEUED"
LANE_ENV = "FORGE_LAND_LANE"
BUILD_ONLY = "_FORGE_LAND_BUILD_ONLY"
SLOT_WAIT, SLOT_RESUME, SLOT_POOLS = "::forge-land-wait::", "::forge-land-resume::", "::forge-land-pools::"
_LAPTOP_FALLBACKS = (
    "Forge will build on this laptop because ",
    "Forge will run this review on this laptop because ",
    "Forge will run this plan turn on this laptop because ",
    "Forge will run this cold read on this laptop because ",
)
IN_CLOSE = ("reviewing", "fixing", "waiting for checks", "ready")
_say_lock = threading.Lock()
def say(text: str = "") -> None:
    with _say_lock:
        print(f"{text}\n", end="", flush=True)


from forge.workflows.close_remote import using_worktree as using_worktree, worktree_cleanup as worktree_cleanup
from forge.workflows.ci_pools import (
    PYTEST_TIMEOUT as PYTEST_TIMEOUT,
    _infrastructure as _infrastructure,
    _interruption as _interruption,
    _job_log as _job_log,
    _product_failure as _product_failure,
    _restart as _restart,
    _workerd as _workerd,
)


def _update_branch(tree: Path, item: str, branch: str, head: str) -> None:
    """Use close's clean update before selecting the release for this checkout."""
    default = repo.default_branch(tree)
    repo.git("fetch", "-q", "origin", default, cwd=tree)
    if task._merged(f"origin/{default}", item, tree):
        return
    pr = close._pull_request(tree, branch) or {}
    if repo.current_branch(tree) != branch or repo.git("rev-parse", "HEAD", cwd=tree) != head:
        raise repo.Refused("The work branch changed during recovery.", f"Run forge land {item}")
    if repo.git("status", "--porcelain", cwd=tree):
        raise repo.Refused("Uncommitted files block the merge from the default branch.",
                           f"Commit or hand back the changes, then run forge land {item}")
    trial = repo.run("git", "merge-tree", "--write-tree", "--no-messages", "HEAD", f"origin/{default}", cwd=tree)
    if trial.returncode == 1:
        raise repo.Refused("Resolve the merge conflicts before Forge can continue.",
                           f"Merge the default branch, resolve the conflicts, then run forge land {item}")
    trial.check_returncode()
    close._merge_default(tree, item, branch, default, {**pr, "mergeStateStatus": "BEHIND"},
                         repo.config(tree), refreshed=True, publish=False)


def checkout_pin(top: Path, item: str, args: list[str]) -> int | None:
    """Use the item checkout for a named land run, or the current source project for its pin."""
    from forge.workflows import runner_claim
    from forge.workflows import runner_log as runner_batch

    if os.environ.get(runner_batch.PIN) or os.environ.get(runner_claim.ENV) or stops.in_batch(top, item):
        return None  # The runner's release owns the final shared check or claimed recovery.
    if repo.ITEM.fullmatch(item):
        branches = (f"task/{item.replace('/', '-')}",) if "/" in item else (f"fix/{item}", f"forge/{item}")
        trees = story.worktrees(top)
        for branch in branches:
            if (folder := trees.get(branch)) is not None:
                if os.environ.get("FORGE_RUNNER") and repo.current_branch(folder) == branch and (folder / "forge.toml").is_file():
                    saved = stops.recovery(top, item)
                    pin = repo._pin((folder / "forge.toml").read_text(encoding="utf-8"))
                    default_pin = repo._pin(story.show(top, story.landed_ref(top), "forge.toml") or "")
                    if saved.get("kind") == "routine" or repo._older(pin, default_pin):
                        lock = round_notes.land_lock(top, item)
                        if lock is None:
                            repo.refuse(REFUSALS["item_locked"], item=item)
                        with lock, stops.track_refusal(top, item, folder):
                            state = repo.read_state(item, folder) or {}
                            close.check_stop(item, state, folder)
                            if not stops.stopped(top, item) and not codex.record(top, item).get("question"):
                                head = saved.get("head") or repo.git("rev-parse", "HEAD", cwd=folder)
                                _update_branch(folder, item, branch, head)
                if folder == top:
                    break
                if command := checkout_command(folder):
                    _release_lock()
                    return subprocess.run([*command, *args], cwd=folder, env=repo.uv_env()).returncode
    if checkout_command(top):
        release = "v" + repo._pin((top / "forge.toml").read_text("utf-8"))  # pyright: ignore[reportPrivateUsage] -- reads pinned version from forge.toml
        if (release != f"v{__version__}" and repo.VERSION.fullmatch(release)
                and os.environ.get("FORGE_PINNED_RUN") != release):
            return repo.run_release(release, args, top)
    return None


def run_start_checkout(top: Path, base: str, args: list[str]) -> int:
    """Run new work from published Forge source without changing the invoking checkout."""
    from forge.workflows import runner_env as runner

    with tempfile.TemporaryDirectory(prefix="forge-start-") as folder:
        repo.git("worktree", "add", "--detach", "-q", folder, base, cwd=top)
        try:
            command = checkout_command(Path(folder))
            assert command is not None
            env = {**repo.uv_env(), "FORGE_START_BASE": base, "FORGE_FROM_CHECKOUT": str(top / "src"),
                   "FORGE_NO_RUNNER": "1"}
            env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(Path(folder) / "src"), env.get("PYTHONPATH"))))
            status = subprocess.run([*command, *args], cwd=top, env=env).returncode
        finally:
            repo.git("worktree", "remove", "--force", folder, cwd=top)
    # The background runner must outlive this temporary source checkout.
    if status == 0:
        runner.wake(top)
    return status


def land(args: argparse.Namespace) -> int:
    if os.environ.get("FORGE_RUNNER"):
        # The item checkout selects Forge's version. Keep it free for removal during land.
        os.chdir(machine.main_checkout(Path.cwd()))
    words = ["--all"] if getattr(args, "all", False) else list(args.item)
    words += [f"--{opt}={val}" for opt in ("tool", "note") if (val := getattr(args, opt, None)) is not None]
    with repo.land_fetch_recovery("forge land " + " ".join(map(repo.quote, words))):
        return _land(args)


def _land(args: argparse.Namespace) -> int:
    tool = getattr(args, "tool", None)
    if tool and (len(args.item) != 1 or getattr(args, "all", False)):
        repo.refuse(REFUSALS["tool_all"])
    if bool(args.item) == bool(getattr(args, "all", False)):
        repo.refuse(REFUSALS["one_or_all"])
    if not tool and os.environ.get(QUEUED) != "1":
        from forge.workflows import doctor

        if removed := doctor.tidy_finished(repo.root(), requested=args.item):
            say(f"Removed {removed} finished folders.")
    if len(args.item) != 1:  # --all, or several named items: the same queue, the named ones only
        if getattr(args, "note", None) is not None:
            repo.refuse(REFUSALS["note_all"])
        top = repo.root()
        main = story.landed_ref(top)
        trees = story.worktrees(top)
        left_out = set()
        for name in args.item:
            if not repo.ITEM.fullmatch(name):
                repo.refuse(repo.REFUSALS["bad_item"], item=name)
            if task._merged(main, name, top):
                branches = ((f"task/{name.replace('/', '-')}",) if "/" in name
                            else (f"fix/{name}", f"forge/{name}"))
                if not any(branch in trees for branch in branches):
                    say(f"Left out {name}: its pull request already merged.")
                    left_out.add(name)
                continue
            with using_worktree(top, name):
                close._worktree(name)  # a teammate's published item gets its checkout; unknown everywhere refuses
        return _land_all(set(args.item), left_out)
    item = args.item[0]
    if not (match := repo.ITEM.fullmatch(item)):
        repo.refuse(repo.REFUSALS["bad_item"], item=item)
    if match["key"] and not match["task"]:
        return stops.resume_story(item, tool=tool, note=getattr(args, "note", None))
    queued = os.environ.pop(QUEUED, "") == "1"
    lane = os.environ.pop(LANE_ENV, "local") if queued else "local"
    if item == merge.ENABLE:
        repo.refuse(merge.REFUSALS["owner_merges"], item=item)
    main_root = repo.root()
    pins._active_lock = pins._active_lock or round_notes.land_lock(main_root, item)
    if pins._active_lock is None:
        repo.refuse(REFUSALS["item_locked"], item=item)
    try:
        with using_worktree(main_root, item):
            if tool:
                task.require_active(item, allow_stopped=not queued and not os.environ.get("FORGE_RUNNER"))
                branches = [f"task/{item.replace('/', '-')}"] if "/" in item else [f"fix/{item}", f"forge/{item}"]
                top = task.pick_up(item, branches, tool=tool)
                if top is None:
                    repo.refuse(close.REFUSALS["not_started"], item=item)
            if not queued and not os.environ.get("FORGE_RUNNER"):
                stops.lift(main_root, item)
            from forge.workflows import runner_claim
            claim = runner_claim.from_env()
            if claim is not None:
                try:
                    with runner_claim.activate(main_root, claim):
                        if not tool:
                            top = close._worktree(item)
                        runner_claim.verify_checkout(top, claim)
                        with stops.track_refusal(main_root, item, top):
                            return _land_one(args, item, top, queued, lane=lane)
                except runner_claim.ClaimLost as error:
                    say(str(error))
                    return land_outcome.publish(item, "wait", "progress", "claim_aborted", message=str(error))
            if not tool:
                top = close._worktree(item)
            with stops.track_refusal(main_root, item, top):
                return _land_one(args, item, top, queued, lane=lane)
    finally:
        _release_lock()


def needs_build(top: Path, item: str, state: dict) -> bool:
    """Would land start a worker before closing this checkout?"""
    if state.get("kind") in ("story-done", "adopt") or (state.get("land") or {}).get("conflict"):
        return False
    head = repo.git("rev-parse", "HEAD", cwd=top)
    if _completed_handback(top, item, head):
        return False
    status = state.get("status", "started")
    return (task.unbuilt_fix(item, state, top)
            or status == "started" and head == repo.git(
                "log", "-1", "--diff-filter=A", "--format=%H", "--", repo.state_path(item), cwd=top)
            or status == "working" and repo.git("log", "-1", "--format=%s", cwd=top) == f"{item} is working")


def _handle_mainred_hold(
    top: Path,
    item: str,
    branch: str,
    state: dict,
    step: argparse.Namespace,
) -> tuple[dict, bool, int | None]:
    fix = state.get(mainred.FIELD)
    if not fix or fix == mainred.RELEASED:
        return state, False, None
    default = repo.default_branch(top)
    base = f"origin/{default}"
    repo.git("fetch", "-q", "origin", default, cwd=top)
    if task._merged(base, fix, top):
        pr = close._pull_request(top, branch) or {}
        while True:
            try:
                close._merge_default(top, item, branch, default, {**pr, "mergeStateStatus": "BEHIND"},
                                     repo.config(top), refreshed=True, publish=False)
                break
            except repo.Refused as error:
                if _repair_conflict(step, top, error):
                    return state, False, land_outcome.publish(item, "wait", "progress")
        state = repo.read_state(item, top) or state
        mainred.save(top, item, state, None)
        close._push_ready(top, branch)
        return state, False, None
    if mainred.ended(top, base, fix):
        mainred.save(top, item, state, mainred.RELEASED)
        say(f"{item}: the fix {fix} was dropped or stopped; the branch goes back to its builder.")
        return state, True, None
    say(f"{item} waits for {fix}: the default branch repair is still open.")
    return state, False, land_outcome.publish(item, "wait", "repair", fix)


def _handle_close_refusal(
    top: Path,
    item: str,
    branch: str,
    state: dict,
    step: argparse.Namespace,
    error: repo.Refused,
    *,
    report: bool,
    queued: bool,
    rounds: int,
    conflict_retry: bool,
    review_retry: bool,
) -> tuple[int, bool, bool, int | None]:
    if error.entry is close.REFUSALS["conflict"] or (report and error.entry is close.REFUSALS["replay_conflict"]):
        if report and not land_repair.authorized(top, item, repo.read_state(item, top) or state):
            raise error
        if _repair_conflict(step, top, error, allow_replay=report):
            return rounds, conflict_retry, review_retry, land_outcome.publish(item, "wait", "progress")
        return rounds, conflict_retry, review_retry, None
    if error.entry is checks.REFUSALS["conflict"] and not conflict_retry:
        return rounds, True, review_retry, None
    red = error.entry is checks.REFUSALS["red"]
    failing = []
    if red:
        with checks.phase(top, item, "check_recovery"):
            failing = worker._failing(branch)
            if (str(error).splitlines()[0] == checks.REFUSALS["red"][0].format(
                    names="forge-pr-check") and len(failing) == 1 and
                    failing[0][0] == "forge-pr-check" and any(
                        f"The committed review at the head of {branch} is {problem}" in failing[0][1]
                        for problem in ("missing.", "for a commit that isn't part of this branch.",
                                        "out of date:"))):
                if review_retry:
                    raise repo.Refused(str(error).split("\nNext: ")[0], f"forge close {item}",
                                       error.code, error.entry) from None
                return rounds, conflict_retry, True, None
            if _rerun(top, item, branch):
                return rounds, conflict_retry, review_retry, None
            if mainred.hold(top, item, failing):
                repair = (repo.read_state(item, top) or {}).get(mainred.FIELD, "")
                return rounds, conflict_retry, review_retry, land_outcome.publish(item, "wait", "repair", repair)
    current_state = repo.read_state(item, top) or state
    repair = land_repair.from_refusal(top, item, current_state, error, failing=failing) if report else None
    if report and (
        (red and repair is None)
        or (error.entry is close.REFUSALS["tests_failed"]
            and (repair is None and land_repair.proof.uncommitted(top)
                 or not land_repair.authorized(top, item, current_state)))
    ):
        raise error
    what = (repair.what if repair
            else "the review's serious findings" if error.entry is close.REFUSALS["blocked"]
            else "the failing tests" if error.entry is close.REFUSALS["tests_failed"]
            # In a queue run, close's own check gate decides (a skipped required check
            # fails there too); one change's fix rounds still use the worker's reading.
            else "the failing checks" if red and not report and (queued or failing) else "")
    if not what:
        raise error
    policy = not red and owner_choices.policy_pending(repo.read_state(item, top) or {})
    if queued and not policy and not (red and failing):
        raise repo.Refused(str(error).split("\nNext: ")[0], f"forge land {item}",
                           error.code, error.entry) from None
    if rounds >= 1 and not policy:
        step._stop_printed = True
        say(f"Stopped after one fix round: {item} still has {what}.")
        raise error
    if repair and repair.kind == "missing_row":
        land_repair.apply_plan_repair(top, item, repair)
    rounds += 1
    announcement = ("The owner's policy permits this repair round." if policy else
                    f"Fix round {rounds} of 1: the worker fixes {what}.")
    step.land_rounds = rounds
    step.repair_note = repair.brief if repair else ""
    if _handed_out(step, top, announcement):
        return rounds, conflict_retry, review_retry, land_outcome.publish(item, "wait", "progress")
    step.repair_note = ""
    return rounds, conflict_retry, review_retry, None


def _handle_merge_refusal(
    top: Path,
    item: str,
    branch: str,
    state: dict,
    step: argparse.Namespace,
    error: repo.Refused,
    *,
    report: bool,
    rounds: int,
    conflict_retry: bool,
) -> tuple[int, bool, int | None]:
    if error.entry is close.REFUSALS["conflict"] or (report and error.entry is close.REFUSALS["replay_conflict"]):
        if report and not land_repair.authorized(top, item, repo.read_state(item, top) or state):
            raise error
        if _repair_conflict(step, top, error, allow_replay=report):
            return rounds, conflict_retry, land_outcome.publish(item, "wait", "progress")
        return rounds, conflict_retry, None
    if error.entry is checks.REFUSALS["conflict"] and not conflict_retry:
        return rounds, True, None
    if report:
        failing = []
        if error.entry is checks.REFUSALS["red"]:
            with checks.phase(top, item, "check_recovery"):
                failing = worker._failing(branch)
                if _rerun(top, item, branch):
                    return rounds, conflict_retry, None
                if mainred.hold(top, item, failing):
                    held = (repo.read_state(item, top) or {}).get(mainred.FIELD, "")
                    return rounds, conflict_retry, land_outcome.publish(item, "wait", "repair", held)
        if repair := land_repair.from_refusal(top, item, repo.read_state(item, top) or state,
                                              error, failing=failing):
            if rounds >= 1:
                step._stop_printed = True
                say(f"Stopped after one fix round: {item} still has {repair.what}.")
                raise error
            if repair.kind == "missing_row":
                land_repair.apply_plan_repair(top, item, repair)
            rounds += 1
            step.land_rounds = rounds
            step.repair_note = repair.brief
            if _handed_out(step, top, f"Fix round {rounds} of 1: the worker fixes {repair.what}."):
                return rounds, conflict_retry, land_outcome.publish(item, "wait", "progress")
            step.repair_note = ""
            return rounds, conflict_retry, None
    raise error


def _land_one(args: argparse.Namespace, item: str, top: Path, queued: bool, *, lane: str = "local") -> int:
    from forge.workflows import box_rounds
    remote_lane = [queued and lane == "remote"]

    def _slot_protocol(waiting: bool | str) -> None:
        if waiting is False:
            remote_lane[0] = False
        _check_slot(waiting)

    _slot_protocol._pools = True  # type: ignore[attr-defined] -- signal CI pool updates to land --all

    def _claim_local_slot() -> None:
        if remote_lane[0]:
            _slot_protocol(False)

    with box_rounds.local_slot_wait(_claim_local_slot) if queued else nullcontext():
        return _run_land_one(args, item, top, queued, _slot_protocol if queued else None)


def _run_land_one(args: argparse.Namespace, item: str, top: Path, queued: bool,
                  check_slot: Callable[[bool | str], None] | None = None) -> int:
    pin = repo.config(top)["version"]
    state, branch = repo.read_state(item, top) or {}, repo.current_branch(top)
    tool = getattr(args, "tool", None)
    step = argparse.Namespace(item=item, dismiss=None, because=None, wait_for_progress=True,
                              note=getattr(args, "note", None), words="land")
    if check_slot is not None:
        step.check_slot = check_slot
    rounds = 0
    conflict_retry = False
    review_retry = False
    report = land_outcome.requested(item) and not queued
    build_only = report and os.environ.pop(BUILD_ONLY, None) == item
    try:
        if report and (task._merged(story.landed_ref(repo.root()), item, repo.root()) or _merged(top, branch)):
            if _needs_merge_cleanup(top, item, state):
                merge.merge(step)
            return land_outcome.publish(item, "cleanup", "already_merged")
        if merge.queue_status(repo.root(), top, item):
            return land_outcome.publish(item, "wait", "queue")
        close.check_stop(item, state, top)
        from forge.workflows import runner_claim
        if active_claim := runner_claim.active_for(branch):
            _update_branch(top, item, branch, active_claim.head)
        state, released, held_code = _handle_mainred_hold(top, item, branch, state, step)
        if held_code is not None:
            return held_code
        # A session round carries its count until ready or a recorded choice.
        saved = state.get("land") or {}
        rounds = int(os.environ.pop("FORGE_LAND_ROUNDS", "0")) or (
            saved.get("rounds", 0) if state.get("status") != "ready" and saved.get("stop") == state.get("stop")
            else 0)
        merged = not report and _merged(top, branch)
        if _pending(top, item):  # a round is out with the session's subagent, whatever the status
            _save_tool(top, item, state, tool)
            _problems(top, item)
            say(f"Next: run the subagent, forge handback {item}, then forge land {item}")
            return land_outcome.publish(item, "wait", "progress")
        from forge.workflows import box_rounds
        remote_round = (box_rounds.pending(top, item) or {}).get("operation") not in (None, "review")
        noted = step.note is not None and state.get("kind") not in ("story-done", "adopt")
        if remote_round or not merged and (released or noted or needs_build(top, item, state)):
            if released and not remote_round:
                # Closing first would publish records over the CI run that has the failed test logs.
                rounds = 1
                announcement = f"Fix round {rounds} of 1: the worker fixes the failing checks."
            else:
                announcement = f"Building {item}."
            step.land_rounds = rounds
            step.tool = tool
            from forge.workflows import file_queue
            try:
                if _handed_out(step, top, announcement):
                    return land_outcome.publish(item, "wait", "progress")
            except repo.Refused as error:
                if error.entry is file_queue.WAIT_REFUSAL:
                    message = str(error).partition("\nNext: ")[0]
                    found = re.search(r"waiting for (\S+) on ", message)
                    say(message)
                    return land_outcome.publish(item, "wait", "dependency", found[1] if found else "", message=message)
                if error.entry is file_queue.REFRESH_REFUSAL:
                    message = str(error).partition("\nNext: ")[0]
                    say(message)
                    return land_outcome.publish(item, "wait", "network", message=message)
                raise
            del step.tool
        else:
            _save_tool(top, item, state, tool)
        if build_only:
            if question := codex.record(top, item).get("question"):
                repo.refuse(worker.REFUSALS["question"], item=item, question=ask_tool.format_worker_question(question, target=item))
            if needs_build(top, item, repo.read_state(item, top) or state):
                raise repo.Refused("The build round did not finish. The worker left no committed work.",
                                   f"forge work {item}")
            return land_outcome.publish(item, "wait", "progress", "built")
        while True:
            from forge.workflows import pins

            pins.resume_pin(top, pin, rounds)
            step.land_rounds = rounds
            if report and not merged and rounds < 1:
                current_state = repo.read_state(item, top) or state
                if (not land_repair.check_missing_row(top, item, current_state)
                        and (uncommitted := land_repair.check_uncommitted(top, item, current_state))):
                    rounds += 1
                    step.land_rounds = rounds
                    step.repair_note = uncommitted.brief
                    if _handed_out(step, top, f"Fix round {rounds} of 1: the worker fixes {uncommitted.what}."):
                        return land_outcome.publish(item, "wait", "progress")
                    step.repair_note = ""
                    continue
            say(f"Closing {item}.")
            try:
                if close_code := close.close(step):
                    return close_code
            except subprocess.CalledProcessError as error:
                if (report and rounds < 1 and error.cmd == ["git", "merge"]
                        and land_repair.BLOCKED_MERGE in (error.stderr or "")
                        and (repair := land_repair.check_uncommitted(
                            top, item, repo.read_state(item, top) or state, blocked_merge=True))):
                    rounds += 1
                    step.land_rounds = rounds
                    step.repair_note = repair.brief
                    if _handed_out(step, top, f"Fix round {rounds} of 1: the worker fixes {repair.what}."):
                        return land_outcome.publish(item, "wait", "progress")
                    step.repair_note = ""
                    continue
                raise
            except repo.Refused as error:
                rounds, conflict_retry, review_retry, outcome_code = _handle_close_refusal(
                    top, item, branch, state, step, error,
                    report=report, queued=queued, rounds=rounds,
                    conflict_retry=conflict_retry, review_retry=review_retry,
                )
                if outcome_code is not None:
                    return outcome_code
                continue
            stacked_on = (repo.read_state(item, top) or {}).get("stacked_on")
            if stacked_on and not task._merged(f"origin/{repo.default_branch(top)}", stacked_on, top):
                return land_outcome.publish(item, "wait", "dependency", stacked_on)
            # Merged since close looked: close again, so its merged path reports and tidies.
            default_ref = f"origin/{repo.default_branch(top)}"
            if (not merged and task._merged(default_ref, item, top)
                    and repo.run("git", "merge-base", "--is-ancestor", default_ref, "HEAD", cwd=top).returncode != 0):
                if _merged(top, branch):
                    merged = True
                    continue
                return land_outcome.publish(item, "cleanup", "already_merged")
            if not merged and _merged(top, branch):
                merged = True
                continue
            if merged:  # Forge's tidy-up, where the agent merges and the item was recorded ready
                if not _needs_merge_cleanup(top, item, state):
                    return land_outcome.publish(item, "merged", "verified")
            elif close.merger(top, state) != "agent":
                url = json.loads(close._gh(top, "pr", "view", branch, "--json", "url"))["url"]
                repo.git("fetch", "-q", "origin", repo.default_branch(top), cwd=top)
                nightly = merge.red(top, item=item)
                if nightly:
                    repo.refuse(merge.REFUSALS["red_default"], run=nightly)
                say(f"{item} is ready; a human merges its pull request: {url}")
                return land_outcome.publish(item, "wait", "human", url)
            from forge.workflows import runner_log as runner_batch
            if not merged and not os.environ.get(runner_batch.PIN) and stops.in_batch(top, item):
                if not queued and not os.environ.get("FORGE_RUNNER") and stops.retry_batch(top, item, ready_items(top, "")):
                    say("The runner will check these pull requests together again.")
                say(f"{item} waits for the shared check.")
                return land_outcome.publish(item, "wait", "progress", "batch")
            say(f"Merging {item}.")
            try:
                code = merge.merge(step)
                if report and (merged or _merged(repo.root(), branch)):
                    return land_outcome.publish(item, "merged", "verified", code=code)
                return land_outcome.publish(item, "wait", "queue", code=code)
            except runner_batch.Changed:
                return land_outcome.publish(item, "wait", "progress", "batch")
            except repo.Refused as error:
                rounds, conflict_retry, outcome_code = _handle_merge_refusal(
                    top, item, branch, state, step, error,
                    report=report, rounds=rounds, conflict_retry=conflict_retry,
                )
                if outcome_code is not None:
                    return outcome_code
                continue
    except subprocess.CalledProcessError as error:
        if error.cmd == ["git", "merge"]:
            worker.refuse_blocked_merge(top, item, "land", error.stderr or "")
        raise
    except repo.Refused as error:
        if error.entry is checks.REFUSALS["evidence_pending"]:
            checks.evidence_pending(item, str(error).splitlines()[0].removeprefix(
                "Evidence is pending: ").removesuffix("."), "land")
        _problems(top, item)
        if rounds <= 1 and not getattr(step, "_stop_printed", False) and error.entry is not checks.REFUSALS["wait_ended"]:
            say(f"Stopped: {item} needs you.")
        if error.entry == close.REFUSALS["hotspot"]:
            problem, _, next_step = str(error).partition("\nNext: ")
            raise repo.Refused(problem, f"{next_step}, then forge land {item}",
                               NEEDS_CHOICE, error.entry) from None
        raise


def _needs_merge_cleanup(top: Path, item: str, state: dict) -> bool:
    try:
        receipt = json.loads(repo.ready_path(item, top).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    return (isinstance(receipt, dict) and receipt.get("review") == "clean"
            and not receipt.get("tidied") and close.merger(top, state) == "agent")


def _save_tool(top: Path, item: str, state: dict, tool: str | None) -> None:
    if tool and state.get("tool") != tool:
        state["tool"] = tool
        repo.commit_state(f"{item} is built with {tool}", repo.write_state(item, state, top), top=top)


from forge.workflows.land_repair import conflict_base as conflict_base


def _repair_conflict(step: argparse.Namespace, top: Path, error: repo.Refused, *,
                     allow_replay: bool = False) -> bool:
    allowed = (close.REFUSALS["conflict"], close.REFUSALS["replay_conflict"]) if allow_replay else (close.REFUSALS["conflict"],)
    if error.entry not in allowed:
        raise error
    close.check_stop(step.item, repo.read_state(step.item, top) or {}, top)
    base = conflict_base(top, step.item, repo.default_branch(top))
    if base is None:
        raise error
    repair = argparse.Namespace(**vars(step))
    repair.conflict_base = base
    repair.note = None
    return _handed_out(repair, top, "The worker gets one attempt to resolve the merge conflict.")


def _handed_out(step: argparse.Namespace, top: Path, announcement: str) -> bool:
    """Run a round; a round handed to the session's subagent stops land until its hand-back."""
    with codex.hold(top, step.item, "Build", notes=True):
        say(announcement)
        worker.work(step)
    step.note = None
    if not _pending(top, step.item):
        return False
    _problems(top, step.item)
    say(f"Next: run the subagent, forge handback {step.item}, then forge land {step.item}")
    return True


def _completed_handback(top: Path, item: str, head: str) -> bool:
    handed = codex.record(top, item).get("native") or {}
    return (handed.get("head"), handed.get("outcome")) == (head, "completed")


def _pending(top: Path, item: str) -> bool:
    """A round handed to the session's subagent that its session still holds."""
    pending = codex._json(codex._item_file(top, item, ".json", "Build")).get("pending") or {}
    return any(run["id"] == (pending.get("entry") or {}).get("id") for run in machine.entries())


def _problems(top: Path, item: str) -> None:
    """Show the coordinator the evidence that also goes into the worker's brief."""
    state = repo.read_state(item, top) or {}
    findings = score.open_findings(state.get("review") or {})
    _, failing = worker._fix_round(top, item, state)
    if findings:
        say("Open findings:")
        for finding in findings:
            say(f"- {finding.get('title', '')} ({finding.get('file', '')}:"
                f"{finding.get('line', '')}): {finding.get('body', '')}")
    if failing:
        say("Failing checks:")
        for name, tail in failing:
            say(f"- {name}\n{tail}")


def _rerun(top: Path, item: str, branch: str) -> bool:
    """Recover confirmed interruptions in GitHub jobs whose checks close could not classify."""
    default = repo.default_branch(top)
    cfg = repo.config(top)
    if cfg["test_place"] != "ci":
        return False
    listed = ci_pools.pr_checks_listed(top, branch)
    if listed is None:
        return False
    failing = [check for check in listed if check.get("bucket") not in ("pass", "skipping")]
    # forge-pr-check verifies the review itself; replaying CI cannot repair its findings.
    if any(check.get("name", "") == "forge-pr-check" or check.get("name", "").startswith("forge-pr-check (")
           for check in failing):
        return False
    logs = _failed_logs(top, branch)
    if not logs:
        return False
    if not all(_infrastructure(text) for texts in logs.values() for text in texts):
        return False
    changed = [path for path in repo.git("diff", "--name-only", "-z", "--no-renames",
                                         f"origin/{default}...HEAD", cwd=top).split("\0") if path]
    if _names({run: [text for text in texts if not _workerd(text)]
               for run, texts in logs.items()}, changed):
        return False
    attempts = {run: ci_pools.run_attempt(top, run) for run in logs}
    if None in attempts.values():
        checks.evidence_pending(item, "the current GitHub check attempt is missing")
    runs: dict[str, list[str]] = {}
    for check in failing:
        runs.setdefault(re.search(r"/runs/(\d+)/", check["link"])[1], []).append(check.get("name", "a check"))
    restart = [run for run in runs if attempts[run] == 1]
    if not restart:
        checks.evidence_pending(item, "fresh GitHub checks for this revision are missing")
    for run in restart:
        names = runs[run]
        for name in names:
            say(f"Re-running {name} once after a confirmed workerd pool crash." if
                any(_workerd(log) for log in logs[run]) else
                f"Re-running {name} once: its failure names none of this change's files and "
                "CI runs this repo's tests.")
    late = _restart(top, item, restart, 1, confirmed=True)
    if late == "gh":
        return False
    if late:
        checks.evidence_pending(item, f"GitHub has not started {', '.join(runs[late])} again")
    return True


def _own(check: dict, skip: set[int]) -> bool:
    """Forge's own review: its status, and the run of forge.yml's pull_request_target workflow."""
    run = re.search(r"/runs/(\d+)/", check.get("link") or "")
    return check.get("name", "").startswith("forge-pr-check") or (
        check.get("name") == "Review pull request" and bool(run) and int(run[1]) in skip)


def _failed_logs(top: Path, branch: str, skip: set[int] = frozenset()) -> dict[str, list[str]] | None:
    """Run id to the full failed-job logs of the checks that failed, leaving out Forge's own review (its
    status, and the "Review pull request" job of a run in skip). None when any other failing check is not
    a "fail" with a job link."""
    listed = ci_pools.pr_checks_listed(top, branch)
    if listed is None:
        return None
    failed: dict[str, list[tuple[str, str]]] = {}
    for check in listed:
        if check.get("bucket") in ("pass", "skipping") or _own(check, skip):
            continue
        job = re.search(r"/runs/(\d+)/job/(\d+)", check.get("link") or "")
        if check.get("bucket") != "fail" or not job:
            return None
        failed.setdefault(job[1], []).append((check.get("name", ""), job[2]))
    runs: dict[str, list[str]] = {}
    for run, jobs in failed.items():
        groups = any(re.fullmatch(r"test group \d+ of \d+", name) for name, _ in jobs)
        for name, job_id in jobs:
            if groups and name == "tests":
                continue  # The generated aggregate can fail its shell check after a failed group.
            text = _job_log(top, job_id)
            if text is None:
                return None
            runs.setdefault(run, []).append(text)
    return runs


def _names(logs: dict[str, list[str]], paths) -> bool:
    """Whether a failed log holds one of the paths, written with / or \\."""
    return any(path in text or path.replace("/", "\\") in text
               for texts in logs.values() for text in texts for path in paths)


def _merged(top: Path, branch: str) -> bool:
    return (close._pull_request(top, branch) or {}).get("state") == "MERGED"


def _check_slot(waiting: bool | str) -> None:
    """Lend this child's place during CI, then wait for the queue to return it."""
    if waiting == "pools":
        say(SLOT_POOLS)
        return
    say(SLOT_WAIT if waiting else SLOT_RESUME)
    if not waiting and not sys.stdin.readline():
        raise SystemExit("The land queue ended before this close could resume.")


_check_slot._pools = True  # type: ignore[attr-defined] -- signal CI pool updates to land --all


def _land_all(only: set[str], left_out: set[str]) -> int:
    """One run per repo, from the main checkout: a merge may remove the worktree it started in."""
    top = machine.main_checkout(Path.cwd())
    os.chdir(top)
    # Never deleted: the system lets go of the lock when its run ends, however it ends.
    with (repo.forge_dir(top) / "land-all.lock").open("ab") as lock:
        if not codex._try_lock(lock):
            repo.refuse(REFUSALS["one_run"])
        try:
            return _queue(top, only, left_out)
        finally:
            codex._unlock(lock)


def _item_worktrees(top: Path):
    return close._item_worktrees(top)


def ready_items(top: Path, current: str) -> set[str]:
    return close.ready_items(top, current)


def _remote_size(top: Path) -> int:
    """Configured SSH host agent places, or 0 when local-only or unreachable."""
    from forge.adapters import box, box_ssh
    try:
        if repo.config(top)["boxes"] != "ssh":
            return 0
        saved = box.record(top)
        if not saved:
            return 0
        probe = box_ssh.ssh(saved["host"], f"{box_ssh.PYTHON}\nforge lanes --json || exit 1")
        if probe.returncode:
            return 0
        return max(0, int(json.loads(probe.stdout)["agents"]["size"]))
    except (box.ProviderError, OSError, ValueError, KeyError, TypeError, repo.Refused):
        return 0


def _item_lane(item: str, branch: str, ready: bool, remote_limit: int,
               trees: dict[str, Path], probe_cache: dict[tuple[str, str], bool]) -> str:
    """Classify an unstarted item as 'remote' when it can run on SSH, else 'local'."""
    if remote_limit <= 0 or ready:
        return "local"
    tree = trees.get(branch)
    if tree is None:
        return "local"
    try:
        cfg = repo.config(tree)
    except (repo.Refused, OSError, ValueError, KeyError):
        return "local"
    if cfg["boxes"] != "ssh":
        return "local"
    from forge.workflows import box_rounds, review_retry
    if box_rounds.pending(tree, item):
        return "remote"
    if (repo.git("status", "--porcelain", "-uall", "--no-renames", cwd=tree)
            or any(line.startswith("160000 ") for line in repo.git("ls-files", "--stage", cwd=tree).splitlines())):
        return "local"
    state = repo.read_state(item, tree) or {}
    building = needs_build(tree, item, state)
    if not building and (state.get("status") == "waiting for checks"
                         or (state.get("review") or {}).get("skipped")):
        return "local"
    if building:
        operation = "work"
        family = state.get("tool") or state.get("worker") or (cfg["tools"] if cfg["tools"] != "both" else "codex")
    else:
        operation = "review"
        review_cfg = {**cfg, "reviews": state["reviewer"]} if state.get("reviewer") else cfg
        try:
            family = review_retry.review_family(review_cfg, state.get("worker"), item, check_installed=False)
        except repo.Refused:
            return "local"
    key = (operation, family)
    if key not in probe_cache:
        probe_cache[key] = box_rounds.candidate(
            tree, cfg, family, "", operation=operation, problems=[], allow_busy=True,
        ) is not None
    return "remote" if probe_cache[key] else "local"


def land_order(tree: Path, item: str) -> tuple[int, str]:
    return (int(repo.git("log", "-1", "--diff-filter=A", "--format=%ct", "--",
                         repo.state_path(item), cwd=tree) or 0), item)


def _queue(top: Path, only: set[str], left_out: set[str]) -> int:
    """Close and merge every change in close, bases before stacked fixes, otherwise oldest first.
    Run up to the agent places at once. An unready change waits for a ready agent merge or
    for an older change that shares a file. With `only`, just those changes."""
    from forge.workflows import land_queue

    repo.git("fetch", "-q", "origin", cwd=top)
    default = repo.default_branch(top)
    hold = repo.merge_setting(top) == "agent"
    (changes, needs, stacked, branches, item_pools, item_meta,
     ready_to_merge, queued, order) = land_queue.collect_queue_items(
        top, only, left_out, default=default, hold=hold, in_close=IN_CLOSE,
        item_worktrees=_item_worktrees, land_order=land_order,
        completed_handback=_completed_handback, needs_merge_cleanup=_needs_merge_cleanup, say=say,
    )
    running: dict[str, tuple[subprocess.Popen, threading.Thread, list[str]]] = {}
    slots: dict[str, str] = {}
    item_lanes: dict[str, str] = {}
    finished, waiting, merged, ready_prs, queued_prs = set(), set(), [], [], []
    pending_evidence: dict[str, tuple[int, str, str]] = {}
    main_waits: dict[str, str] = {}
    collided: dict[str, int] = {}  # how often an item met another change's git lock
    remote_limit = _remote_size(top)
    trees = dict(_item_worktrees(top)) if remote_limit > 0 else {}
    probe_cache: dict[tuple[str, str], bool] = {}
    item_lane_kind = {
        item: _item_lane(item, branches[item], ready, remote_limit, trees, probe_cache)
        for _, item, _, ready in changes
    }

    def _active_counts() -> tuple[int, int]:
        local = sum(slots.get(name) == "active" and item_lanes.get(name) != "remote" for name in running)
        remote = sum(slots.get(name) == "active" and item_lanes.get(name) == "remote" for name in running)
        return local, remote

    def _spawn(target: Path, name: str, s: dict[str, str], w: runner_events.EventWaiter):
        return _child(target, name, s, w, item_lanes, item_lane_kind.get(name, "local"), item_lane_kind)

    with runner_events.EventWaiter(watch_files=False) as waiter:
        while len(finished) < len(changes):
            waiter.begin_pass()
            before, local_limit, local_blocked = len(finished), machine.half_cores(), False
            local_active, remote_active = _active_counts()
            busy_pools = ci_pools.busy_ci_pools(top)
            # A returning child takes a free laptop place before any new local close starts.
            for item, (child, _, _) in running.items():
                if slots[item] == SLOT_RESUME and child.poll() is None:
                    if local_active >= local_limit:
                        local_blocked = True
                        break
                    item_lanes[item] = "local"
                    slots[item] = "active"
                    local_active += 1
                    with suppress(BrokenPipeError):  # The child ended after poll; the result below owns it.
                        child.stdin.write("resume\n")
                        child.stdin.flush()
            for index, (age, item, files, ready) in enumerate(changes):
                if item in running or item in finished:
                    continue
                deps = stacked[item]
                missing = next((dep for dep in deps if dep not in queued
                                and not task._merged(f"origin/{default}", dep, top)), None)
                if missing:
                    needs[item] = (age, *needs[missing][1:]) if missing in needs else (
                        age, f"its base {missing} is not merged.", f"forge land {missing}")
                    finished.add(item)
                    continue
                if hold and any(dep in queued for dep in deps):
                    if any(dep in queued and dep not in finished for dep in deps):
                        continue
                    shared_wait = next((dep for dep in deps if main_waits.get(dep) == "the shared check"), None)
                    if shared_wait:
                        main_waits[item] = main_waits[shared_wait]
                        finished.add(item)
                        continue
                    failed_dep = next((dep for dep in deps if dep in needs or dep in pending_evidence), None)
                    if failed_dep:
                        results = needs if failed_dep in needs else pending_evidence
                        results[item] = (age, *results[failed_dep][1:])
                        finished.add(item)
                        continue
                # The hold first, so a held change says whom it waits for whatever the places are doing.
                older = next(((other, min(files & theirs)) for _, other, theirs, _ in changes[:index]
                              if other not in finished and files & theirs), None)
                if older and not ready and hold:
                    if item not in waiting:
                        say(f"{item} waits for {older[0]}: both change {older[1]}.")
                        waiting.add(item)
                    continue
                if not ready and any(
                        all(task._merged(f"origin/{default}", dep, top) for dep in stacked[other])
                        and slots.get(other) != SLOT_WAIT and not (item_pools[other] & busy_pools)
                        for other in ready_to_merge - finished):
                    continue
                if ci_pools.land_pool_blocked(
                        item, item_pools, item_meta, busy_pools, ready_to_merge, running, slots, SLOT_WAIT):
                    continue
                lane = item_lane_kind.get(item, "local")
                # Keep queue order: the next change starts once every started one has entered close.
                if any(child.poll() is None and f"Closing {other}." not in lines
                       and (lane != "remote" or item_lanes.get(other) == "remote" and slots.get(other) == "active")
                       for other, (child, _, lines) in running.items()):
                    continue
                if lane == "remote":
                    if remote_active >= remote_limit:
                        continue
                elif local_active >= local_limit:
                    local_blocked = True
                    continue
                say(f"Starting {item}.")
                running[item] = _child(top, item, slots, waiter, item_lanes, lane, item_lane_kind)
                if lane == "remote":
                    remote_active += 1
                else:
                    local_active += 1
            for age, item, *_ in changes:
                if item not in running or running[item][0].poll() is None:
                    continue
                land_queue.finish_queue_child(
                    top, default, age, item,
                    running=running, slots=slots, waiter=waiter, collided=collided,
                    finished=finished, main_waits=main_waits, queued_prs=queued_prs,
                    ready_prs=ready_prs, merged=merged, needs=needs,
                    pending_evidence=pending_evidence, order=order, branches=branches,
                    item_pools=item_pools, item_meta=item_meta,
                    spawn_child=_spawn, merged_fn=_merged, stop_fn=_stop, say=say,
                )
                if item not in running:
                    item_lanes.pop(item, None)
            if len(finished) < len(changes) and len(finished) == before:
                local_active, _ = _active_counts()
                need_poll = (local_blocked and local_active < machine.half_cores(0)
                             or bool(busy_pools) and not (ci_pools.ci_pool_state(top)["waiting_items"] & running.keys()))
                waiter.wait(time.monotonic() + 1.0 if need_poll else None)
    return land_queue.print_queue_summary(
        merged=merged, ready_prs=ready_prs, queued_prs=queued_prs, needs=needs,
        main_waits=main_waits, pending_evidence=pending_evidence, left_out=left_out, say=say,
    )


def _stop(item: str, age: int, lines: list[str], code: int | None) -> tuple[int, str, str]:
    """What stopped a change: land's refusal, which follows its stop line and may run over several lines."""
    at = max((n for n, line in enumerate(lines) if line.startswith("Next: ")), default=0)
    said = max((n for n, line in enumerate(lines[:at]) if line == f"Stopped: {item} needs you."),
               default=at - 2) + 1
    return (age, "\n".join(lines[said:at]), lines[at][len("Next: "):]) if at else (
        age, f"its land run ended with exit code {code}.", f"forge land {item}")


def _child(top: Path, item: str, slots: dict[str, str], waiter: runner_events.EventWaiter,
           item_lanes: dict[str, str] | None = None, lane: str = "local",
           item_lane_kind: dict[str, str] | None = None) -> tuple[subprocess.Popen, threading.Thread, list[str]]:
    """forge land <item> in its own process, since close and merge change the working folder; its
    lines come out prefixed with the change's name."""
    code = (f"import sys; sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r}); "
            "from forge.cli import main; raise SystemExit(main())")
    child = subprocess.Popen([sys.executable, "-c", code, "land", item], cwd=top,
                             env={**os.environ, QUEUED: "1", LANE_ENV: lane},
                             stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             encoding="utf-8", errors="replace")
    lines: list[str] = []
    slots[item] = "active"
    if item_lanes is not None:
        item_lanes[item] = lane
    waiter.watch_child(child, tag=("child", item))

    def relay() -> None:
        for line in child.stdout:
            text = line.rstrip("\n")
            if text == SLOT_POOLS:
                waiter.signal(("pools", item))
            elif text in (SLOT_WAIT, SLOT_RESUME):
                slots[item] = text
                waiter.signal(("slot", item))
            else:
                if item_lane_kind is not None and text.startswith(_LAPTOP_FALLBACKS):
                    item_lane_kind[item] = "local"
                lines.append(text)
                say(f"{item}: {text}")
                if text == f"Closing {item}.":
                    waiter.signal(("closing", item))
    reader = threading.Thread(target=relay, daemon=True)
    reader.start()
    return child, reader, lines


COMMANDS = [{
    "words": "land", "run": "land", "changes_state": True,
    "help": "Build, close, fix and merge a task or fix",
    "args": [(('item',), {"nargs": "*", "help": "the task or fix to land; name several to land only those"}),
             (("--note",), {"metavar": "TEXT", "help": "guide the first round this run starts"}),
             (("--tool",), {"choices": ["claude", "codex", "antigravity"], "metavar": "FAMILY",
                            "help": "build this item with this tool, now and in later rounds"}),
             (("--all",), {"action": "store_true",
                           "help": "close and merge every change in close, oldest first"})],
    "position": 165,
    "listing": (
        "| `forge land <item>` / `forge land <item> <item> ...` / `forge land --all` | Builds, closes, "
        "runs at most one fix round and merges a task or fix where the repo allows agent merges; "
        "`--all` closes and merges every change in close, and several named items only those, oldest "
        "first, several at a time, with its own close and checks for each item; `--note \"<text>\"` "
        "guides one item's first round and `--tool <family>` chooses one item's builder; run it in the background |"
    ),
}]
