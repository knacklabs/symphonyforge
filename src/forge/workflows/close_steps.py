"""Cohesive close phases extracted from forge.workflows.close._close."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from collections.abc import Callable

from forge.state import score
from forge.workflows import ask_tool, autoreview, dependency_time, init, owner_choices, pr_block, proof as done_when_proof, read_notes, review, review_cause, review_records, review_skip, spotted, task, time_records
from forge.workflows import checks, merge_review, repo_runtime as repo
from forge.workflows.close_remote import blocked_in_ci, gh as _gh, push_ready as _push_ready
from forge.workflows.refusals import CLOSE as REFUSALS

SWITCH_WORKER = {"claude": "codex", "codex": "claude", "antigravity": "claude"}


def apply_owner_resolve(
    args: argparse.Namespace,
    top: Path,
    item: str,
    state: dict[str, Any],
    finish: Callable[..., None],
    *,
    continued: bool,
    title_fn: Callable[..., tuple[str, str, str]],
    start_follow_up: Callable[..., str],
    known_fn: Callable[..., list[Any]],
    save_fn: Callable[..., None],
    refresh_record_fn: Callable[..., None],
) -> tuple[int | None, dict[str, Any]]:
    """Apply an owner --resolve decision on a stopped item; return (exit_code_or_none, state)."""
    from forge.workflows import item_status

    choice, reason = getattr(args, "resolve", None), getattr(args, "reason", None)
    if choice and not state.get("stop") and (branch := state.get("branch")):
        if (not repo.git("status", "--porcelain", cwd=top)
                and repo.run("git", "fetch", "-q", "origin",
                             f"+refs/heads/{branch}:refs/remotes/origin/{branch}", cwd=top).returncode == 0
                and repo.run("git", "merge-base", "--is-ancestor", "HEAD", f"origin/{branch}", cwd=top).returncode == 0
                and repo.run("git", "merge", "--ff-only", "-q", f"origin/{branch}", cwd=top).returncode == 0):
            state = repo.read_state(item, top) or state
    stuck = "question" in (state.get("stop") or {})
    if (not choice or not reason or not reason.strip() or
            not state.get("stop") or (state["stop"].get("choice") and not continued
                                      and state["stop"].get("by") != "default") or
            args.dismiss or args.because or choice == "split" and owner_choices.split_fix(state) or
            (choice in ("accept", "more") if stuck else choice in ("switch", "same", "narrow"))):
        repo.refuse(item_status.resolve_refusal(item, state, top, stuck, choice),
                    item=item, choices=owner_choices.review_choices(state, stuck=stuck))
    plan_updated = False
    if not continued:
        _ = title_fn
        if stuck:
            first_line = str((state["stop"].get("question") or "")).splitlines()[0] if state["stop"].get("question") else ""
            resolve_title = (first_line.split(" is stuck.", 1)[0].strip() if " is stuck." in first_line
                             else review_records.stop_name(top, item, state))
        else:
            resolve_title = review_records.stop_name(top, item, state)
        resolve_token = ask_tool.verify_resolve(
            top, item, choice, kind="stuck" if stuck else "review", stop_at=state["stop"].get("at"),
            can_split=not owner_choices.split_fix(state), stop_tool=state["stop"].get("tool", ""),
            tool=getattr(args, "tool", "") or "", title=resolve_title)
        follow_up_task = ""
        if choice in ("narrow", "split") and "/" in item:
            result = state.get("review") or {}
            head = repo.resolve_commit(top, "HEAD")
            base = repo.resolve_commit(top, f"origin/{repo.default_branch(top)}")
            reviewed = result.get("branch_diff") == review.fingerprint(
                head, item, top, state, base, branch_diff=True)
            plan_updated, follow_up_task = task.apply_review_choice(top, item, choice, reason.strip())
            # The owner's plan update does not require another code review. Keep any
            # earlier unreviewed work or product edits merged from the story stale.
            if reviewed and not repo.git("diff", "--name-only", head, "HEAD", "--", ".",
                                         *[f":(exclude){path}" for path in review.BOOKKEEPING],
                                         cwd=top):
                review_cause.refresh_review(result, "HEAD", item, top, state, base)
        if choice == "switch":  # the next forge work runs this item on the other tool
            state["tool"] = getattr(args, "tool", None) or SWITCH_WORKER.get(state["stop"]["tool"], "claude")
        resolved = None
        if choice == "split" and (findings := score.open_findings(state.get("review") or {})):
            split_findings = [finding for finding in findings
                              if finding.get("follow_up") != score.ROUND_LIMIT_FOLLOW_UP]
            if "/" in item:
                if follow_up_task:
                    state["stop"]["follow_up_task"] = follow_up_task
                for finding in split_findings:
                    finding.pop("required_done_when", None)
                    finding["follow_up"] = (f"Split into follow-up task {follow_up_task}"
                                            if follow_up_task else "Split into the follow-up task")
            elif split_findings:
                details = "; ".join(f"{f['title']} ({f['file']}:{f['line']})" for f in split_findings)
                follow_up = start_follow_up(top, state, f"Review findings split from {item}: {details}",
                                            f"A review no longer finds: {details}")
                state["stop"]["fixes"] = [follow_up]
                for finding in split_findings:
                    finding.pop("required_done_when", None)
                    finding["follow_up"] = f"Split into follow-up fix {follow_up}"
            resolved = state["review"]
        if choice == "accept":
            resolved = result = state["review"]
            # Accept the current branch and plan. Changes after this choice need review.
            review_cause.refresh_review(result, "HEAD", item, top, state, f"origin/{repo.default_branch(top)}")
            dismissed = {d["finding"] for d in result["dismissals"]}
            result["dismissals"].extend(
                {"finding": number, "because": f"Human accepted the remaining finding: {reason}",
                 "accepted": True}
                for number, finding in enumerate(result["findings"], 1)
                if number not in dismissed and not score.pending(finding)
                and finding.get("follow_up") != score.ROUND_LIMIT_FOLLOW_UP)
        if resolved is not None:
            resolved["status"] = "clean"
            score.remember(known_fn(top, item, state, f"origin/{repo.default_branch(top)}", resolved),
                           resolved, sum(step["step"] == "review" for step in state.get("steps", [])), {})
            review.record_event(top, item, resolved, review.blocking(resolved))
        defaulted = state["stop"].get("by") == "default"
        # the next worker round hears the owner's choice, including one reversing the default
        state["stop"].update(by="owner", worker_round=state.get("round"))
        state["stop"].update(choice=choice, reason=reason.strip())
        state["status"] = "waiting for checks" if choice == "accept" else "fixing"
        from forge.workflows import owner_touches
        owner_touches.capture(top, item, state, f"review-choice:{item}:{state['stop'].get('wait_id') or state['stop'].get('at')}")
        save_fn(top, item, state, f"Record the human's review loop choice: {choice}")
        ask_tool.consume_resolve(top, resolve_token)
        if not defaulted:
            repo.record_event(top, item, "owner wait end", wait_id=state["stop"].get("wait_id"))
        if choice != "accept" and checks.push_after_checks(top, repo.current_branch(top), wait=False):
            finish()
            refresh_record_fn(top, item, state)
        if choice == "accept":
            print(f"Recorded the human's choice.\nNext: forge land {item}")
            return 0, state
    if choice in ("switch", "same", "more"):
        print(f"Recorded the human's choice.\nNext: forge work {item}")
        return 0, state
    if choice != "accept":
        print(f"Recorded the human's choice. {choice.capitalize()} the part as agreed.")
        if plan_updated:
            print("The worker gets the updated plan next round.")
        if choice == "split" and state["stop"].get("fixes"):
            print(f"Follow-up fix: {', '.join(state['stop']['fixes'])} owns the split findings.")
        elif choice == "split" and state["stop"].get("follow_up_task"):
            print(f"Follow-up task: {state['stop']['follow_up_task']} owns the split findings.")
        if "/" in item:
            print(f"Next: forge work {item}")
        else:
            print(f'Next: forge fix amend {item} --done "<done when>" --because "<why>"')
        return 0, state
    return None, state


def finish_already_merged(
    top: Path,
    item: str,
    state: dict[str, Any],
    branch: str,
    default: str,
    cfg: dict[str, Any],
    pr: dict[str, Any] | None,
    adopting: bool,
    retried_history: bool,
    finish: Callable[..., None],
    *,
    attach_fn: Callable[..., None],
    refresh_record_fn: Callable[..., None],
    merged_fn: Callable[..., int],
    pass_default: bool = False,
) -> int:
    """Record completion when the item is already merged on GitHub or the default branch."""
    from forge.workflows import backfill

    if adopting:  # forge-pr-check can run now that the default branch has Forge, so require it
        init.protect(top, default, cfg["checks"])
    attach_fn(top, item, branch)
    finish()
    repo.record_event(top, item, "item finished")
    if pr:
        refresh_record_fn(top, item, state, pr)
    if not retried_history and backfill.upgrade_fix(top, item, state):
        backfill.run(top)
    return merged_fn(top, item, default=default) if pass_default else merged_fn(top, item)


def merge_default_or_record_conflict(
    args: argparse.Namespace,
    top: Path,
    item: str,
    state: dict[str, Any],
    branch: str,
    default: str,
    pr: dict[str, Any] | None,
    cfg: dict[str, Any],
    *,
    refreshed: bool,
    finish: Callable[..., None],
    merge_default_fn: Callable[..., None],
    refresh_record_fn: Callable[..., None],
    publish_fn: Callable[..., dict[str, Any]],
) -> None:
    """Merge the default branch into the item branch; record an owner wait if a conflict stops close."""
    try:
        merge_default_fn(top, item, branch, default, pr, cfg, refreshed=refreshed, publish=False)
    except repo.Refused as error:
        from forge.workflows import land_repair

        worker_can_repair = land_repair.can_repair_conflict(top, item, default, error, args)
        if error.entry in (REFUSALS["conflict"], REFUSALS["replay_conflict"]) and not worker_can_repair:
            if not time_records.pending_merge_wait(top, item, (pr or {}).get("body") or "", reason="merge conflict"):
                repo.record_event(top, item, "owner wait start", reason="merge conflict")
            if blocked_in_ci(top, state):
                raise
            checks.push_after_checks(top, branch)
            finish("failed")
            if pr:  # keep its review block; only the shared time record changes
                refresh_record_fn(top, item, state, pr)
            else:
                publish_fn(top, item, state, branch, default, pr,
                           {"status": "reviewing", "findings": [], "dismissals": []}, ("", ""))
        raise


def check_switch_and_fixtures(top: Path, item: str, default: str, switch: bool) -> int | None:
    """Verify forge merge enable changes only merge = agent, and forbid binary test fixtures."""
    if switch:
        base = repo.git("merge-base", "HEAD", f"origin/{default}", cwd=top)
        files = set(repo.git("diff", "--name-only", "--no-renames", f"origin/{default}...HEAD",
                             cwd=top).splitlines())
        if (files - {"forge.toml", repo.state_path(item)} or
                repo.git("diff", "--summary", f"origin/{default}...HEAD", "--", "forge.toml", cwd=top)):
            repo.refuse(REFUSALS["merge_switch"], item=item)
        settings = tomllib.loads(repo.git("show", "HEAD:forge.toml", cwd=top))
        original = tomllib.loads(repo.git("show", f"{base}:forge.toml", cwd=top))
        if (settings.pop("merge", None) != "agent" or
                settings != {key: value for key, value in original.items() if key != "merge"}):
            repo.refuse(REFUSALS["merge_switch"], item=item)
    for record in repo.git("diff", "--numstat", "-z", "--no-renames", "--diff-filter=A",
                           f"origin/{default}...HEAD", "--", "tests/", cwd=top).split("\0"):
        added, _, rest = record.partition("\t")
        _, _, path = rest.partition("\t")
        if added == "-" and path:
            print(f"Test fixture {path} is binary; replace it with plain text files.",
                  file=sys.stderr)
            return 1
    return None


def evaluate_review_freshness(
    top: Path,
    item: str,
    state: dict[str, Any],
    cfg: dict[str, Any],
    *,
    default: str,
    head: str,
    base: str,
    ancestor: str,
    files: list[str],
    review_ref: str,
    previous: dict[str, Any],
    legacy_diff: str | None,
    stacked_on: str,
    choice: str | None,
    switch: bool,
    skip: Any,
    repairs: bool,
    local_tests: bool,
    pr: dict[str, Any] | None,
) -> dict[str, Any]:
    """Classify changed files, check empty-branch/fix rules, and decide if the saved review is fresh."""
    light = review.blocking_level(top, item, state, review_ref) == "P0"
    result = previous
    classified = review.bound_review(top, item, state, result)
    changed = review.fingerprint(head, item, top, state, base)
    branch_diff = review.fingerprint(head, item, top, state, base, branch_diff=True)
    if all(path.startswith(review.BOOKKEEPING) for path in files if path):
        scope = (review.cells(review.task(top, item, head)[2].get("scope", "")) if "/" in item
                 else state.get("scope", []))
        if any(not path.startswith((*review.BOOKKEEPING, "docs/")) and
               not path.lower().endswith(".md") for path in scope):
            detail = " The worktree has uncommitted changes." if done_when_proof.uncommitted(top) else ""
            repo.refuse(REFUSALS["empty_branch"], detail=detail, item=item)
    decisions = review.owner_decisions(top, ancestor, files, state)
    task.require_fix_changes(item, state, top, files, decisions)
    records_only = not decisions and all(
        path.startswith(review.BOOKKEEPING) or repo.SIGNOFF.fullmatch(path) for path in files if path)
    if records_only:
        print("nothing to review: only Forge's records changed", flush=True)
    replayed = bool(stacked_on and previous.get("commit") and repo.run(
        "git", "merge-base", "--is-ancestor", previous["commit"], "HEAD", cwd=top).returncode)
    fresh = (not replayed and (choice == "accept" or merge_review.covers(
        top, item, state, review_ref, result)) or
             (not replayed or not review.blocking(result)) and result.get("branch_diff", legacy_diff) == branch_diff)
    docs_check = (review_skip.docs_only(top, item, state, cfg, base, head, previous, live_plan=True,
                                        baseline=ancestor, changed_files=files)
                  if not (switch or records_only or skip) else review_skip.DocsCheck(False))
    if docs_check.refusal:
        repo.refuse((docs_check.refusal, f"update the release notes, then forge close {item}"))
    if repairs or records_only and review.blocking(result) or decisions and result.get("mechanical"):
        fresh = False
    if mechanical_invalid := bool(result and review_skip.mechanical_problem(top, item, state, cfg, base, head, result, live_plan=True)):
        fresh = False
    if switch:
        fresh = fresh and result.get("mechanical") is True and not review.blocking(result)
    if choice != "accept" and (review.blocking(result) or
                               any(d.get("accepted") for d in result.get("dismissals", []))):
        fresh = fresh and result.get("changed") == changed
    ci_repair = None
    if stale_migration := bool((fresh or not local_tests) and choice != "accept" and autoreview.stale_migration_floor(result, top, f"origin/{default}", head)):
        fresh = False
    elif not (fresh or local_tests or repairs or replayed or switch or skip or records_only):
        fresh = (ci_repair := review.ci_repair_review(top, item, state, base, head, (pr or {}).get("body") or "")) is True
    if (not fresh and result and not review.blocking(result) and not result.get("skipped")
            and not (repairs or replayed or switch or skip or records_only
                     or stale_migration or mechanical_invalid
                     or (decisions and result.get("mechanical")))
            and (prev_commit := str(result.get("commit", "")))
            and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", prev_commit)
            and repo.run("git", "merge-base", "--is-ancestor", prev_commit, head, cwd=top).returncode == 0
            and repo.run("git", "diff", "--quiet", prev_commit, head, "--", ".",
                         ":(exclude).factory/", ":(exclude)plans/spotted/", cwd=top).returncode == 0
            and review.commit_paragraph(top, ancestor, "Functional check:", prev_commit)
                == review.commit_paragraph(top, ancestor, "Functional check:", head)
            and review.before_coding(top, ancestor, prev_commit)
                == review.before_coding(top, ancestor, head)
            and result.get("branch_diff", legacy_diff)
                == review.fingerprint(prev_commit, item, top, state, base, branch_diff=True)
            and done_when_proof.proof_only_reuse(
                review.commit_paragraph(top, ancestor, "Proof list:", prev_commit),
                review.commit_paragraph(top, ancestor, "Proof list:", head),
                is_fix="/" not in item)):
        fresh = True
    test_only_baseline, test_only_base, test_only_paths = (
        review.test_only_repair_base(
            top, item, state, base, head, previous, review_ref=review_ref,
            current_inputs=(review_cause.review_inputs(head, item, top, state, base)
                            if isinstance(previous.get("review_inputs"), dict) else None),
        )
        if not (fresh or repairs or replayed or switch or skip or records_only
                or stale_migration or mechanical_invalid or decisions or ci_repair is False)
        else ("", "", frozenset())
    )
    full_branch_review = (
        not fresh and not test_only_paths
        and not (replayed or repairs or switch or skip or records_only)
        and review.is_clean_or_scoped_test_previous(previous)
        and (bool(previous.get("test_only_baseline"))
             or review.has_mixed_test_and_prod_change(top, previous, head, state))
    )
    refreshed = classified or fresh and (result.get("changed") != changed or
                                         result.get("branch_diff") != branch_diff)
    if fresh:
        result.update(changed=changed, branch_diff=branch_diff)
        if (not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", str(result.get("commit", ""))) or
                repo.run("git", "merge-base", "--is-ancestor", result["commit"],
                         "HEAD", cwd=top).returncode != 0):
            result["commit"] = repo.git("rev-parse", "HEAD", cwd=top)
            refreshed = True
        if refreshed:
            result["review_inputs"] = review_cause.review_inputs(head, item, top, state, base)
    return {
        "light": light, "result": result, "changed": changed, "branch_diff": branch_diff,
        "decisions": decisions, "records_only": records_only, "replayed": replayed,
        "fresh": fresh, "docs_check": docs_check, "mechanical_invalid": mechanical_invalid,
        "stale_migration": stale_migration, "ci_repair": ci_repair, "refreshed": refreshed,
        "test_only_baseline": test_only_baseline, "test_only_base": test_only_base,
        "test_only_paths": test_only_paths, "full_branch_review": full_branch_review,
    }


def persist_and_push_review(
    args: argparse.Namespace,
    top: Path,
    item: str,
    state: dict[str, Any],
    cfg: dict[str, Any],
    *,
    branch: str,
    default: str,
    pr_target: str,
    pr: dict[str, Any] | None,
    head: str,
    review_ref: str,
    previous: dict[str, Any],
    result: dict[str, Any],
    dismissals: list[tuple[int, str]],
    requested: list[Any],
    evidence: tuple[str, str],
    lead: str,
    fresh: bool,
    refreshed: bool,
    released: Any,
    records_only: bool,
    switch: bool,
    replayed: bool,
    local_tests: bool,
    failed: int,
    tested: str,
    command: str,
    screen_run: Any,
    deferred: Any,
    areas: dict[tuple[str, str], str],
    stacked_on: str,
    stacked_waiting: bool,
    finish: Callable[..., None],
    known_fn: Callable[..., list[Any]],
    save_fn: Callable[..., None],
    publish_fn: Callable[..., dict[str, Any]],
    attach_fn: Callable[..., None],
) -> tuple[dict[str, Any] | None, str, str, str, list[tuple[int, dict[str, Any]]], dict[str, Any] | None, int]:
    """Record review findings, save state, push the reviewed commit, and update the PR."""
    refreshed = review.number_findings(top, item, result, previous) or refreshed
    recorded = review.record_dismissals(result, requested)
    refreshed = review.declines(top, review_ref, result) or refreshed
    round_number = sum(step["step"] == "review" for step in state.get("steps", []))
    serious, stopped, limited = owner_choices.review_limit(top, item, state, result, cfg, review_ref, round_number, fresh=fresh)
    refreshed = refreshed or limited
    if deferred is not None or (fresh and (dismissals or refreshed)):
        review.record_event(top, item, result, serious, deferred=deferred)
    if not fresh or dismissals or refreshed:
        score.remember(known_fn(top, item, state, review_ref, previous), result, round_number,
                       {} if fresh else areas,
                       repaired=previous if not (fresh or records_only or switch or replayed) else None)
    noted = (spotted.own_path(item),) if not switch and spotted.record(
        top, item, state, review_ref, result) else ()
    if not fresh or dismissals or refreshed or stopped:
        result["status"] = "blocked" if serious else "clean"
        state.update(review=result, status="hotspot" if stopped else
                     "fixing" if serious or failed else "waiting for checks")
        message = f"Review of {item}: {result['status']}"
        if stopped:
            message += "; Forge stopped at the round limit with open findings"
        save_fn(top, item, state, message, *noted)
        for number, title in recorded.items():
            print(f"Dismissal recorded for finding {number}. {title}", flush=True)
    elif released or noted or repo.git("diff", "--name-only", "HEAD", "--", repo.state_path(item), cwd=top):
        save_fn(top, item, state, f"Review of {item}: {result['status']}", *noted)
    local = ""
    if local_tests:
        outcome = ("failed" if failed else "skipped" if not command or tested.startswith(
            review.DOCS_ONLY.partition("{command}")[0]) else "passed")
        local = f"Local tests: {outcome}.\n\n"
    ci = "not run" if local_tests else "waiting"
    if local_tests or not serious:
        if screen_run or (not (serious or failed or stacked_waiting) and dependency_time.waiting_to_stack(top, item, f"origin/{default}")):
            _push_ready(top, branch, reviewed=True)
        else:
            checks.push_after_checks(top, branch, reviewed=True, slot=getattr(args, "check_slot", None))
        head = repo.git("rev-parse", "HEAD", cwd=top)
        if (failed and not stopped) or serious:
            finish("failed")
        elif stacked_waiting:
            finish()
            dependency_time.stacked_wait(top, item, stacked_on, state, f"origin/{default}", pr, blocked=True)
        if not serious:
            dependency_time.released(top, item, f"origin/{default}")
        pr = publish_fn(top, item, state, branch, pr_target, pr, result, evidence,
                        lead=lead, verification=local + f"CI: {ci}.")
        attach_fn(top, item, branch)
    return pr, head, local, ci, serious, stopped, round_number


def run_review_and_local_tests(
    args: argparse.Namespace,
    top: Path,
    item: str,
    state: dict[str, Any],
    cfg: dict[str, Any],
    *,
    branch: str,
    pr_target: str,
    pr: dict[str, Any] | None,
    head: str,
    base: str,
    ancestor: str,
    review_ref: str,
    files: list[str],
    previous: dict[str, Any],
    result: dict[str, Any],
    evidence: tuple[str, str],
    lead: str,
    changed: str,
    branch_diff: str,
    fresh: bool,
    local_tests: bool,
    switch: bool,
    records_only: bool,
    skip: Any,
    docs_check: Any,
    replayed: bool,
    repairs: bool,
    stale_migration: bool,
    mechanical_invalid: bool,
    decisions: Any,
    ci_repair: Any,
    light: bool,
    reviewer: str | None,
    merge_reviewer: str | None,
    reason: str | None,
    publish_fn: Callable[..., dict[str, Any]],
    save_fn: Callable[..., None],
    areas_fn: Callable[..., dict[tuple[str, str], str]],
    test_only_baseline: str = "",
    test_only_base: str = "",
    test_only_paths: frozenset[str] = frozenset(),
    full_branch_review: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, tuple[str, str], int, str, str, Any, Any, dict[tuple[str, str], str]]:
    """Run AI/mechanical review and local tests (or local tests alone when review is fresh)."""
    from forge.workflows import fasttest, review_retry, review_screens

    failed, screen_run, deferred = 0, None, None
    command, tested = "", ""
    areas: dict[tuple[str, str], str] = {}
    if not fresh:
        if pending := time_records.pending_merge_wait(top, item, (pr or {}).get("body") or ""):
            repo.record_event(top, item, "owner wait end", wait_id=pending["id"])
        # Read after the merge, which may change the command.
        command = review.close_test(top, base, head=head) if local_tests else ""
        if pr and local_tests:
            pr = publish_fn(top, item, state, branch, pr_target, pr,
                            {"status": "reviewing", "findings": [], "dismissals": []}, evidence,
                            lead=lead, verification="Local tests: running.")
        docs_only = docs_check.eligible
        upgrade_only = not (switch or records_only or skip or docs_only) and review_skip.upgrade_only(
            top, item, cfg, ancestor, head, [p for p in files if p], previous)
        mechanical = bool(switch or records_only or skip or docs_only or upgrade_only)
        cause, after_clean, current_inputs = review_cause.classify(
            top, item, state, base, head, previous, switch=switch, records_only=records_only, skip=skip,
            docs_only=docs_only, upgrade_only=upgrade_only, replayed=replayed, repairs=repairs,
            stale_migration=stale_migration, mechanical_invalid=mechanical_invalid, decisions=decisions, ci_repair=ci_repair)
        cause_fields = {"cause": cause, "after_clean": after_clean, "mechanical": mechanical}
        if not mechanical:
            cfg = review_retry.close_config(top, cfg, state, item, reviewer, skip, merge_reviewer,
                                            check_installed=True, reviewer_reason=reason)
        if not mechanical and review_screens.enabled(top, cfg, head, files):
            _push_ready(top, branch, reviewed=True, for_screens=True)
            if not pr:
                pr = publish_fn(top, item, state, branch, pr_target, pr,
                                {"status": "reviewing", "findings": [], "dismissals": []}, evidence, lead=lead)
            run = checks.wait(top, item, head, ["tests"], branch=branch, tests_pr=pr["number"],
                              progress=getattr(args, "wait_for_progress", False),
                              slot=getattr(args, "check_slot", None))
            screen_run = (pr["number"], head, run)
        print(review_cause.announcement(item, cause, mechanical=mechanical, after_clean=after_clean), flush=True)
        start, clock = repo.now(), time.monotonic()
        outcome, recorded_failure = "failed", False
        selected: dict[str, str] = {}
        test_note = ("Tests are running alongside this review; close waits for "
                     f"both results before continuing. Command: `{command}`." if local_tests else
                     "The required pull request tests passed for this commit." if screen_run else
                     "CI runs the change's related tests on the pull request; "
                     "close waits for them after the review.")
        event_round = None if mechanical else review.round_number(top, item, state)
        # shortcut: an interrupted review waits for tests; add cancellation if immediate interruption is needed.
        with ThreadPoolExecutor(max_workers=1) as pool:
            testing = (pool.submit(fasttest.test_run, top, command, review_ref, always=switch)
                       if local_tests else None)
            try:
                if mechanical:
                    result = review_cause.record_mechanical(
                        top, item, state, changed, branch_diff, current_inputs,
                        docs_only=docs_only, skip=skip, **cause_fields)
                else:
                    # Git retains earlier rounds; replay needs a full review of the integrated change.
                    result = review.run(
                        top, item, state, cfg, review_ref, selected,
                        {} if replayed or ci_repair is False or previous.get("skipped") else previous,
                        light=light, tested=test_note, screen_run=screen_run, cause=cause, after_clean=after_clean,
                        test_only_baseline=test_only_baseline, test_only_base=test_only_base,
                        test_only_paths=test_only_paths, full_branch_review=full_branch_review)
                    result["review_inputs"] = review_cause.review_inputs(
                        result["commit"], item, top, state, base, result.get("blocking_level"), result.get("findings"))
                    recorded_failure = result.pop("event_recorded", False)
                    deferred = None if recorded_failure else (event_round, cause_fields)
                areas = areas_fn(top, result)
                outcome = "failed" if recorded_failure else "blocked" if review.blocking(result) else "clean"
            finally:
                if outcome == "failed" and not recorded_failure:
                    repo.record_event(top, item, "review result", outcome=outcome, findings=None,
                                      review_round=review.round_number(top, item, state), **cause_fields)
                repo.record_timing(top, item, "review", start, clock, outcome, selected, **cause_fields)
                if testing is not None:
                    failed, tested = testing.result()
                    print(tested, flush=True)
                    evidence = (evidence[0], done_when_proof.proof_list(top, review_ref, tested))
                    if failed:
                        state["tests"] = tested
                        if outcome == "failed":
                            state["status"] = "fixing"
                            save_fn(top, item, state, f"Tests of {item} failed")
                    else:
                        state.pop("tests", None)
        repo.add_step(state, "review")
    elif local_tests:
        command = review.close_test(top, review_ref)
        failed, tested = fasttest.test_run(top, command, review_ref, always=switch)
        print(tested, flush=True)
        evidence = (evidence[0], done_when_proof.proof_list(top, review_ref, tested))
        if failed:
            state["tests"] = tested
        else:
            state.pop("tests", None)
        state["status"] = "fixing" if failed or review.blocking(result) else "waiting for checks"
        save_fn(top, item, state, f"Tests of {item}: {'failed' if failed else 'passed'}")
    return result, cfg, pr, evidence, failed, tested, command, screen_run, deferred, areas


def report_review_and_tests(
    top: Path,
    item: str,
    state: dict[str, Any],
    result: dict[str, Any],
    serious: list[tuple[int, dict[str, Any]]],
    stopped: dict[str, Any] | None,
    round_number: int,
    failed: int,
    tested: str,
    command: str,
) -> None:
    """Print review findings, advice and local test failures; refuse if blocked or failed."""
    print(f"Review: {review_skip.label(result)}.", flush=True)
    for number, finding in serious:
        print(f"{review.display_number(result, number)}. {score.severity(finding)}, blocks the merge. {finding['title']} "
              f"({finding['file']}:{finding['line']})\n{finding['body']}\n")
    if pending := pr_block.pending_lines(result["findings"]):
        print("Pending after merge:\n" + "\n".join(pending) + "\n")
    advice = [(n, f) for n, f in enumerate(result["findings"], 1)
              if not score.pending(f) and (not f.get("required_done_when") or score.split(f))
              and not score.holds(f, result.get("blocking_level"))]
    if advice:
        print("Advice that does not block the merge:" if serious else
              "Follow-ups that do not block the merge (recorded in the pull request):")
        for number, finding in advice:
            priority = f"{score.severity(finding)} " if serious else ""
            reason = finding.get("follow_up") or (
                "Rare case outside normal use" if score.RARE.search(finding["body"]) else
                "Light review holds only P0 findings" if result.get("blocking_level") == "P0"
                and score.holds(finding) else "Below the review bar")
            print(f"{review.display_number(result, number)}. {priority}{finding['title']} "
                  f"({finding['file']}:{finding['line']})\n"
                  f"Does not block: {reason.rstrip('.')}.\n{finding['body']}\n")
    if failed:
        important = [line for line in tested.splitlines()
                     if any(mark in line for mark in review.RENDERED)]
        if important:
            print("\n".join(important), flush=True)
        if "Failed tests:\n" in tested:
            print("Failed tests:\n" + tested.rsplit("Failed tests:\n", 1)[-1], flush=True)
        elif not important:
            print("Failed tests:\n" + tested, flush=True)
    if failed and not stopped:
        repo.refuse(REFUSALS["tests_failed"], command=command, item=item)
    if serious:
        if stopped:
            repo.refuse(REFUSALS["hotspot"], item=item, round=round_number,
                        question=review.stop_question(top, item, state),
                        choices=owner_choices.review_choices(state), **stopped)
        repo.refuse(REFUSALS["blocked"], item=item, findings="; ".join(
            f"finding {review.display_number(result, n)} ({f['title'].rstrip('.')})" for n, f in serious))


def finalize_ready(
    args: argparse.Namespace,
    top: Path,
    item: str,
    state: dict[str, Any],
    cfg: dict[str, Any],
    *,
    branch: str,
    default: str,
    pr: dict[str, Any] | None,
    head: str,
    base: str,
    stacked_on: str,
    stacked_waiting: bool,
    result: dict[str, Any],
    evidence: tuple[str, str],
    lead: str,
    local: str,
    ci: str,
    local_tests: bool,
    size_lines: int,
    size_files: int,
    choice: str | None,
    retried_history: bool,
    finish: Callable[..., None],
    pull_request_fn: Callable[..., dict[str, Any] | None],
    merge_default_fn: Callable[..., None],
    publish_fn: Callable[..., dict[str, Any]],
    merger_fn: Callable[..., str],
    ready_items_fn: Callable[..., set[str]],
    close_fn: Callable[..., int],
) -> int:
    """Promote draft PR, restart if default moved during checks, or write ready receipt."""
    from forge.workflows import backfill
    from forge.workflows import pins

    if pr and pr.get("isDraft") and not stacked_waiting:  # a blocked review left it a draft
        if "/" in item:
            task.require_active(item, top)
        _gh(top, "pr", "ready", str(pr["number"]), item=item)
    # Main can move during checks; DRAFT also hides an up-to-date requirement until ready.
    pr = pull_request_fn(top, branch) or pr
    merge_default_fn(top, item, branch, default, pr, cfg, publish=False)
    if repo.git("rev-parse", "HEAD", cwd=top) != head:
        finish()
        publish_fn(top, item, state, branch, default, pr,
                   {"status": "reviewing", "findings": [], "dismissals": []}, ("", ""))
        pins.resume_pin(top, cfg["version"], getattr(args, "land_rounds", None),
                        accepted=choice == "accept", before=getattr(args, "pin_before", None))
        again = argparse.Namespace(**vars(args))
        again.dismiss = again.because = again.resolve = again.reason = again.by = None
        again.tool = None
        again.no_review = False
        return close_fn(again)
    if stacked_waiting:
        finish()
        if not task._merged(f"origin/{default}", stacked_on, top):
            print(f"Reviewed {item}; it is tested and merges after {stacked_on} merges.")
            print("Next: forge next")
            return 0
        again = argparse.Namespace(**vars(args))
        again.dismiss = again.because = again.resolve = again.reason = again.by = None
        again.tool = None
        again.no_review = False
        return close_fn(again)
    if "/" in item:
        task.require_active(item, top)
    merge_mode = merger_fn(top, state)
    path = repo.ready_path(item, top)
    path.parent.mkdir(parents=True, exist_ok=True)
    finish()
    if merge_mode == "human":
        pending = time_records.pending_merge_wait(top, item, (pr or {}).get("body") or "")
        if not pending:
            repo.record_event(top, item, "owner wait start", reason="merge", commit=head)
    ready = {"commit": head, "review": "clean", "size": {"lines": size_lines, "files": size_files},
             **({"skipped": result["skipped"]} if result.get("skipped") else {})}
    if "/" in item and state.get("stacked_on"):
        ready["base"] = base
    publish_fn(top, item, state, branch, default, pr, result, evidence, ready=ready,
               lead=lead, verification=local + f"CI: {ci}.")
    temp = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False)
    try:
        with temp:
            temp.write(json.dumps(ready) + "\n")
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    proof = ("no tests or CI in sample-data mode" if repo.sample_data(top, cfg)
             else "its tests passed on this machine" if local_tests else "green checks")
    if merge_mode == "agent":
        print(f"Ready: {item} has {review_skip.readiness(result)} and {proof}.")
        items = [item, *sorted(ready_items_fn(top, item))]
        print("Next: forge land " + " ".join(items) if len(items) > 1 else f"Next: forge merge {item}")
    else:
        print(f"Ready: {item} has {review_skip.readiness(result)} and {proof}. A human merges its pull request.")
    if not retried_history and backfill.upgrade_fix(top, item, state):
        backfill.run(top)
    return 0
