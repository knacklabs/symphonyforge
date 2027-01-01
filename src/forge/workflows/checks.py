"""Waiting through gh for every check on the pull request's head commit.

Every check on the head must be green, and each check forge.toml names must be there and succeed.
A check forge.toml doesn't name also passes when GitHub skipped it or called it neutral, as
GitHub's own merge box does (a job that runs only on tags is skipped on every pull request). A
named check that hasn't reported, or a GitHub API error, is "not green yet" with the reason.
"""
from __future__ import annotations

import json as json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta as timedelta, timezone
from pathlib import Path
from typing import Any

from forge.adapters.process_control import identity
from forge.git import github
from forge.workflows import checks_status, ci_pools, citime, github_watch, merge_checks, pr_lookup
from forge.workflows import repo_runtime as repo
from forge.workflows.checks_status import (
    PASS as PASS,
    PENDING as PENDING,
    QUEUED as QUEUED,
    RED as RED,
    SKIPPED as SKIPPED,
    _cancel_superseded as _cancel_superseded,
    _matches as _matches,
    _no_start as _no_start,
    _pending as _pending,
    _pool_states as _pool_states,
    _recover as _recover,
    _rerun_cancelled as _rerun_cancelled,
    _retry_failed_review as _retry_failed_review,
    _review_workflow as _review_workflow,
    _seen as _seen,
    _status_runs as _status_runs,
    _tests_timeout as _tests_timeout,
    _tests_workflow as _tests_workflow,
    observe as observe,
    own_runs as own_runs,
    queued_reason as queued_reason,
)
from forge.workflows.merge_checks import (
    _action_job as _action_job,
    _ask as _ask,
    _job_runtime_seconds as _job_runtime_seconds,
    cancelled_at_limit as cancelled_at_limit,
    evidence_pending as evidence_pending,
    matched_timeout_limit as matched_timeout_limit,
    required as required,
    timeout_limit as timeout_limit,
    write as write,
)
from forge.workflows.refusals import CHECKS as REFUSALS

POLL = float(os.environ.get("FORGE_CHECKS_POLL", "60"))
# One CLI process can wait before a push, after it, and again during merge.
_progress_at: float | None = None


@contextmanager
def phase(top: Path, item: str, name: str):
    """A close can reach its decision before it publishes the final history."""
    with ExitStack() as timing:
        result = timing.enter_context(repo.record_run(top, item, "forge", phase=name))
        result["phase"] = name

        def finish(outcome: str = "completed") -> None:
            result["outcome"] = outcome
            timing.close()

        yield finish
        finish()


@contextmanager
def track_close(top: Path, item: str):
    from forge.workflows import stop_records as stops

    with ExitStack() as recovery, stops.track_refusal(top, item, top):
        with phase(top, item, "close") as finish:
            try:
                yield finish
            except repo.Refused as error:
                # The refusal handler fetches failure logs before land resumes.
                if error.entry is REFUSALS["red"]:
                    recovery.enter_context(phase(top, item, "check_recovery"))
                raise


def publish_on_exit(top: Path, item: str, run: Callable[[], int]) -> int:
    """Flush newly saved records when close stops before its normal push."""
    from forge.workflows import runner_claim
    from forge.workflows import plan_records as story
    from forge.workflows import review_records as review
    # Picking up the item already read this command's worktree snapshot.
    trees = story.worktree_entries(top)
    current = next(tree for tree in trees if Path(tree["worktree"]).resolve() == top.resolve())
    before, branch = current["HEAD"], current["branch"].removeprefix("refs/heads/")
    main = repo.forge_dir(top).parent.parent
    flush = True
    try:
        result = run()
        flush = result != 0
        return result
    except runner_claim.ClaimLost:
        flush = False
        raise
    except subprocess.CalledProcessError as error:
        # The push already exhausted its bounded retries; keep the records local.
        command = error.cmd[:2]
        flush = command != ["git", "push"]
        if command in (["git", "add"], ["git", "commit"], ["git", "push"]):
            problem = (error.stderr or str(error)).strip()
            action = "commit the item record" if flush else "push the branch"
            repo.refuse((f"Git could not {action}.\n{problem}", "forge close {item}"), item=item)
        raise
    finally:
        # Windows can keep the folder after Git removes the checkout registration.
        # Ask the surviving main checkout whether this branch still owns that folder.
        if (flush and (attached := repo.git("branch", "--list", branch, "--format=%(worktreepath)", cwd=main))
                and Path(attached).resolve() == top.resolve()):
            saved = repo.git("log", "--format=", "--name-only", f"{before}..HEAD", cwd=top).splitlines()
            remote = repo.run("git", "rev-parse", f"origin/{branch}", cwd=top)
            if (any(path.startswith(review.BOOKKEEPING) or repo.SIGNOFF.fullmatch(path) for path in saved)
                    and remote.stdout.strip() != repo.git("rev-parse", "HEAD", cwd=top)):
                push_ready(top, branch, reviewed=True)


def push_ready(top: Path, branch: str, *, reviewed: bool = False, wait: bool = True,
               for_screens: bool = False) -> bool:
    """Merge rejected remote history; retry other push failures after 1, 2 and 4 seconds."""
    # Close also flushes committed records on early exits, including review refusals.
    from forge.workflows import runner_claim
    from forge.git.item_records import branch_item
    from forge.workflows import slack_post

    item, state = branch_item(branch, top) or (branch, {})
    claim = runner_claim.active_for(branch)
    owner_stop = bool(state.get("stop") and not state["stop"].get("choice"))
    if not for_screens and merge_checks.blocked_in_ci(top, state) and not (claim and owner_stop):
        return False
    tags = repo.git("for-each-ref", "--format=%(refname)", "--merged", branch,
                    "refs/tags/forge-start/", cwd=top).splitlines()
    # Replay and copied plans can detach ownership history from the work branch.
    retained = repo.git("for-each-ref", "--format=%(refname)",
                        f"refs/tags/forge-start/{branch}", f"refs/tags/forge-plan/{branch}",
                        cwd=top).splitlines()
    tags = list(dict.fromkeys(tags + retained))
    if merge_checks.push_replay(top, branch, tags):
        return True
    if claim := runner_claim.active_for(branch):
        return runner_claim.push_branch(top, claim, tags)
    pushed = ""
    for delay in (1, 2, 4, None):
        try:
            pushed = repo.git("push", "--no-progress", "--porcelain", "--atomic", "-u",
                              "origin", branch, *tags, cwd=top)
            break
        except subprocess.CalledProcessError as error:
            output = f"{error.stdout or ''}\n{error.stderr or ''}"
            if re.search(r"\[rejected\].*\((non-fast-forward|fetch first)\)", output):
                if reviewed:
                    repo.refuse(("Remote work arrived after the review.", "forge close {item}"), item=item)
                merge_checks.reconcile(top, branch)
                return push_after_checks(top, branch, wait=wait)
            if delay is None:
                raise
            time.sleep(delay)
    slack_post.announce_if_created(top, branch, pushed)
    return True


def push_after_checks(top: Path, branch: str, *, reviewed: bool = False,
                      slot: Callable[[bool], None] | None = None, wait: bool = True) -> bool:
    """Wait before record pushes, but flush saved records even when the wait stops."""
    from forge.workflows import review_records as review
    item = (review.branch_item(branch, top) or (branch, {}))[0]
    if not wait:
        try:
            idle = after_code_ci(top, item, branch, repo.config(top), wait=False)
        except repo.Refused:
            # Keep the choice local if GitHub cannot confirm the code run is idle.
            return False
        if not idle:
            return False
        return push_ready(top, branch, reviewed=reviewed, wait=False)
    try:
        after_code_ci(top, item, branch, repo.config(top), slot)
    finally:
        push_ready(top, branch, reviewed=reviewed)
    return True


def _notice(message: str) -> None:
    global _progress_at
    now = time.monotonic()
    if _progress_at is None or now - _progress_at >= 300:
        print(message, flush=True)
        _progress_at = now


def wait(top: Path, item: str, sha: str, names: list[str], *, branch: str,
         progress: bool = False, slot: Callable[[bool], None] | None = None,
         command: str = "close", home: Path | None = None,
         tests_pr: int | None = None, pr_number: int | None = None) -> dict[str, Any] | None:
    """Wait for green checks on sha; land renews its deadline on observed check progress."""
    home = home or top  # where the item's own state file lives; top runs the gh and git calls
    worker_round = (repo.read_state(item, home) or {}).get("round", 0)
    shared = required(top, repo.default_branch(top), sha)
    if shared is not None and tests_pr is None:
        names = shared
    start, clock = repo.now(), time.monotonic()
    report_time = False
    failed = False

    # The waiting process: forge land --all leaves out a change only while that process runs.
    with repo.record_run(top, item, "ci", process=identity(os.getpid()), command=command,
                         round=worker_round) as result:
        result.update(outcome="unknown", state="unknown")
        try:
            with github.check_wait(top, slot, poll=POLL, item=item, write_ci_pool=ci_pools._write_ci_pool) as (admit, waiting, report_pools):
                with github_watch.subscribe(top, branch, sha, POLL) as watch:
                    tests_run = _wait(top, item, sha, names, branch, progress, result, waiting, admit,
                                      watch, report_pools=report_pools, retry_review=command == "close",
                                      tests_pr=tests_pr, stop_on_merged=command == "merge",
                                      pr_number=pr_number, allow_record_head=command == "close")
            report_time = not (isinstance(tests_run, dict) and tests_run.get("merged"))
        except repo.Refused as error:
            report_time = error.entry in (REFUSALS["red"], REFUSALS["timeout"])
            failed = report_time
            if error.entry is REFUSALS["red"]:
                result["outcome"] = "failed"
            result["reason"] = str(error).split("\n", 1)[0]
            raise
        except KeyboardInterrupt:
            if result["state"] in ("queued", "running"):
                result["outcome"] = "gave_up_" + result["state"]
            result["reason"] = "Interrupted by Ctrl-C."
            raise
        finally:
            if report_time:
                citime.report(top, branch, current=failed)
            repo.record_event(top, item, "CI result", commit=sha, start=start, **result)
            repo.record_timing(top, item, "CI wait", start, clock, result["outcome"], worker_round=worker_round)
    return tests_run


def let_finish(top: Path, item: str, sha: str, names: list[str], branch: str,
               slot: Callable[[bool], None] | None = None) -> None:
    """Wait while any check on sha, except Forge's own review, is queued or running. Close calls
    this before it pushes a record-only commit: that push cancels the run in progress, so the
    record's own run could not reuse its result. Waiting reuses _seen and the wait's slot idea
    (a running wait lends the land queue place back) and needs no change to the workflow.
    A workflow can be queued before its job checks exist. Inspect the branch's recent
    workflows too, including retries on earlier heads with the same code."""
    with github.check_wait(top, slot, poll=POLL, item=item, write_ci_pool=ci_pools._write_ci_pool) as (admit, waiting, report_pools):
        with github_watch.subscribe(top, branch, sha, POLL, pull=False) as watch:
            _let_finish(top, item, sha, names, branch, waiting, admit, watch=watch, report_pools=report_pools)


def _let_finish(top: Path, item: str, sha: str, names: list[str], branch: str,
                slot: Callable[[bool], None] | None, admit: Callable[[], None],
                *, wait: bool = True, watch: github_watch.Subscription | None = None,
                report_pools: Callable[..., None] | None = None) -> bool:
    explicit = "FORGE_CHECKS_WAIT" in os.environ
    timeout = float(os.environ.get("FORGE_CHECKS_WAIT", "600"))
    deadline = time.monotonic() + timeout
    same_code = {sha: True}
    retry_at = 0.0
    try:
        while True:
            if not retry_at:
                admit()
            retry_at = 0.0
            started = time.monotonic()
            if watch is not None:
                final_read = explicit and timeout > 0 and started >= deadline
                watch.begin_pass(fresh_since=deadline if final_read else None, keep_errors=final_read)
            try:
                seen, _, runs, statuses = _seen(top, item, sha, names, watch=watch)
            except github_watch.ReadError as error:
                if not error.retry_at or time.monotonic() >= deadline:
                    _watch_refusal(item, error)
                retry_at = error.retry_at
                _rate_notice(retry_at)
                watch.pause(deadline, retry_at=retry_at)
                continue
            # This head predates the review record. Its review cannot be green yet.
            seen = [(name, PASS if name in ("forge-pr-check", "Review pull request") else state)
                    for name, state in seen]
            failed = False
            if wait:
                try:
                    if _recover(top, item, sha, names, runs, seen) and watch is not None:
                        watch.revalidate(active=True)
                    _pending(item, [name for name in names if name != "forge-pr-check"], seen)
                except repo.Refused as error:
                    if error.entry not in (REFUSALS["red"], REFUSALS["timeout"]):
                        raise
                    failed = True  # Still let an earlier same-code retry finish before publishing.
            states = [] if failed else [state for _, state in seen]
            # Active jobs already keep the wait open. Recovery also reads their workflow;
            # another read here can get ahead of its still-stale aggregate check.
            workflows = []
            if not any(state in (PENDING, QUEUED) for state in states):
                recent = _ask(top, item, ".workflow_runs",
                         "repos/{owner}/{repo}/actions/runs", "--method", "GET",
                         "--raw-field", "per_page=30", "--raw-field", f"branch={branch}", paginate=False)
                for run in recent:
                    if run.get("event") == "pull_request_target":
                        continue
                    head = run.get("head_sha", sha)
                    if head == sha and failed:
                        continue  # This run reported red; only earlier retries can hold the records.
                    if head != sha and run.get("status") == "completed":
                        continue
                    if head not in same_code:
                        # Record pushes cancel the whole PR's workflow, including retries
                        # on an earlier head. Compare code once per immutable commit.
                        same_code[head] = repo.run(
                            "git", "diff", "--quiet", sha, head, "--", ".",
                            ":(exclude).factory/", ":(exclude)plans/spotted/", cwd=top).returncode == 0
                    if same_code[head]:
                        workflows.append(run)
            states.extend(QUEUED if run.get("status") == "queued" else PENDING
                          for run in workflows if run.get("status") != "completed")
            active = any(state in (PENDING, QUEUED) for state in states)
            # Missing checks belong to the final gate after push. Only existing
            # queued or running CI can be cancelled by publishing these records.
            if not wait or not active:
                return not active
            now = time.monotonic()
            if explicit and timeout > 0 and QUEUED in states:
                deadline = now + timeout
            left = float("inf") if active and not explicit else deadline - now
            if left <= 0 and started >= deadline:
                repo.refuse(REFUSALS["not_green"], item=item,
                            reason=f"GitHub has shown no check progress for {timeout / 60:g} minutes: "
                            "the code's checks are still queued or running")
            _notice("Waiting: the code's checks are still queued or running.")
            queued_pools, running_pools, unknown_queued = _pool_states(
                top, item, runs, statuses, workflows=workflows)
            if report_pools is not None:
                report_pools(queued_pools, running_pools, unknown_queued, active=True)
            if slot is not None:
                slot(True)
            watch.pause(now + left)
    finally:
        if slot is not None:
            slot(False)


def after_code_ci(top: Path, item: str, branch: str, cfg: dict[str, Any],
                  slot: Callable[[bool], None] | None = None, *, wait: bool = True) -> bool:
    """Let the code's CI run end before close pushes only Forge's records on top of it."""
    # Three dots: a replayed branch, whose remote head is no ancestor, shows its code and is skipped.
    # A branch with no remote head yet makes the diff fail, so nothing is running to wait for.
    changed = repo.run("git", "diff", "--name-only", "-z", "--no-renames", f"origin/{branch}...HEAD", cwd=top)
    paths = changed.stdout.split("\0")
    if (changed.returncode
            or any(path and not path.startswith((".factory/", "plans/spotted/"))
                   for path in paths)):
        return True
    remote, head = repo.git("rev-parse", f"origin/{branch}", "HEAD", cwd=top).splitlines()
    if remote == head or pr_lookup.branch_pr(top, {"branch": branch}) is None:
        return True
    if not wait:
        return _let_finish(top, item, remote, cfg["checks"], branch, None, lambda: None, wait=False)
    let_finish(top, item, remote, cfg["checks"], branch, slot)
    return True


def _pr_merged(top: Path, pr_number: int | None) -> bool:
    """Check pull request state by number so deleted branches still report MERGED."""
    if pr_number is None:
        return False
    done = repo.run("gh", "pr", "view", str(pr_number), "--json", "state", "--jq", ".state",
                    cwd=top, retry_github=False)
    return done.returncode == 0 and done.stdout.strip() == "MERGED"


def _own_record_head(top: Path, sha: str, new_head: str) -> bool:
    """True when new_head only adds Forge bookkeeping commits on this checkout's branch above sha."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", new_head):
        return False
    if (repo.run("git", "cat-file", "-e", f"{new_head}^{{commit}}", cwd=top).returncode != 0
            or repo.run("git", "merge-base", "--is-ancestor", sha, new_head, cwd=top).returncode != 0
            or repo.run("git", "merge-base", "--is-ancestor", new_head, "HEAD", cwd=top).returncode != 0):
        return False
    changed = repo.run("git", "diff", "--name-only", "-z", "--no-renames", sha, new_head, cwd=top)
    if changed.returncode != 0:
        return False
    paths = [path for path in changed.stdout.split("\0") if path]
    if not paths or not all(path.startswith((".factory/", "plans/spotted/")) for path in paths):
        return False
    log = repo.run("git", "rev-list", "--parents", f"{sha}..{new_head}", cwd=top)
    if log.returncode != 0:
        return False
    return all(len(line.split()) == 2 for line in log.stdout.splitlines() if line)


def _wait(top: Path, item: str, sha: str, names: list[str], branch: str, progress: bool,
          result: dict[str, Any], waiting: Callable[[bool], None], admit: Callable[[], None],
          watch: github_watch.Subscription, *, report_pools: Callable[..., None] | None = None,
          retry_review: bool = False, tests_pr: int | None = None,
          stop_on_merged: bool = False, pr_number: int | None = None,
          allow_record_head: bool = False) -> dict[str, Any] | None:
    # ponytail: an env override is the whole wait seam (tests set 0 to look once).
    timeout = float(os.environ.get("FORGE_CHECKS_WAIT", "1800" if progress else "600"))
    deadline = time.monotonic() + timeout
    previous = None
    queued_since = None
    requested: set[int] = set()
    review_retry = None
    retrying = False
    connection_delays = iter((1, 2, 4))
    rate_notice = 0.0
    retry_at = 0.0
    confirm_since = None
    matched_head = False
    while True:
        if not retry_at and confirm_since is None:
            admit()  # Retries and confirmation use the same admission.
        started = time.monotonic()
        final_read = timeout > 0 and started >= deadline
        watch.begin_pass(fresh_since=deadline if final_read else confirm_since, keep_errors=final_read)
        queued = False
        running = False
        queued_pools: set[str] = set()
        running_pools: set[str] = set()
        unknown_queued = False
        retry_at = 0.0
        try:
            try:
                tests_run = (_tests_workflow(top, item, sha, branch, tests_pr, watch)
                             if tests_pr is not None else None)
                seen, snapshot, check_runs, statuses = _seen(
                    top, item, sha, names, tests_run=tests_run, watch=watch)
                pr = watch.pull()
            except github_watch.ReadError as error:
                if error.retry_at:
                    raise
                if stop_on_merged and _pr_merged(top, pr_number):
                    watch.revalidate()
                    result["outcome"] = "merged"
                    return {"merged": True}
                _watch_refusal(item, error)
            pr_head = pr.get("headRefOid")
            own_record = False
            if pr_head == sha:
                matched_head = True
            elif matched_head and pr_head:
                own_record = allow_record_head and _own_record_head(top, sha, pr_head)
                if not own_record:
                    repo.refuse(REFUSALS["head_changed"], item=item)
            if progress and snapshot != previous:
                previous = snapshot
                deadline = time.monotonic() + timeout
            mergeable = pr.get("mergeable") if (pr_head == sha or own_record) else None
            if mergeable == "CONFLICTING":
                repo.refuse(REFUSALS["conflict"], item=item)
            if tests_run is None:
                _cancel_superseded(top, item, check_runs, number=pr.get("number"), branch=branch,
                                   requested=requested)
            if tests_pr is None and not any(name == "forge-pr-check" or name == "Review pull request" and state != SKIPPED
                                            for name, state in seen):  # the pull_request workflow skips its own job of that name
                _no_start(top, item, sha, branch)  # before a red or timed-out test can hide it
            review_state = None
            if review_retry:
                run = _review_workflow(top, item, review_retry)
                if run.get("run_attempt") == 2 and run.get("status") == "completed":
                    review_retry = None
                else:
                    review_state = QUEUED if run.get("status") == "queued" else PENDING
            elif retry_review and tests_pr is None and pr.get("headRefOid") == sha:
                review_retry = _retry_failed_review(top, item, names, seen, statuses)
                if review_retry:
                    review_state = PENDING
            if review_state:
                retrying = True
                watch.revalidate(active=True)
            elif _recover(top, item, sha, names, check_runs, seen, workflow_run=tests_run):
                retrying = True
                watch.revalidate(active=True)  # Read the new attempt instead of cached failures.
            if review_state:
                # A fresh result on the current head can arrive before the old job finishes.
                reason = _pending(item, [], [("forge-pr-check", review_state)])
            else:
                reason = _pending(item, names, seen)  # Report failures even while siblings are active.
                active = [(name, state) for name, state in seen if state in (PENDING, QUEUED)]
                if active:
                    reason = _pending(item, [], active)
            if mergeable == "UNKNOWN":
                reason = reason or "GitHub has not determined whether this pull request can merge"
            queued = review_state == QUEUED or any(state == QUEUED for _, state in seen)
            running = review_state == PENDING or any(state == PENDING for _, state in seen)
            if queued or running:
                queued_pools, running_pools, unknown_queued = _pool_states(
                    top, item, check_runs, statuses, review_state=review_state)
                queued = queued or bool(queued_pools) or unknown_queued
                running = running or bool(running_pools)
            result["state"] = "running" if running else "queued" if queued else "unknown"
            if queued_pools or running_pools or unknown_queued:
                result["pools"] = {
                    pool: {"queued": pool in queued_pools, "running": pool in running_pools}
                    for pool in sorted(queued_pools | running_pools)
                }
                if unknown_queued:
                    result["unattributed_queued"] = True
        except github_watch.ReadError as error:
            retry_at = error.retry_at
            if rate_notice != retry_at:
                _rate_notice(retry_at)
                rate_notice = retry_at
            reason = str(error).rstrip(".")
            result["state"] = "unknown"
        except repo.Refused as error:
            if error.entry is REFUSALS["connection"]:
                delay = next(connection_delays, None)
                if delay is None or time.monotonic() + delay >= deadline:
                    raise
                if delay == 1:
                    print("Waiting for GitHub to answer. Forge will retry the check status.", flush=True)
                waiting(False)
                time.sleep(delay)
                continue
            if error.entry is not REFUSALS["not_green"]:
                if (stop_on_merged
                        and error.entry in (REFUSALS["red"], REFUSALS["timeout"], REFUSALS["conflict"])
                        and _pr_merged(top, pr_number)):
                    watch.revalidate()
                    result["outcome"] = "merged"
                    return {"merged": True}
                watch.revalidate()  # A later gate must read fresh evidence after a refusal.
                raise
            if not progress:
                watch.revalidate()
                raise
            result["state"] = "unknown"
            reason = str(error).split("\n", 1)[0].removeprefix("The checks are not green yet: ").rstrip(".")
        else:
            connection_delays = iter((1, 2, 4))
            if not reason:
                # A check can pass before the PR head and the other checks are due again.
                if not final_read and confirm_since is None and watch.used_answers_before(started):
                    confirm_since = started
                    continue
                watch.revalidate()  # The next gate must check green answers again.
                result["outcome"] = "passed"
                return tests_run
        confirm_since = None
        if stop_on_merged and _pr_merged(top, pr_number):
            watch.revalidate()
            result["outcome"] = "merged"
            return {"merged": True}
        if queued:
            now = time.monotonic()
            if queued_since is None:
                queued_since = now
            minute = int((now - queued_since) / 60)
            _notice(f"Waiting: checks queued for {minute} minutes during this wait; "
                    "shared runners may be busy or no runner may match the runner setting "
                    "in forge.toml.")
            if timeout > 0:
                deadline = now + timeout
        else:
            queued_since = None
            if running:
                _notice(f"Waiting: {reason}.")
                if "FORGE_CHECKS_WAIT" not in os.environ:
                    deadline = time.monotonic() + timeout
        # An explicit override still permits a bounded wait for operators.
        left = (float("inf") if (queued or running) and "FORGE_CHECKS_WAIT" not in os.environ
                else deadline - time.monotonic())
        # A read that crosses the deadline may have used answers due just after it began.
        if left <= 0 and started >= deadline:
            if result["state"] in ("queued", "running"):
                result["outcome"] = "gave_up_" + result["state"]
            if progress or running:
                reason = f"GitHub has shown no check progress for {timeout / 60:g} minutes: {reason}"
            if progress:
                repo.refuse(REFUSALS["wait_ended"], reason=reason, item=item)
            if retrying:
                evidence_pending(item, reason)
            repo.refuse(REFUSALS["not_green"], reason=reason, item=item)
        # Release the local land place for remote waits; pool admission enforces submission limits.
        if not retry_at:
            if report_pools is not None:
                report_pools(queued_pools, running_pools, unknown_queued, active=True)
            waiting(True)
        watch.pause(time.monotonic() + left, retry_at=retry_at)


def _watch_refusal(item: str, error: github_watch.ReadError):
    if error.connection:
        repo.refuse(REFUSALS["connection"], item=item)
    repo.refuse(REFUSALS["not_green"], reason=str(error).rstrip("."), item=item)


def _rate_notice(deadline: float) -> None:
    when = datetime.fromtimestamp(time.time() + deadline - time.monotonic(), timezone.utc)
    print(f"GitHub rate limit reached. Wait until {when:%H:%M:%S UTC}, then continue.",
          file=sys.stderr, flush=True)
