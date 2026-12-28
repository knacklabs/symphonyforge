"""Repo-scan and dispatch phase helpers for the background runner loop."""
from __future__ import annotations

import errno
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from forge import __version__
from forge.workflows import (
    close,
    codex_records as codex,
    doctor,
    ideas,
    land,
    lane_state as machine,
    merge,
    nextstep,
    plan_records as story,
    repo_runtime as repo,
    runner_batch,
    runner_claim,
    runner_log,
    runner_recovery,
    status_facts,
    stops,
    task_records as task,
    work_queue,
    workqueue,
)
from forge.workflows.runner_env import _PREVIOUS_PIN, _allowed_repo, _child_cmd, _runner_env, _spawn, _write_json, install_lock
from forge.workflows.runner_log import _transient

_POLL_INITIAL = 60.0
_POLL_CAP = 1800.0
_POLL_MAX_AGE = 86400.0
_DISK_RETRY = 300.0
_DISK_FULL = "No space left on device"
_UNPUBLISHED_PIN = re.compile(r"no version of symphony-forge==([\w.!+_-]+\b)")
_RESTART = 75


def _local_started(top: Path) -> list[tuple[str, str, Path | None, dict[str, Any]]]:
    """Started, non-dropped local task/fix items (with or without a worktree)."""
    return work_queue.runner_local_started(top)


def _retry_wait(count: int) -> float:
    return float(os.environ.get("FORGE_NETWORK_RETRY_WAIT", "10")) * (3 ** count)


def _lock_free(top: Path, item: str, kind: str = "land") -> bool:
    lock_path = repo.forge_dir(top) / f"{kind}-{item.replace('/', '-')}.lock"
    try:
        with lock_path.open("ab") as handle:
            if not codex._try_lock(handle):
                return False
            codex._unlock(handle)
            return True
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise
        return False


def _log_append(top: Path, text: str) -> None:
    try:
        folder = repo.forge_dir(top)
        runner_log.append(folder, text)
        runner_log.retain(folder)
    except OSError:
        pass


_ORIGINALS: dict[str, Any] = {}


def _seam(name: str, local: Any) -> Any:
    """Resolve a re-exported name from forge.workflows.runner when patched there."""
    mod = sys.modules.get("forge.workflows.runner")
    if mod is not None and name in mod.__dict__:
        current = mod.__dict__[name]
        if current is not _ORIGINALS.get(name):
            return current
    return local


def _collect_output(top: Path, item: str, out_path: Path) -> list[str]:
    try:
        raw = out_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise
        raw = ""
    try:
        out_path.unlink(missing_ok=True)
    except OSError:
        pass
    lines = raw.splitlines()
    if raw:
        _seam("_log_append", _log_append)(top, "".join(f"[{item}] {line}\n" for line in lines))
    return lines


def _wake_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _source_mtime() -> float:
    wake_mtime = _seam("_wake_mtime", _wake_mtime)
    return max((wake_mtime(path) for path in Path(__file__).resolve().parents[1].rglob("*.py")), default=0.0)


def _still_red(top: Path, item: str) -> bool:
    try:
        return bool(merge.red(top, item=item))
    except repo.Refused as error:  # GitHub did not answer: keep waiting and ask on the next pass
        _seam("_log_append", _log_append)(top, f"[runner] full run check failed: {error}\n")
        return True


def _ready_for_human(top: Path, item: str, tree: Path | None, state: dict[str, Any]) -> bool:
    return nextstep._item_readiness(item, state, tree or top)[0] == "ready" and close.merger(top, state) != "agent"


def _dependency_dropped(top: Path, item: str) -> bool:
    if "/" in item:
        return task._dropped(item.split("/", 1)[0], top, None) or task.part_removed(top, item)
    return nextstep.remote_state(top, item, f"fix/{item}").get("status") == "dropped"


def _item_dropped(top: Path, item: str) -> bool:
    tree = stops._worktree(top, item)
    if tree != top and (repo.read_state(item, tree) or {}).get("status") == "dropped":
        return True
    return _seam("_dependency_dropped", _dependency_dropped)(top, item)


_ORIGINALS.update({
    name: globals()[name]
    for name in (
        "_DISK_FULL", "_DISK_RETRY", "_POLL_CAP", "_POLL_INITIAL", "_POLL_MAX_AGE",
        "_PREVIOUS_PIN", "_RESTART", "_UNPUBLISHED_PIN", "__version__",
        "_allowed_repo", "_child_cmd", "_collect_output", "_dependency_dropped",
        "_item_dropped", "_local_started", "_lock_free", "_log_append",
        "_ready_for_human", "_retry_wait", "_runner_env", "_source_mtime",
        "_spawn", "_still_red", "_transient", "_wake_mtime", "_write_json",
        "install_lock", "machine",
    )
})



class RunnerDispatchMixin:
    """Repository scan, wait reconciliation, batch selection, and dispatch methods for RunnerLoop."""

    def _fetch_and_reconcile_waits(
        self, top: Path, default: str, waiting_merge: list[tuple[Path, str]],
        unavailable: set[str], local_names: set[str], to_start: list[str],
        has_unblocked: bool, now: float, resumed: set[tuple[Path, str]],
    ) -> bool:
        check_dependencies = any("dependency" in self.polling[key] for key in waiting_merge)
        refs = [] if to_start or has_unblocked or top in self.tidy_needed or check_dependencies else [default]
        fetched = repo.run("git", "fetch", "-q", "origin", *refs, cwd=top)
        disk_full = _seam("_DISK_FULL", _DISK_FULL)
        if fetched.returncode != 0:
            if disk_full in f"{fetched.stderr}{fetched.stdout}":
                raise OSError(errno.ENOSPC, disk_full)
            _seam("_log_append", _log_append)(top, f"[runner] git fetch failed: {fetched.stderr}{fetched.stdout}\n")
            self.schedule_repo_retry(top, now, "Forge could not fetch changes from the remote repository.")
            return False
        held = []
        for key in waiting_merge:
            if task._merged(f"origin/{default}", key[1], top):
                self.record_merge(top, key[1])
            elif (repair := self.polling[key].get("repair")) and self._mainred.ended(
                    top, f"origin/{default}", repair):
                self.update_poll(key, None)
            elif dependency := self.polling[key].get("dependency"):
                if task._merged(f"origin/{default}", dependency, top):
                    self.update_poll(key, None)
                elif (dependency in unavailable or stops.stopped(top, dependency)
                      or (dependency not in local_names and stops.parked(top, dependency))
                      or _seam("_dependency_dropped", _dependency_dropped)(top, dependency)):
                    self.update_poll(key, None)
                    self.quiet.add(key)
                    unavailable.add(key[1])
            elif "full_run" in self.polling[key]:
                held.append(key)
        # One check per repo; a pass sends held parts back to their normal land run.
        if held and not _seam("_still_red", _still_red)(top, held[0][1]):
            for key in held:
                self.update_poll(key, None)
                resumed.add(key)
        return True

    def _dispatch_ordered(
        self, top: Path, default: str, ordered: list[str], local: dict[str, Any],
        local_names: set[str], unstarted: dict[str, Any], unavailable: set[str],
        recovered_keys: set[str], in_flight: set[str], live: set[Any],
        merge_ready: set[str], waiting: set[str], approved: str, batch: Any,
        reserved: set[str], published_routine: dict[str, str], active_claims: set[str],
        ci_ctx: Any, now: float, utc_now: float,
    ) -> tuple[bool, bool, str, bool]:
        merge_happened = False
        start_retry = False
        claim_failed = ""
        remote_claim_wait = False
        for item in sorted(ordered, key=lambda name: name not in merge_ready):
            if item in waiting and item != approved:
                continue
            key = (top, item)
            if key in self.running or key in self.quiet or key in self.polling or (key in self.retries and now < self.retries[key]):
                continue
            with self.isolate_item_disk(key, now):
                if item in local:
                    branch, tree, state = local[item]
                else:
                    done = subprocess.run(
                        _seam("_child_cmd", _child_cmd)(["task", "start", item]), cwd=top,
                        env=_seam("_runner_env", _runner_env)({"FORGE_RUNNER": "1"}),
                        stdin=subprocess.DEVNULL, capture_output=True, text=True,
                        encoding="utf-8", errors="replace")
                    combined = f"{done.stdout}{done.stderr}"
                    disk_full = _seam("_DISK_FULL", _DISK_FULL)
                    if combined:
                        _seam("_log_append", _log_append)(top, f"[task start {item}] {combined}")
                    if done.returncode == 0:
                        self.clear_item_retry(key)
                        self.worked_repos.add(top)
                    elif disk_full in combined:
                        self.schedule_resource_retry(key, done.returncode, combined.splitlines(), time.monotonic())
                        continue
                    elif _seam("_transient", _transient)(combined):
                        if self.resource_waits.get(key, ("",))[0] == disk_full:
                            self.clear_item_retry(key)
                        start_retry = True
                        continue
                    else:
                        was_disk = self.resource_waits.get(key, ("",))[0] == disk_full
                        self.clear_item_retry(key)
                        recheck = workqueue.start_eligibility(
                            top, local=local_names, unavailable=unavailable, exclude=recovered_keys,
                            in_flight=in_flight, candidates=(item,) if item in unstarted else ())
                        if any(entry.item == item and entry.can_start_automatically for entry in recheck.parts):
                            if was_disk:
                                stops.ended(top, item, done.returncode, combined.splitlines())
                                self.events.note_self_write(stops._path(top))
                            self.quiet.add(key)
                        continue
                    branch = "task/" + item.replace("/", "-")
                    tree = story.worktrees(top).get(branch)
                    if not tree or not (state := repo.read_state(item, tree)):
                        continue
                was_merged = task._merged(f"origin/{default}", item, top)
                recovery = stops.recovery(top, item)
                if recovery.get("kind") == "routine" and (recovery.get("retry_at") or 0) > utc_now:
                    continue
                if stops.stopped(top, item):
                    continue
                if not was_merged and stops.parked(top, item, tree):
                    if _seam("_ready_for_human", _ready_for_human)(top, item, tree, state):
                        pr_state = self.watches.check_once(top, branch)
                        if pr_state == "MERGED":
                            self.record_merge(top, item)
                            merge_happened = True
                        elif pr_state == "CLOSED":
                            self.record_closed_pr(top, item)
                        elif pr_state is None:
                            self.schedule_item_retry(key, 0, [], now)
                        else:
                            self.update_poll(key, {"branch": branch, "next": now + self.poll_initial,
                                                   "deadline": float("inf")})
                    continue
                # ponytail: a running land --all owns every part in close, named or not;
                # record the names it took if that wait ever hurts.
                # The queue reads the pushed state, which a teammate's close can move ahead of this checkout.
                if not self.lock_free_or_watch(top, item) or (not self.lock_free_or_watch(top, "all") and nextstep.at_ref(
                        top, item, state).get("status") in land.IN_CLOSE):
                    self.pending_repos.add(top)
                    continue
                if land._pending(top, item):
                    self.pending_repos.add(top)
                    continue
                if item in live or any(run.get("process") and codex._alive(run["process"]) is not False
                                       for run in status_facts.active_runs(tree or top, item)):
                    self.pending_repos.add(top)
                    continue
                skip, build_only = ci_ctx.gate(item, tree, state, in_local=item in local,
                                               was_merged=was_merged, merge_ready=merge_ready, needs_build=land.needs_build)
                if skip:
                    self.pending_repos.add(top)
                    continue
                self.retries.pop(key, None)
                pin = ""
                claim = None
                claim_recipient: str | None = None
                claim_originating = False
                if item in published_routine:
                    status, claim, claim_recipient, claim_originating, err = runner_recovery.claim_routine(
                        top, item, branch, has_tree=tree is not None, active_claims=active_claims,
                        log=_seam("_log_append", _log_append))
                    if status == "wait":
                        remote_claim_wait = True
                        self.pending_repos.add(top)
                        continue
                    if status == "error":
                        claim_failed = err
                        continue
                    if status == "skip":
                        continue
                elif branch in active_claims:
                    remote_claim_wait = True
                    self.pending_repos.add(top)
                    continue
                if batch and item == approved:
                    batch.landing = item
                    pin = json.dumps([batch.target, {name: [local[name][0], head]
                                                    for name, head in batch.members.items()}])
                extra_env = {runner_claim.ENV: claim.to_json()} if claim else None
                try:
                    proc, out_path = self._spawn(top, item, tree=None if item in reserved else tree,
                                                 build_only=build_only, pin=pin, extra_env=extra_env)
                except Exception:
                    if claim:
                        runner_claim.release(top, claim)
                    raise
                self.start_child(key, proc, out_path, branch)
                if claim:
                    self.claimed_recoveries[key] = (claim_recipient, claim_originating, tree is not None)
                if was_merged:
                    self.already_merged.add(key)
                if item in merge_ready:
                    self.running_ready.add(key)
                self.worked_repos.add(top)
        return merge_happened, start_retry, claim_failed, remote_claim_wait

    def _dispatch_published_routine(
        self, top: Path, published_routine: dict[str, str], local: dict[str, Any], live: set[Any], now: float,
    ) -> str:
        claim_failed = ""
        for item, branch in published_routine.items():
            if item in local:
                continue
            key = (top, item)
            if (key in self.running or key in self.quiet or key in self.polling
                    or (key in self.retries and now < self.retries[key])
                    or item in self.merged_by_repo.get(top, []) or stops.stopped(top, item)
                    or item in live):
                continue
            with self.isolate_item_disk(key, now):
                if not self.lock_free_or_watch(top, item):
                    self.pending_repos.add(top)
                    continue
                try:
                    from forge.workflows import owner_choices, pr_lookup
                    candidate = runner_claim.inspect_candidate(
                        top, item, branch,
                        pull_request=pr_lookup._pull_request,
                        merger_fn=owner_choices.merger,
                    )
                    claim = runner_claim.acquire(top, branch, candidate.head) if candidate else None
                except (repo.Refused, subprocess.CalledProcessError, ValueError) as exc:
                    _seam("_log_append", _log_append)(top, f"[runner] Teammate recovery claim failed for {item}: {exc}\n")
                    claim_failed = f"Forge could not claim {item} for recovery."
                    continue
                if not candidate or not claim:
                    continue
                try:
                    proc, out_path = self._spawn(top, item, extra_env={runner_claim.ENV: claim.to_json()})
                except Exception:
                    runner_claim.release(top, claim)
                    raise
                self.start_child(key, proc, out_path, branch)
                self.claimed_recoveries[key] = (candidate.shared.get("recipient_login"), False, False)
                self.worked_repos.add(top)
        return claim_failed

    def _dispatch_plans(self, top: Path, plans: dict[str, Any], now: float) -> None:
        for item, (tree, source) in plans.items():
            key = (top, item)
            if key in self.running or key in self.retries:
                continue
            with self.isolate_item_disk(key, now):
                if not self.lock_free_or_watch(top, item, "plan"):
                    self.pending_repos.add(top)
                    continue
                proc, out_path = self._spawn(top, item, mode="plan", tree=tree, pin=source)
                self.start_child(key, proc, out_path, f"story/{item}")

    def _select_repo_batch(
        self, top: Path, default: str, forge_dir: Path, current_items: list[Any], to_start: list[str],
        merge_ready: set[str], eligibility: Any, held_batches: list[dict[str, Any]], live: set[Any],
        published_routine: dict[str, str], active_claims: set[str], now: float, utc_now: float,
    ) -> tuple[dict[str, Any], list[str], set[str], set[str], str, Any, Any] | None:
        local = {item: (branch, tree, state) for item, branch, tree, state in current_items}
        # The land queue owns close work while it holds the repo lock.
        merge_ready = {item for item, _, tree, _ in current_items
                       if item in merge_ready and (top, item) not in self.quiet
                       and (top, item) not in self.polling and (top, item) not in self.retries
                       and not stops.stopped(top, item) and not stops.parked(top, item, tree)
                       and ((top, item) in self.running or self.lock_free_or_watch(top, "all"))}
        # A catch-up merge can advance the branch before it updates the ready receipt.
        merge_ready.update(item for root, item in self.running_ready if root == top)
        ci_ctx = land.ci_pools.RunnerCI(top, default, local, self.running, merge_ready, events=self.events, forge_dir=forge_dir)
        ordered = runner_batch.order_ready(top, [*local, *to_start], local, eligibility)
        candidates = [item for item in ordered if item in merge_ready and item in local
                      and local[item][1] is not None and (top, item) not in self.running and item not in live
                      and not land._pending(top, item) and self.lock_free_or_watch(top, item)
                      and (stops.recovery(top, item).get("retry_at") or 0) <= utc_now
                      and not any(run.get("process") and codex._alive(run["process"]) is not False
                                  for run in status_facts.active_runs(local[item][1], item))
                      and (item in published_routine or local[item][0] not in active_claims)
                      and not land.ci_pools.runner_conflicts_with_waiting(top, default, item, local[item][1], local[item][2], ci_ctx.waiting_trees, ci_ctx.files_cache)]
        try:
            batch, waiting = runner_batch.select(top, default, local, candidates, self.batches.get(top), held_batches, eligibility=eligibility, merge_ready=merge_ready, running_ready={item for root, item in self.running_ready if root == top})
        except (repo.Refused, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
            # Keep any passing result and retry the entire selection before individual land.
            _seam("_log_append", _log_append)(top, f"[runner] Could not check pull requests: {exc}\n")
            self.schedule_repo_retry(top, now, "Forge could not check pull requests on GitHub.")
            return None
        approved = ""
        if batch is None:
            self.batches.pop(top, None)
        elif batch is not self.batches.get(top):
            stops.save_batch(top, batch.members, "")
            self.events.note_self_write(stops._path(top))
            self.batches[top] = batch
            first = next(iter(batch.members))
            payload = json.dumps([batch.target, list(batch.members.values())])
            self.start_child((top, first), *self._spawn(top, first, mode="batch", pin=payload), "batch")
        elif not batch.checking and not batch.landing:
            approved = next(iter(batch.members))
        merge_ready.difference_update(waiting)
        if batch:
            merge_ready = set(batch.members)
        return local, ordered, merge_ready, waiting, approved, batch, ci_ctx

    def _scan_repo(self, top: Path, live_entries: list[dict[str, Any]], now: float, utc_now: float) -> bool:
        merge_happened = False
        version = _seam("__version__", __version__)
        try:
            repo_pin = repo._pin((top / "forge.toml").read_text(encoding="utf-8"))
            if repo_pin not in (version, self.previous_pin):
                return False
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                self.schedule_repo_disk_retry(top, now)
            return False
        use_recovery = repo_pin == version
        elsewhere = remote_claim_wait = False
        try:
            try:
                stop_file = stops._path(top)
                stop_before = self._runner_events._stat_sig(stop_file)
                from forge.workflows import doctor
                doctor.retain_local(top)
                wake = top in self.woken
                self.woken.discard(top)
                due = stops.maintain(top, utc_now, wake=wake)
                self.events.note_if_changed(stop_file, stop_before)
            except (repo.Refused, subprocess.CalledProcessError):
                self.schedule_repo_retry(top, now, "Forge could not share a saved stop.")
                self.events.note_self_write(stops._path(top))
                return False
            if due is None:
                self.stop_retries.pop(top, None)
            else:
                self.stop_retries[top] = due
            try:
                ideas.daily_notice(top)
            except Exception as exc:
                if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                    raise
                _seam("_log_append", _log_append)(top, f"[runner] idea notice failed: {exc}\n")
            try:
                current, unstarted = work_queue.runner_current_parts(top)
            except Exception as exc:
                self.fail_startable(top, now, exc)
                return False
            forge_dir = repo.forge_dir(top)
            remote_scan = use_recovery and (wake or top not in self.recovered_repos or top in self.remote_scan_repos)
            scan = runner_recovery.scan_repo(
                top, use_recovery=use_recovery, remote_scan=remote_scan, quiet=self.quiet, forge_dir=forge_dir,
                attempts=self.attempts, retries=self.retries, now=now,
                retry_wait=_seam("_retry_wait", _retry_wait), log=_seam("_log_append", _log_append),
                current=current, unstarted=unstarted)
            if remote_scan:
                self.recovered_repos.add(top)
                self.remote_scan_repos.discard(top)
            local_items, plans, pending_active, recovered_approved, recovered_keys, scan_tidy, scan_done = scan
            local_items, incomplete_starts = workqueue.split_incomplete_starts(top, local_items)
            recovered_keys.difference_update(incomplete_starts)
            for item in incomplete_starts:
                unstarted.setdefault(item, {})
            if scan_done:
                self.worked_repos.add(top)
            if scan_tidy:
                self.tidy_needed.add(top)
            held_batches = stops.held_batches(top)
            reserved = {item for row in held_batches for item in row["members"]}
            local_names = {item for item, *_ in local_items}
            waiting_merge = [key for key in self.polling if key[0] == top]
            unavailable = {item for root, item in self.quiet if root == top}
            unavailable.update(item for item, _, tree, state in local_items
                               if stops.stopped(top, item) or (
                                   stops.parked(top, item, tree)
                                   and (top, item) not in self.polling
                                   and not _seam("_ready_for_human", _ready_for_human)(top, item, tree, state)))
            in_flight = {item for root, item in self.running if root == top}
            try:
                eligibility = workqueue.start_eligibility(
                    top, local=local_names, unavailable=unavailable, exclude=recovered_keys,
                    in_flight=in_flight, candidates=unstarted, record_waits=True)
            except Exception as exc:
                self.fail_startable(top, now, exc)
                return False
            to_start = [entry.item for entry in eligibility.parts if entry.can_start_automatically]
            elsewhere = eligibility.waiting_elsewhere
            has_unblocked = any(
                not entry.blockers and entry.hold is None and entry.item not in unavailable
                for entry in eligibility.parts
            )
            resumed: set[tuple[Path, str]] = set()  # full-run waits that ended this pass
            default = repo.default_branch(top)
            published_routine, active_claims = runner_recovery.routine_claims(
                top, running=self.running, quiet=self.quiet, polling=self.polling,
                merged_items=self.merged_by_repo.get(top, []), retries=self.retries, now=now)
            needs_fetch = bool(to_start) or has_unblocked or elsewhere or waiting_merge or top in self.tidy_needed or reserved or bool(published_routine)
            if needs_fetch:
                if not self._fetch_and_reconcile_waits(
                    top, default, waiting_merge, unavailable, local_names, to_start, has_unblocked, now, resumed,
                ):
                    return False
                try:
                    current, unstarted = work_queue.runner_current_parts(top)
                    current |= recovered_approved
                    for item in incomplete_starts:
                        unstarted.setdefault(item, {})
                    unstarted = {k: v for k, v in unstarted.items() if k not in recovered_keys}
                    eligibility = workqueue.start_eligibility(
                        top, local=local_names, unavailable=unavailable, exclude=recovered_keys,
                        in_flight=in_flight, candidates=unstarted, record_waits=True)
                except Exception as exc:
                    self.fail_startable(top, now, exc)
                    return False
                to_start = [entry.item for entry in eligibility.parts if entry.can_start_automatically]
                elsewhere = eligibility.waiting_elsewhere
            if top in self.tidy_needed:
                try:
                    self._runner_events.tidy_finished(doctor.tidy_finished, top, pending_fn=self._recovery.pending_cleanups)
                except Exception as exc:
                    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                        raise
                    _seam("_log_append", _log_append)(top, f"[runner] tidy_finished failed: {exc}\n")
                self.tidy_needed.discard(top)
                local_items, refreshed_plans, pending_after = runner_recovery.refresh_after_tidy(
                    top, use_recovery=use_recovery, quiet=self.quiet, forge_dir=forge_dir,
                    attempts=self.attempts, retries=self.retries, now=now,
                    retry_wait=_seam("_retry_wait", _retry_wait), log=_seam("_log_append", _log_append))
                local_items, incomplete_starts = workqueue.split_incomplete_starts(top, local_items)
                local_names = {item for item, *_ in local_items}
                pending_active = pending_after
                if refreshed_plans is not None:
                    plans = refreshed_plans
            if elsewhere:
                self.pending_repos.add(top)
            live = {run.get("item") for run in live_entries if run.get("repo_root") == top.as_posix()}
            # Take eligible local fixes and parts of approved stories at any age.
            current_items = [(item, branch, tree, state) for item, branch, tree, state in local_items
                             if item not in self.merged_by_repo.get(top, [])
                             if item in reserved or (top, item) in resumed or "full_run" in self.polling.get((top, item), {})
                             or stops.recovery(top, item).get("kind") == "routine"
                             or "/" not in item or item.split("/", 1)[0] in current]
            active_keys = {(top, item) for item, *_ in current_items} | {(top, key) for key in plans}
            active_keys.update((top, item) for item in (*to_start, *pending_active))
            active_keys.update(self.running)
            for key in [k for k in set(self.retries) | set(self.attempts) | set(self.resource_waits)
                        if k[0] == top and k not in active_keys]:
                self.clear_item_retry(key)
            for key in [k for k in self.polling if k[0] == top and k not in active_keys]:
                self.update_poll(key, None)
            try:
                merge_ready = land.ready_items(top, "") if reserved or len(local_items) + len(to_start) > 1 else set()
            except subprocess.CalledProcessError as exc:
                if exc.cmd[:2] != ["git", "fetch"]:
                    raise
                detail = f"{exc.stderr or ''}{exc.stdout or ''}"
                disk_full = _seam("_DISK_FULL", _DISK_FULL)
                if disk_full in detail:
                    raise OSError(errno.ENOSPC, disk_full) from exc
                _seam("_log_append", _log_append)(top, f"[runner] git fetch failed: {detail}\n")
                self.schedule_repo_retry(top, now, "Forge could not fetch changes from the remote repository.")
                return False
            selected = self._select_repo_batch(
                top, default, forge_dir, current_items, to_start, merge_ready, eligibility,
                held_batches, live, published_routine, active_claims, now, utc_now,
            )
            if selected is None:
                return False
            local, ordered, merge_ready, waiting, approved, batch, ci_ctx = selected
            merge_happened, start_retry, claim_failed, remote_claim_wait = self._dispatch_ordered(
                top, default, ordered, local, local_names, unstarted, unavailable, recovered_keys,
                in_flight, live, merge_ready, waiting, approved, batch, reserved, published_routine,
                active_claims, ci_ctx, now, utc_now,
            )
            routine_err = self._dispatch_published_routine(top, published_routine, local, live, now)
            if routine_err:
                claim_failed = routine_err
            self._dispatch_plans(top, plans, now)
            if self.disk.repo_waits.pop(top, None) is not None:
                self.sync_disk_waits()
            if start_retry:
                self.schedule_repo_retry(top, now, "Forge could not start a waiting part.")
            elif claim_failed:
                self.schedule_repo_retry(top, now, claim_failed)
            else:
                self.repo_retries.pop(top, None)
                self.repo_attempts.pop(top, None)
                # A pass that skipped the fetch tells us nothing about recovery.
                if needs_fetch or len(local_items) + len(to_start) > 1:
                    stops.clear_failure(top, "repo_retry")
                    self.events.note_self_write(stops._path(top))
        except OSError as exc:
            if exc.errno != errno.ENOSPC:
                raise
            self.schedule_repo_disk_retry(top, now)
        finally:
            self._runner_events.schedule_remote_check(
                self.remote_checks, top, now, self.remote_interval, self.polling, elsewhere=elsewhere,
                remote_claim_wait=remote_claim_wait, explicit_interval=self.remote_interval_env is not None,
                in_retry=top in self.repo_retries)
        return merge_happened
