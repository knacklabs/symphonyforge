"""forge close: close a task or fix by the close rule.

Bring the default and remote branches in. Publish early for CI screenshots when available.
Wait for the checks on the final pushed head.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal
from collections.abc import Callable

from forge.workflows.close_remote import (
    REFUSALS as _REMOTE_REFUSALS, blocked_in_ci, gh as _gh, push_ready as _push_ready,
    reconcile, replay_backup_ref, replay_baseline, replay_lease, save_replay, squash_replay,
    using_worktree,
)
from forge.workflows.pr_block import bounded_body as _bounded_body
from forge import __version__
from forge.state import score
from forge.workflows import app_baseline, ask_tool, autoreview, codex, db_boundaries, dependency_time, design, githooks, init, migration_warnings, owner_choices, pr_block, proof as done_when_proof, read_notes, review, review_cause, review_skip, spotted, task, time_records
from forge.workflows import repo_runtime as repo
from forge.workflows import sync_output as sync
from forge.workflows import plan_records as story
from forge.workflows import stop_records as stops
from forge.workflows import checks, merge_checks, merge_timings, merge_review

SWITCH_WORKER = {"claude": "codex", "codex": "claude", "antigravity": "claude"}
from forge.workflows.refusals import CLOSE as REFUSALS
REFUSALS.update(review_skip.REFUSALS)
# forge merge enable's fix is known by these; only the repo owner merges it.
WHY, DONE = "Let the agent merge this repo's ready pull requests.", 'The default branch\'s forge.toml sets merge = "agent".'


def close(args: argparse.Namespace) -> int:
    from forge.workflows import box_rounds
    if (tool := getattr(args, "tool", None)) and args.resolve != "switch":
        repo.refuse(REFUSALS["bad_choice"], item=args.item, choices="more|split|accept")
    with using_worktree(repo.root(), args.item):
        top = _worktree(args.item, tool=tool)
        with checks.track_close(top, args.item) as finish:
            box_rounds.clear_prepared(top, args.item, "review", f"forge close {args.item}")
            return checks.publish_on_exit(top, args.item, lambda: _close(args, top, finish))


IN_CLOSE = ("reviewing", "fixing", "waiting for checks", "ready")


def _item_worktrees(top: Path):
    for branch, tree in story.worktrees(top).items():
        kind, _, name = branch.partition("/")
        if kind not in ("task", "fix", "forge") or not repo.ITEM.fullmatch(name):
            continue
        with using_worktree(top, name):
            if tree.is_dir():  # Cleanup may have finished while we acquired the lease.
                yield branch, tree


def ready_items(top: Path, current: str) -> set[str]:
    """Other active agent-merge items with close evidence at their current head.

    Read close receipts directly: a report can hide tasks during a plan read,
    and its cached optional checks do not revoke a completed local close.
    """
    from forge.workflows import board_reads as nextstep

    found = set()
    main = story.landed_ref(top)
    for branch, tree in _item_worktrees(top):
        entry = task.branch_item(branch, tree)
        if not entry:
            continue
        item, state = entry
        if item == current:  # close already established this item's readiness
            continue
        state = nextstep.at_ref(top, item, state)
        if (state.get("status") not in IN_CLOSE or merger(tree, state) != "agent"
                or state.get("stop") and not state["stop"].get("choice")
                or task._merged(main, item, top)
                or state.get("stacked_on") and not task._merged(main, state["stacked_on"], top)):
            continue
        if nextstep._item_readiness(item, state, tree)[0] == "ready":
            found.add(item)
    return found


def _close(args: argparse.Namespace, top: Path, finish: Callable[..., None]) -> int:
    from forge.workflows import backfill
    from forge.workflows import close_steps, records, review_retry, routing
    ENABLE = merge_checks.ENABLE

    item = args.item
    reviewer = getattr(args, "reviewer", None)
    state, cfg = repo.read_state(item, top) or {}, repo.config(top)
    skip = review_skip.requested(args, top, item, state)
    retried_history = (repo.forge_dir(top) / "backfill-pending").exists()
    if retried_history:
        backfill.run(top)
        state, cfg = repo.read_state(item, top) or {}, repo.config(top)
    merge_reviewer = ((state.get("review") or {}).get("family")
                      if getattr(args, "retry_review", False) else None)
    refreshed = migration_warnings.before_close(top)
    switch = (item == ENABLE and state.get("kind") == "fix" and
              (state.get("why"), state.get("done_when")) == (WHY, DONE))
    choice, reason = getattr(args, "resolve", None), getattr(args, "reason", None)
    continued = (os.environ.pop("FORGE_CLOSE_ACCEPTED", "") == "1" and choice == "accept"
                 and reason and (state.get("stop") or {}).get("choice") == choice
                 and state["stop"].get("reason") == reason.strip())
    if choice or reason is not None and not (skip or reviewer):
        resolved_code, state = close_steps.apply_owner_resolve(
            args, top, item, state, finish, continued=bool(continued),
            title_fn=_title, start_follow_up=_start_follow_up, known_fn=_known,
            save_fn=_save, refresh_record_fn=_refresh_record)
        if resolved_code is not None:
            return resolved_code
    if not switch:
        check_stop(item, state, top)
    question = owner_choices.worker_question(top, item, branch_pr(top, state))
    branch_name = state.get("branch")
    if (branch_name and (question and state.get("worker_question") or stops.pending_failure(top, f"share-wait:{item}"))
            and repo.run("git", "rev-parse", f"origin/{branch_name}", cwd=top).stdout.strip()
            != repo.git("rev-parse", "HEAD", cwd=top)):
        share_wait(top, item, state, push=True)
    if question:
        repo.refuse(REFUSALS["question"], item=item, question=ask_tool.format_worker_question(question, target=item), choices=owner_choices.review_choices(state, stuck=True))
    if cfg["test_place"] == "ci" and not cfg["checks"]:
        repo.refuse(REFUSALS["no_checks"])
    branch, default = state["branch"], repo.default_branch(top)
    stacked_on = state.get("stacked_on") if "/" in item else ""
    pr = _pull_request(top, branch)
    adopting = state.get("kind") == "adopt"
    if pr and pr["state"] == "MERGED":
        return close_steps.finish_already_merged(
            top, item, state, branch, default, cfg, pr, adopting, retried_history, finish,
            attach_fn=_attach, refresh_record_fn=_refresh_record, merged_fn=_merged)

    checks.required(top, default)
    if os.environ.get("FORGE_RUNNER") != "1":
        review_retry.close_config(top, routing.routed_reviews(top, cfg),
                                  state, item, reviewer, skip, merge_reviewer, check_installed=False, reviewer_reason=reason)
    repairs = bool(stacked_on and (state.get("review") or {}).get("commit") and
                   merge_review.repairs(top, state["review"]["commit"]))
    migration_warnings.fetch_default(top, default, refreshed=refreshed)
    refreshed = True
    if (task._merged(f"origin/{default}", item, top)
            and repo.run("git", "merge-base", "--is-ancestor", f"origin/{default}", "HEAD", cwd=top).returncode != 0):
        return close_steps.finish_already_merged(
            top, item, state, branch, default, cfg, pr, adopting, retried_history, finish,
            attach_fn=_attach, refresh_record_fn=_refresh_record, merged_fn=_merged, pass_default=True)
    if removed_notice := stops.removed_split_files_notice(top, item, state):
        print(removed_notice, flush=True)
    close_steps.merge_default_or_record_conflict(
        args, top, item, state, branch, default, pr, cfg, refreshed=refreshed,
        finish=finish, merge_default_fn=_merge_default, refresh_record_fn=_refresh_record,
        publish_fn=_publish)
    reconcile(top, branch)
    state = repo.read_state(item, top) or state
    previous = state.get("review") or {}
    dismissals = review.dismissals(args.dismiss, args.because, item, previous)
    legacy_diff = None
    if (previous and "branch_diff" not in previous and previous.get("changed") ==
            review.fingerprint("HEAD", item, top, state, f"origin/{default}")):
        legacy_diff = review.fingerprint(previous["commit"], item, top, state,
                                         f"origin/{default}", branch_diff=True)
    stacked_waiting = bool(stacked_on and not task._merged(f"origin/{default}", stacked_on, top))
    released = stacked_on and not stacked_waiting and dependency_time.stacked_wait(
        top, item, stacked_on, state, f"origin/{default}", pr, blocked=False)
    review_ref, pr_target = f"origin/{default}", default
    if stacked_waiting:
        base = githooks.fix_base(top, state, review_ref, "HEAD")
        task.check_foreign_work(top, item, f"origin/{default}",
                                base if stacked_on.split("/")[0] == item.split("/")[0] else review_ref)
        repo.git("merge", "-q", "--no-edit", "-s", "ours", base, cwd=top)
        review_ref = f"forge-stack/{item.replace('/', '-')}"
        repo.git("update-ref", f"refs/remotes/{review_ref}", base, cwd=top)
        pr_target = f"task/{stacked_on.replace('/', '-')}"
    else:
        task.check_foreign_work(top, item, review_ref, review_ref)
    if pending := time_records.pending_merge_wait(top, item, (pr or {}).get("body") or "", reason="merge conflict"):
        repo.record_event(top, item, "owner wait end", wait_id=pending["id"])
        if cfg["test_place"] == "local":
            _refresh_record(top, item, state, pr)
    size_lines, size_files = time_records.change_size(top, review_ref)
    if "/" in item:
        key = item.split("/")[0]
        design.check(top, design.kept_plan(top, key), "HEAD", required=False)
        if size_lines > 400:
            print(f"Warning: This part changes {size_lines} lines outside tests and docs; aim for about 400.")
    task.check_settings_change(item, top, state, default)
    from forge.workflows import pins

    pins.resume_pin(top, cfg["version"], getattr(args, "land_rounds", None), accepted=choice == "accept",
                    before=getattr(args, "pin_before", None))
    cfg = review_retry.close_config(top, routing.routed_reviews(top, records.sample_data_off(top, item), backup=True),
                                    state, item, reviewer, skip, merge_reviewer, check_installed=False, reviewer_reason=reason)
    if reviewer and reviewer != state.get("reviewer"):
        state["reviewer"] = reviewer
        _save(top, item, state, "Save the reviewer for this item")
    local_tests = cfg["test_place"] == "local"
    if not local_tests and "tests" in state:
        state.pop("tests")
        _save(top, item, state, "Leave change tests to CI")
    if (fixture_code := close_steps.check_switch_and_fixtures(top, item, default, switch)) is not None:
        return fixture_code
    spotted.check(top, item)
    design.require_working_build(top, review_ref)
    head = repo.resolve_commit(top, "HEAD")
    base = repo.resolve_commit(top, review_ref)
    baseline = repo.git("merge-base", base, head, cwd=top)
    changed_files = repo.git("diff", "--name-only", "-z", "--no-renames", baseline, head, cwd=top).split("\0")
    app_baseline.check(top, cfg, baseline, changed_files, head=head)
    if cfg.get("repo") == "client":
        db_boundaries.check(top, head, changed_files)
    app_baseline.services(top, cfg, head=head)
    app_baseline.migrations(top, cfg, baseline)
    if not adopting:
        _synced(top, item, changed_files)
    if skip:
        review_skip.requested(args, top, item, state)
    task.warn_fix_kind(top, state, review_ref)
    ancestor, files = baseline, changed_files
    check = close_steps.evaluate_review_freshness(
        top, item, state, cfg, default=default, head=head, base=base, ancestor=ancestor,
        files=files, review_ref=review_ref, previous=previous, legacy_diff=legacy_diff,
        stacked_on=stacked_on, choice=choice, switch=switch, skip=skip, repairs=repairs,
        local_tests=local_tests, pr=pr)
    result, fresh, refreshed = check["result"], check["fresh"], check["refreshed"]
    requested = [(previous["findings"][number - 1], because,
                  review.dismissal_line(top, item, result["commit"] if fresh else head, review_ref, because.split()[0]))
                 for number, because in dismissals]
    evidence = ("\n\n".join(part for part in (
                    review.before_coding(top, base, head),
                    review.commit_paragraph(top, review_ref, "Functional check:")) if part),
                done_when_proof.for_close(top, item, review_ref, local_tests=local_tests))
    repo.record_event(top, item, "close result")  # a stuck worker counts failures once per close
    lead = pr_block.opening(top, item, base, head, _title(top, item, state)[2], check["branch_diff"])
    result, cfg, pr, evidence, failed, tested, command, screen_run, deferred, areas = close_steps.run_review_and_local_tests(
        args, top, item, state, cfg, branch=branch, pr_target=pr_target, pr=pr, head=head, base=base,
        ancestor=ancestor, review_ref=review_ref, files=files, previous=previous, result=result,
        evidence=evidence, lead=lead, changed=check["changed"], branch_diff=check["branch_diff"],
        fresh=fresh, local_tests=local_tests, switch=switch, records_only=check["records_only"],
        skip=skip, docs_check=check["docs_check"], replayed=check["replayed"], repairs=repairs,
        stale_migration=check["stale_migration"], mechanical_invalid=check["mechanical_invalid"],
        decisions=check["decisions"], ci_repair=check["ci_repair"], light=check["light"],
        reviewer=reviewer, merge_reviewer=merge_reviewer, reason=reason,
        publish_fn=_publish, save_fn=_save, areas_fn=_areas,
        test_only_baseline=check["test_only_baseline"], test_only_base=check["test_only_base"],
        test_only_paths=check["test_only_paths"], full_branch_review=check["full_branch_review"])
    pr, head, local, ci, serious, stopped, round_number = close_steps.persist_and_push_review(
        args, top, item, state, cfg, branch=branch, default=default, pr_target=pr_target, pr=pr,
        head=head, review_ref=review_ref, previous=previous, result=result, dismissals=dismissals,
        requested=requested, evidence=evidence, lead=lead, fresh=fresh, refreshed=refreshed,
        released=released, records_only=check["records_only"], switch=switch,
        replayed=check["replayed"], local_tests=local_tests, failed=failed, tested=tested,
        command=command, screen_run=screen_run, deferred=deferred, areas=areas,
        stacked_on=stacked_on, stacked_waiting=stacked_waiting, finish=finish,
        known_fn=_known, save_fn=_save, publish_fn=_publish, attach_fn=_attach)

    close_steps.report_review_and_tests(
        top, item, state, result, serious, stopped, round_number, failed, tested, command)
    # forge-pr-check runs from the base branch, which gets Forge when adoption merges.
    try:
        required = checks.required(top, default, head) if local_tests else None
        if (not local_tests or required is not None) and not stacked_waiting:
            names = required if required is not None else [
                name for name in cfg["checks"] if not (adopting and name == "forge-pr-check")]
            checks.wait(top, item, head, names,
                        branch=branch, progress=getattr(args, "wait_for_progress", False),
                        slot=getattr(args, "check_slot", None))
            ci = "passed" if names else "no required checks"
    except BaseException as error:
        finish("failed")
        ci_failed = isinstance(error, repo.Refused) and error.entry in (
            checks.REFUSALS["red"], checks.REFUSALS["timeout"])
        ci = "failed" if ci_failed else "waiting"
        _publish(top, item, state, branch, default, pr, result, evidence,
                 lead=lead, verification=local + f"CI: {ci}.")
        raise
    return close_steps.finalize_ready(
        args, top, item, state, cfg, branch=branch, default=default, pr=pr, head=head, base=base,
        stacked_on=stacked_on, stacked_waiting=stacked_waiting, result=result, evidence=evidence,
        lead=lead, local=local, ci=ci, local_tests=local_tests, size_lines=size_lines,
        size_files=size_files, choice=choice, retried_history=retried_history, finish=finish,
        pull_request_fn=_pull_request, merge_default_fn=_merge_default, publish_fn=_publish,
        merger_fn=merger, ready_items_fn=ready_items, close_fn=close)


def _known(top: Path, item: str, state: dict[str, Any], base: str, previous: dict[str, Any]) -> list[Any]:
    """The item's known findings; an item reviewed before the list gets its saved rounds first."""
    if "known" not in state:
        state["known"] = []
        for number, old in enumerate(review._history(top, item, base, previous, state=state), 1):  # pyright: ignore[reportPrivateUsage] -- shares review history helper
            score.remember(state["known"], old, number, _areas(top, old))
    return state["known"]


def _areas(top: Path, result: dict[str, Any]) -> dict[tuple[str, str], str]:
    return {score.identity(f["file"], f["title"]): review.area(top, result["commit"], f["file"], f["line"])
            for f in result.get("findings", [])}


def _start_follow_up(top: Path, state: dict[str, Any], why: str, done: str) -> str:
    source_item = (m.group(1) if (m := re.match(r"^Review findings split from ([^:\s]+):", why))
                   else (task.branch_item(repo.current_branch(top), top) or ("fix", {}))[0])
    root, parent_depth = stops.split_origin(source_item, state)
    depth = parent_depth + 1
    slug = stops.split_slug(root)
    files = stops.cited_split_files({"why": why, "done_when": done})
    if depth >= 2:
        print(
            f"Warning: {source_item} is already a follow-up split (depth {depth}); "
            "prefer Accept or Drop instead of spawning another split fix.",
            flush=True,
        )
    out, here = io.StringIO(), os.getcwd()
    try:
        os.chdir(top)
        with contextlib.redirect_stdout(out):
            task.fix_start(argparse.Namespace(
                why=why, done=done, slug=slug, parent=repo.current_branch(top),
                kind=state.get("fix_kind") or "mechanical", split_fix=True,
                split_from=root, split_depth=depth, split_files=files))
    finally:
        os.chdir(here)
    return re.search(r"Started fix (\S+)", out.getvalue())[1]


def check_stop(item: str, state: dict[str, Any], top: Path | None = None) -> None:
    """A recorded choice releases a stop; a clean review does not."""
    if (stop := state.get("stop")) and "question" in stop:
        if not stop.get("choice"):
            repo.refuse(REFUSALS["stuck"], item=item, question=stop["question"] if stop.get("predicted_files") else ask_tool.format_stuck_question(stop["question"], item=item, tool=stop.get("tool") or state.get("tool") or "", can_split=not owner_choices.split_fix(state)), choices=owner_choices.review_choices(state, stuck=True))
        return
    if state.get("stop") and not state["stop"].get("choice"):
        repo.refuse(REFUSALS["hotspot"], item=item,
                    question=review.stop_question(top or _worktree(item), item, state),
                    **{"round": sum(step["step"] == "review" for step in state.get("steps", [])),
                       **state["stop"]}, choices=owner_choices.review_choices(state))


stuck_round = owner_choices.stuck_round


stuck_stop = owner_choices.stuck_stop


branch_pr = owner_choices.branch_pr


share_wait = owner_choices.share_wait


merger = owner_choices.merger


def _worktree(item: str, *, tool: str | None = None) -> Path:
    """Find the item's checkout, including work published on another machine."""
    task.require_active(item)
    branches = [f"task/{item.replace('/', '-')}"] if "/" in item else [f"fix/{item}", f"forge/{item}"]
    if tree := task.pick_up(item, branches, tool=tool):
        return tree
    repo.refuse(REFUSALS["not_started"], item=item)


def _merge_default(top: Path, item: str, branch: str, default: str,
                   pr: dict[str, Any] | None, cfg: dict[str, Any], refreshed: bool = False,
                   *, publish: bool = True) -> None:
    migration_warnings.fetch_default(top, default, refreshed=refreshed)
    repo.command_fact(("fetch default", default), top, lambda: None)
    if (task._merged(f"origin/{default}", item, top)
            and repo.run("git", "merge-base", "--is-ancestor", f"origin/{default}", "HEAD", cwd=top).returncode != 0):
        return
    state = repo.read_state(item, top) or {}
    base, parent = str(state.get("base", "")), str(state.get("stacked_on", ""))
    target, original = f"origin/{default}", repo.git("rev-parse", "HEAD", cwd=top)
    parent_branch = f"task/{parent.replace('/', '-')}" if parent else ""
    if "/" in item and parent and not task._merged(target, parent, top):
        return
    if ((state.get("land") or {}).get("conflict")
            and not repo.run("git", "rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=top).returncode):
        files = repo.git("diff", "--name-only", "--diff-filter=U", "-z", cwd=top).rstrip("\0")
        repo.refuse(REFUSALS["conflict"], item=item, default=default, branch=branch,
                    files=", ".join(files.split("\0")) if files else "the unfinished merge")
    stacked_part = "/" in item and bool(parent) and task._merged(target, parent, top)
    if (stacked_part and not task.forge_merged(target, parent, top)
            and (pr or {}).get("baseRefName") == parent_branch):
        repo.refuse(REFUSALS["base_merged_by_hand"], item=item, base=parent,
                    number=(pr or {}).get("number"), default=default)
    if repo.run("git", "merge-base", "--is-ancestor", target, "HEAD", cwd=top).returncode == 0:
        return
    trial = repo.run("git", "merge-tree", "--write-tree", "--no-messages", "HEAD", target, cwd=top)
    if trial.returncode not in (0, 1):
        trial.check_returncode()
    # Once the part includes the landed parent, replay would discard its merge resolutions.
    clean_update = stacked_part and trial.returncode == 0 and task._merged(
        repo.git("merge-base", "HEAD", target, cwd=top), parent, top)
    if (not clean_update and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base) and (stacked_part or trial.returncode
            and state.get("kind") == "fix" and repo.ITEM.fullmatch(parent) and task._merged(target, parent, top))
            and repo.run("git", "merge-base", "--is-ancestor", base, "HEAD", cwd=top).returncode == 0):
        target = repo.git("rev-parse", target, cwd=top)
        baseline = replay_baseline(top, item, base, target, original)
        lease = replay_lease(top, item, branch, original, REFUSALS["replay_remote"])
        from forge.workflows import runner_claim
        if (claim := runner_claim.active_for(branch)) and lease != claim.head:
            claim.aborted = True
            raise runner_claim.ClaimLost("The remote branch moved before replay.")
        merged = repo.run("git", "merge-tree", "--write-tree", "--name-only", "-z",
                          "--no-messages", baseline, original, cwd=top)
        if merged.returncode not in (0, 1):
            merged.check_returncode()
        tree, *files = merged.stdout.rstrip("\0").split("\0")
        if merged.returncode and not (tree := merge_timings.resolve(
                top, tree=tree, files=files, ours=original, incoming=target)):
            repo.refuse(REFUSALS["replay_conflict"], default=default, files=", ".join(files),
                        item=item)
        # The original commits need a ref even if close stops before making the remote tag.
        repo.git("update-ref", replay_backup_ref(branch, original), original, cwd=top)
        # Pin the rebase against the developer's Git settings: no recreated merges, the engine that
        # keeps empty commits, no autostash and no moving of other branches.
        done = repo.run("git", "rebase", "--merge", "--no-rebase-merges", "--no-autostash",
                        "--no-update-refs", "--onto", target, baseline, cwd=top)
        if done.returncode and not merge_timings.resolve(
                top, replay=True, ours=":3", incoming=":2"):
            conflicts = repo.git("diff", "--name-only", "--diff-filter=U", cwd=top).splitlines()
            repo.run("git", "rebase", "--abort", cwd=top)
            if not conflicts:
                done.check_returncode()
            # The final merge is clean even though an intermediate commit clashes.
            replayed = squash_replay(top, baseline, original, target, tree)
            repo.git("reset", "--keep", replayed, cwd=top)
        if repo.git("rev-parse", "HEAD^{tree}", cwd=top) != tree:
            evidence = (review.commit_paragraph(top, baseline, "Functional check:", original) or
                        review.commit_paragraph(top, baseline, "Proof list:", original))
            repo.git("read-tree", "-u", "-m", tree, cwd=top)
            repo.git("commit", "-q", "-m", "Keep the follow-up's merge edits", "-m", evidence, cwd=top)
        if task.show(original, ".factory/client-signoff.json", top) is not None:
            repo.git("checkout", original, "--", ".factory/client-signoff.json", cwd=top)
            repo.commit_state("Keep the sign-off rounds after replay", ".factory/client-signoff.json", top=top)
        sync.refresh_merged_guides(top, original)
        save_replay(top, branch, original, lease)
        if publish:
            checks.push_after_checks(top, branch)
        return
    parent_behind = clean_update and (pm := task._merge_commit(target, parent, top)) and repo.run("git", "merge-base", "--is-ancestor", pm, "HEAD", cwd=top).returncode
    if not parent_behind and trial.returncode == 0 and (pr or {}).get("mergeable") != "CONFLICTING" and (pr or {}).get("mergeStateStatus") != "BEHIND":
        return
    done = repo.run("git", "merge", "-q", "--no-edit", f"origin/{default}", cwd=top,
                    env={**os.environ, "LC_ALL": "C"})
    if done.returncode == 0:
        return sync.refresh_merged_guides(top, original)
    files = repo.git("diff", "--name-only", "--diff-filter=U", cwd=top).splitlines()
    if not files:
        raise subprocess.CalledProcessError(done.returncode, ["git", "merge"], done.stdout,
                                            done.stderr)
    try:
        if merge_timings.resolve(top):
            return sync.refresh_merged_guides(top, original)
        # Read sync's inventory from a clean tree: conflicted adapters may not even parse.
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder) / "default"
            repo.git("worktree", "add", "-q", "--detach", str(base), f"origin/{default}", cwd=top)
            try:
                ours = Path(__file__).resolve().parent.parent
                generated = set() if any((top / path).resolve().is_relative_to(ours) for path in files) \
                    else set(sync.files(base, cfg, ui_paths=files))
                if folder := githooks.husky_folder(base):
                    # Sync adds Forge's line, but the rest of these hooks belongs to the user.
                    generated.difference_update((folder.resolve() / hook).relative_to(base.resolve()).as_posix()
                                                for hook in ("pre-commit", "pre-push"))
                if cfg.get("repo") == "forge-source":
                    generated.add("docs/commands.md")
            finally:
                repo.git("worktree", "remove", "-f", str(base), cwd=top)
        if not {githooks.ANTIGRAVITY_SKILLS, githooks.ANTIGRAVITY_HOOKS}.intersection(files) and set(files) <= generated:
            repo.git("restore", f"--source=origin/{default}", "--staged", "--worktree", "--",
                     *files, cwd=top)
            release = "v" + repo._pin((top / "forge.toml").read_text(encoding="utf-8"))  # pyright: ignore[reportPrivateUsage] -- reads pinned version from forge.toml
            # Keep argv on one line for uv's Windows .cmd shims.
            script = ("from forge import repo, sync, githooks; "
                      "top = repo.root(); cfg = repo.config(top); folder = githooks.husky_folder(top); "
                      "keep = frozenset((folder.resolve() / hook).relative_to(top.resolve()).as_posix() "
                      "for hook in ('pre-commit', 'pre-push')) if folder else frozenset(); "
                      f"sync.write(top, cfg, keep, **({{'ui_paths': {files!r}}} if hasattr(sync, 'ui_candidates') else {{}})); "
                      "sync.write_file(top, 'docs/commands.md', sync.command_page()) "
                      "if cfg.get('repo') == 'forge-source' else None")
            if (cfg.get("repo") != "forge-source" and release != cfg["version"]
                    and repo.VERSION.fullmatch(release)):
                # Isolate Python imports too: the old checkout may have set PYTHONPATH.
                done = repo.run("uv", "run", "--isolated", "--no-project", "--with",
                                f"symphony-forge=={release.removeprefix('v')}",
                                "--python", sys.executable, "python", "-I", "-c", script, cwd=top,
                                env=repo.uv_env())
            else:
                package = json.dumps((top / "src" if cfg.get("repo") == "forge-source"
                                      else Path(__file__).resolve().parents[2]).as_posix())
                done = repo.run(sys.executable, "-c",
                                f"import sys; sys.path.insert(0, {package}); {script}", cwd=top)
            done.check_returncode()
            changed = [path for path in synced_changes(top) if path in generated]
            if changed:
                repo.git("add", "-A", "--", *changed, cwd=top)
            repo.git("commit", "-q", "--no-edit", cwd=top)
            return
    except Exception as error:
        repo.git("merge", "--abort", cwd=top)
        repo.refuse(REFUSALS["merge_failed"], default=default, branch=branch,
                    problem=(getattr(error, "stderr", "") or str(error)).strip(), item=item)
    repo.git("merge", "--abort", cwd=top)
    repo.refuse(REFUSALS["conflict"], default=default, branch=branch, files=", ".join(files),
                path=top, item=item)


def _synced(top: Path, item: str, changed_files: list[str]) -> None:
    """An upgrade is ready only once forge sync, run by the Forge it pins on a copy of the commit
    close pushes, changes and deletes nothing."""
    toml = story.show(top, "HEAD", "forge.toml") or ""
    pinned = repo._pin(toml)  # pyright: ignore[reportPrivateUsage] -- reads pinned version from forge.toml
    if pinned == (release := repo._pin(story.show(top, f"origin/{repo.default_branch(top)}", "forge.toml") or "")):  # pyright: ignore[reportPrivateUsage] -- reads pinned version from forge.toml
        return sync.check_guides(top, changed_files)
    kind = "task" if "/" in item else "fix"
    if (behind := repo._older(pinned, release)) or pinned != __version__:  # pyright: ignore[reportPrivateUsage] -- compares pinned release versions
        repo.refuse(("This {kind} pins Forge {pinned}, but the default branch pins Forge {release}.", "forge work {item} to merge the default branch, then forge close {item}") if behind else REFUSALS["unsynced_forge"], kind=kind, pinned=f"v{pinned}", package_version=pinned,
                    installed=f"v{__version__}", item=item, release=f"v{release}")
    # forge sync refuses a detached HEAD, so the throwaway checkout gets a throwaway branch.
    check, branch = Path(tempfile.mkdtemp()) / "sync", f"forge-synced-{os.getpid()}"
    repo.git("worktree", "add", "-q", "-b", branch, str(check), "HEAD", cwd=top)
    try:
        cfg = repo.config(check)
        is_source = cfg.get("repo") == "forge-source"
        if is_source:
            script = ("from forge import repo, sync; top = repo.root(); "
                      "sync.write(top, repo.config(top)); "
                      "sync.write_file(top, 'docs/commands.md', sync.command_page())")
            repo.run(sys.executable, "-B", "-c",
                     f"import sys; sys.path.insert(0, {json.dumps((check / 'src').as_posix())}); {script}",
                     cwd=check).check_returncode()
        else:
            sync.write(check, cfg)
        stale = synced_changes(check)
    finally:
        repo.git("worktree", "remove", "-f", str(check), cwd=top)
        repo.git("branch", "-D", branch, cwd=top)
    if stale:
        repo.refuse(REFUSALS["unsynced"], kind=kind, files=", ".join(stale),
                    verb="aren't" if len(stale) > 1 else "isn't",
                    sync_cmd="uv run --frozen forge sync" if is_source else "forge sync",
                    path=top, item=item)


generated_fix_proof = sync.generated_fix_proof


synced_changes = sync.synced_changes


def _save(top: Path, item: str, state: dict[str, Any], message: str, *paths: str) -> None:
    repo.write_state(item, state, top)
    repo.commit_state(message, repo.state_path(item), *paths, top=top)


def _draft(top: Path, *args: str, item: str) -> str:
    """A gh call that makes the pull request a draft. Where the repo allows no drafts (a private
    repo on GitHub's free plan) it says so and returns ""; any other refusal still fails."""
    try:
        return _gh(top, *args, item=item)
    except subprocess.CalledProcessError as error:
        if "draft pull requests are not supported" not in error.stderr.lower():
            raise
    print("This repo doesn't allow draft pull requests, so the pull request is ready for review; "
          "forge-pr-check still blocks its merge.")
    return ""


_pull_request = owner_choices._pull_request


_refresh_record = owner_choices._refresh_record


def _opened_in(url: str) -> dict[str, str]:
    """The repository gh opened the pull request in, which Forge does not choose."""
    found = re.fullmatch(r"https://[^/\s]+/([^/\s]+/[^/\s]+)/pull/\d+", url.strip())
    return {"repo": found[1]} if found else {}


def _publish(top: Path, item: str, state: dict[str, Any], branch: str, default: str,
             pr: dict[str, Any] | None, result: dict[str, Any],
             evidence: tuple[str, str], *, ready: dict[str, Any] | None = None,
             lead: str = "", verification: str = "Checks: waiting.") -> dict[str, Any]:
    """Open the pull request, or refresh its contract and Forge's block. While the review is
    blocked or the local tests failed, the pull request is a draft."""
    check, proof = evidence
    published = (pr or {}).get("body") or ""
    rebuilding = not time_records.from_body(published)
    rebuilt = None
    if rebuilding:
        from forge.workflows import backfill
        head = repo.git("rev-parse", "HEAD", cwd=top)
        def reconstruct():
            try:
                rebuilt = backfill.rebuild(top, {**(pr or {}), "headRefName": branch}, pushed_head=head)
                return rebuilt[2] if rebuilt else None
            except (repo.Refused, subprocess.CalledProcessError, OSError, ValueError, KeyError, TypeError):
                backfill.failed(top)
                return None
        rebuilt = repo.command_fact(("first publish history", branch, head), top, reconstruct)
        if rebuilt:
            published = backfill.seed(published, rebuilt)
    history = time_records.how_it_went(top, item, state, published, ready=ready)
    if rebuilding and rebuilt is None:
        # Keep rendered local observations, but no record that would retire the missing-history retry.
        history = re.sub(r"\n<!-- forge:time-record \{.*?\} -->", "", history, flags=re.S)
    title, why, summary = _title(top, item, state)
    if not lead:
        lead = pr_block.opening(top, item, f"origin/{default}", repo.resolve_commit(top, "HEAD"), summary)
    block = pr_block.render(result, lead, verification, f"Why: {why}\nDone when: {summary}",
                            "\n\n".join(part for part in (history, proof, check) if part))
    draft = pr is None or result["status"] == "blocked" or bool(state.get("tests"))
    # The body goes through a file under .git/forge/: in argv it meets length limits, and a
    # multi-line argument can't pass through a Windows .cmd shim.
    body_file = repo.forge_dir(top) / f"pr-body-{item.replace('/', '-')}.md"
    if pr is None:
        notes = f"\n\n{state['notes']}" if state.get("notes") else ""
        body_file.write_bytes(_bounded_body(f"{block}{notes}\n").encode("utf-8"))
        create = ("--base", default, "--head", branch, "--title", title, "--body-file",
                  str(body_file))
        if "/" in item:
            task.require_active(item, top)
        url = _draft(top, "pr", "create", "--draft", *create, item=item) if draft else ""
        is_draft = bool(url)
        url = url or _gh(top, "pr", "create", *create, item=item)
        print(f"Opened the pull request: {url.strip()}")
        number = int(url.strip().rsplit("/", 1)[1])
        repo.record_event(top, item, "pull request published", number=number, **_opened_in(url))
        # Share the publication event, which did not exist when the initial body was rendered.
        return _publish(top, item, state, branch, default,
                        {"number": number, "state": "OPEN",
                         "body": body_file.read_text(encoding="utf-8"), "isDraft": is_draft},
                        result, evidence, ready=ready, lead=lead, verification=verification)
    if not any(event.get("item") == item and event.get("event") == "pull request published"
               and event.get("number") == pr["number"] for event in time_records.read(top, "events")):
        repo.record_event(top, item, "pull request published", number=pr["number"],
                          **_opened_in(pr.get("url") or ""))
    if draft and not pr.get("isDraft"):
        _draft(top, "pr", "ready", str(pr["number"]), "--undo", item=item)
    body = pr.get("body") or ""
    new = _bounded_body(pr_block.replace(body, block))
    if new != body:
        body_file.write_bytes(new.encode("utf-8"))
        _gh(top, "pr", "edit", str(pr["number"]), "--body-file", str(body_file), item=item)
        print("Updated the pull request's review block.")
    return {**pr, "body": new}


def _title(top: Path, item: str, state: dict[str, Any]) -> tuple[str, str, str]:
    """A short title and the why and done-when lines for a new pull request."""
    if "/" in item:
        _, doc, row = review.task(top, item)
        story_title = re.search(r"^# (.+)$", (top / "plans" / f"{item.split('/')[0]}.md").read_text(encoding="utf-8"), re.M)
        title = f"{story_title[1]}: {row.get('name', '')}" if story_title else row.get("name", "")
        why, summary = doc.get("Why", ""), row.get("what it delivers", "")
    else:
        why, summary = state.get("why", ""), state.get("done_when", "")
        # The first sentence: it ends at . ! or ? (and any closing quote or bracket) before a
        # space or the end, never in v1.2.10. The closing quote or bracket stays.
        first = re.split(r"[.!?]([\"')\]]?)(?=\s|$)", why, maxsplit=1)
        title = " ".join("".join(first[:2]).split())
        if len(title) > 70:  # a title the owner reads at a glance; no space: a hard cut
            title = title[:title.rfind(" ", 0, 71) if " " in title[:71] else 70].rstrip(",;:.!?")
    return " ".join(title.split()) or item, " ".join(why.split()), " ".join(summary.split())


def _attach(top: Path, item: str, branch: str) -> None:
    """Link the pull request in the item's recorded Codex chat; a failure never stops the close."""
    if (repo.read_state(item, top) or {}).get("worker") == "claude":
        return
    try:
        if codex.record(top, item).get("conversation") and not codex.attach(top, item, json.loads(
                _gh(top, "pr", "view", branch, "--json", "number,url,headRefName"))):
            raise RuntimeError(f"see {repo.work_log(top, item)}")
    except Exception as error:
        print(f"Could not link the pull request in its Codex chat "
              f"({(getattr(error, 'stderr', '') or str(error)).strip()}). The next forge close tries again.")


def _merged(top: Path, item: str, *, default: str = "") -> int:
    """A merged task needs no outcome step when its merge already recorded completion."""
    if default:
        print(f"{item} is already merged on {default}.")
    else:
        print(f"The pull request for {item} is merged.")
    key, _, name = item.partition("/")
    if name:
        if story.completed(top, key, story.landed_ref(top)).get("status") == "done":
            print("Next: forge next")
            return 0
        tasks = review.rows(review.task(top, item)[1].get("Tasks", ""))
        # ponytail: the newest 1,000 merged pull requests; search by branch when a repo has more.
        merged = {pr.get("headRefName") for pr in json.loads(_gh(
            top, "pr", "list", "--state", "merged", "--limit", "1000", "--json", "headRefName"))}
        if all(f"task/{key}-{row.get('id', '').strip('`')}" in merged for row in tasks):
            print(f'Every part of {key} is merged.\nNext: forge story done {key} "<outcome>"')
    return 0


COMMANDS = [{
    "words": "close", "run": "close", "changes_state": True,
    "help": "Close a task or fix by the close rule",
    "args": [(('--show',), {"action": "store_true"}), (('--no-review',), {"action": "store_true"}), (('--by',), {"metavar": "NAME"}),
             (('item',), {}), (('--dismiss',), {"type": int, "action": "append", "metavar": "N"}),
             (('--because',), {"action": "append", "metavar": "FILE:LINE_REASON"}),
             (('--resolve',), {"choices": ["more", "narrow", "split", "accept", "switch", "same"]}),
             (('--tool',), {"choices": ["claude", "codex", "antigravity"], "metavar": "FAMILY",
                            "help": "With --resolve switch, choose claude, codex, or antigravity"}),
             (('--reviewer',), {"choices": ["claude", "codex", "antigravity"], "metavar": "FAMILY",
                                "help": "Choose an installed reviewer (claude, codex, or antigravity) who did not "
                                        "build any round. The choice lasts until you choose another."}),
             (('--reason',), {"help": "The person's reason for a skip or choice after a review loop stop"})],
    "position": 150,
    "listing": "| `forge close <item>` | Closes a task or fix; `--reviewer <family>` saves an eligible reviewer for the item; `--show` prints the latest saved review in full, with each finding's open, dismissed or follow-up state, and runs no tests or review; `--no-review --by \"<name>\" --reason \"<why>\"` skips only the model review when a person asks, unless an earlier review blocked the item; fixes get one full review; story parts use task_review_rounds, two by default; ordinary findings become named follow-ups at the limit; an open P0 or required finding after two reviews (two blocked reviews for a fix) waits for `--resolve more`, `split` or `accept` with `--reason \"<human's choice>\"`; use `--resolve switch --tool <family>` with `--reason` to choose a builder for a stuck item; docs-only changes skip local and generated CI tests, and the required tests check passes with a docs-only note |",
}]
