"""Main state machine loop for the background runner."""
from __future__ import annotations

import contextlib
import errno
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from forge.workflows import (
    cloud_send,
    codex_records as codex,
    doctor,
    land_outcome,
    lane_state as machine,
    native_offer as native,
    repo_runtime as repo,
    runner_batch,
    runner_claim,
    runner_dispatch,
    runner_recovery,
    stops,
    task_records as task,
    workqueue,
)
from forge.workflows.runner_dispatch import (
    _DISK_FULL,
    _DISK_RETRY,
    _POLL_CAP,
    _POLL_INITIAL,
    _POLL_MAX_AGE,
    _RESTART,
    _UNPUBLISHED_PIN,
    _collect_output,
    _item_dropped,
    _lock_free,
    _log_append,
    _retry_wait,
    _source_mtime,
    _wake_mtime,
)
from forge.workflows.runner_env import _PREVIOUS_PIN, _allowed_repo, _write_json, install_lock


class RunnerLoop(runner_dispatch.RunnerDispatchMixin):
    """State and phase helpers for the background runner loop."""

    def __init__(self, wake_path: Path, info_path: Path, runner_info: dict[str, Any]) -> None:
        from forge.adapters import runner_events
        from forge.workflows import github_watch, mainred, recovery as _recovery

        self._github_watch = github_watch
        self._recovery = _recovery
        self._runner_events = runner_events
        self._mainred = mainred
        self.wake_path = wake_path
        self.info_path = info_path
        self.runner_info = runner_info
        self.running: dict[tuple[Path, str], tuple[subprocess.Popen[bytes], Path, str]] = {}
        self.running_ready: set[tuple[Path, str]] = set()
        self.claimed_recoveries: dict[tuple[Path, str], tuple[str | None, bool, bool]] = {}
        self.batches: dict[Path, runner_batch.Batch] = {}
        self.answering: dict[tuple[Path, str], str] = {}
        self.already_merged: set[tuple[Path, str]] = set()
        self.quiet: set[tuple[Path, str]] = set()
        self.retries: dict[tuple[Path, str], float] = {}
        self.attempts: dict[tuple[Path, str], int] = {}
        self.resource_waits: dict[tuple[Path, str], tuple[str, float, float]] = {}
        self.disk = workqueue.DiskWaits(
            runner_dispatch._seam("_DISK_FULL", _DISK_FULL),
            runner_dispatch._seam("_DISK_RETRY", _DISK_RETRY),
            runner_dispatch._seam("_POLL_MAX_AGE", _POLL_MAX_AGE),
            lambda top: doctor.tidy_finished(top, all_prs=False), stops._notify, stops.ended)
        self.repo_retries: dict[Path, float] = {}
        self.stop_retries: dict[Path, float] = {}
        self.repo_attempts: dict[Path, int] = {}
        self.polling: dict[tuple[Path, str], dict[str, Any]] = {}
        self.seen_repos: set[Path] = set()
        self.woken: set[Path] = set()
        self.pass_needed: set[Path] = set()
        self.worked_repos: set[Path] = set()
        self.merged_by_repo: dict[Path, list[str]] = {}
        self.tidy_needed: set[Path] = set()
        self.pending_repos: set[Path] = set()
        self.recovered_repos: set[Path] = set()
        self.remote_scan_repos: set[Path] = set()
        self.remote_checks: dict[Path, float] = {}
        self.remote_interval_env = os.environ.get("FORGE_RUNNER_PASS")
        self.remote_interval = float(self.remote_interval_env or "30")
        poll_initial = runner_dispatch._seam("_POLL_INITIAL", _POLL_INITIAL)
        poll_cap = runner_dispatch._seam("_POLL_CAP", _POLL_CAP)
        self.poll_initial = min(poll_initial, self.remote_interval) if self.remote_interval_env is not None else poll_initial
        self.poll_cap = min(poll_cap, max(self.poll_initial * 4, self.remote_interval)) if self.remote_interval_env is not None else poll_cap
        self.epoch = time.time() - time.monotonic()
        self.source_mtime = runner_dispatch._seam("_source_mtime", _source_mtime)()
        self.last_wake = runner_dispatch._seam("_wake_mtime", _wake_mtime)(wake_path)
        self.pause_path = runner_dispatch._seam("install_lock", install_lock)()
        self.previous_pin = os.environ.pop(runner_dispatch._seam("_PREVIOUS_PIN", _PREVIOUS_PIN), None)
        self.info_written = False
        self.disk_top = Path.cwd()
        self.repos_file = runner_dispatch._seam("machine", machine)._repos_file()
        self.events = runner_events.EventWaiter()
        self.events.arm_runner(wake_path, self.repos_file, Path(__file__).resolve().parents[1],
                               on_error=lambda msg: runner_dispatch._seam("_log_append", _log_append)(self.disk_top, msg))
        self.watches = github_watch.RunnerWatch(
            self.events, poll=self.poll_initial, max_poll=self.poll_cap,
            on_error=lambda top, msg: runner_dispatch._seam("_log_append", _log_append)(top, msg))

    def start_child(self, key: tuple[Path, str], proc: subprocess.Popen[bytes], out_path: Path, branch: str) -> None:
        self.running[key] = (proc, out_path, branch)
        self.events.watch_child(proc, tag=("child", *key))

    def lock_free_or_watch(self, top: Path, item: str, kind: str = "land") -> bool:
        if not runner_dispatch._seam("_lock_free", _lock_free)(top, item, kind):
            self.events.watch_lock(repo.forge_dir(top) / f"{kind}-{item.replace('/', '-')}.lock", tag=("lock", top))
            return False
        if kind == "land" and item != "all":
            lock = codex._item_file(top, item, ".lock", "Fix", create=False)
            if native.lock_alive(lock) is True:
                self.events.watch_worker_lock(lock, codex._json(lock), tag=("lock", top))
                if native.lock_alive(lock) is True:
                    return False
            self.events.unwatch_path(lock)
        return True

    def _write_json(self, path: Path, data: Any) -> None:
        runner_dispatch._seam("_write_json", _write_json)(path, data)

    def _collect_output(self, top: Path, item: str, out_path: Path) -> list[str]:
        return runner_dispatch._seam("_collect_output", _collect_output)(top, item, out_path)

    def _spawn(self, *args: Any, **kwargs: Any) -> Any:
        return runner_dispatch._seam("_spawn", runner_dispatch._spawn)(*args, **kwargs)

    def update_poll(self, key: tuple[Path, str], wait: dict[str, Any] | None) -> None:
        if wait is not None:
            self.polling[key] = wait
            if watch_branch := wait.get("branch") or wait.get("watch_branch"):
                self.watches.sync(*key, watch_branch, number=wait.get("number"))
        else:
            self.watches.unwatch(*key)
            if self.polling.pop(key, None) is None:
                return
        self.runner_info["polling"] = [[top.as_posix(), item] for top, item in self.polling]
        self._write_json(self.info_path, self.runner_info)

    def sync_disk_waits(self) -> None:
        self.disk.sync(self.runner_info, self.info_path, self.resource_waits, self._write_json)

    def clear_item_retry(self, key: tuple[Path, str]) -> None:
        self.retries.pop(key, None)
        self.attempts.pop(key, None)
        if (prev := self.resource_waits.pop(key, None)) and prev[0] == runner_dispatch._seam("_DISK_FULL", _DISK_FULL):
            self.sync_disk_waits()

    def schedule_repo_disk_retry(self, top: Path, now: float) -> None:
        self.disk.schedule_repo(top, now, self.repo_retries)
        self.sync_disk_waits()

    def schedule_resource_retry(self, key: tuple[Path, str], code: int, lines: list[str], now: float) -> bool:
        was_disk = self.resource_waits.get(key, ("",))[0] == runner_dispatch._seam("_DISK_FULL", _DISK_FULL)
        status = self.disk.schedule_item(
            key, lines, now, self.resource_waits, self.retries,
            pin_pattern=runner_dispatch._seam("_UNPUBLISHED_PIN", _UNPUBLISHED_PIN),
            poll_initial=runner_dispatch._seam("_POLL_INITIAL", _POLL_INITIAL),
            poll_cap=runner_dispatch._seam("_POLL_CAP", _POLL_CAP))
        if not status:
            return False
        if status.endswith("_expired"):
            self.disk.stop(key, code, lines) if status == "disk_expired" else stops.ended(*key, code, lines)
            self.clear_item_retry(key)
            self.quiet.add(key)
        elif status == "disk_retry" or was_disk:
            self.sync_disk_waits()
        return True

    @contextlib.contextmanager
    def isolate_item_disk(self, key: tuple[Path, str], now: float):
        try:
            yield
        except OSError as exc:
            if exc.errno != errno.ENOSPC:
                raise
            self.schedule_resource_retry(key, 1, [runner_dispatch._seam("_DISK_FULL", _DISK_FULL)], now)

    def schedule_item_retry(self, key: tuple[Path, str], code: int, lines: list[str], now: float, *,
                            message: str = "", evidence: bool = False) -> None:
        top, item = key
        count = self.attempts.get(key, 0)
        if count < 2:
            if (prev := self.resource_waits.pop(key, None)) and prev[0] == runner_dispatch._seam("_DISK_FULL", _DISK_FULL):
                self.sync_disk_waits()
            self.attempts[key] = count + 1
            self.retries[key] = now + runner_dispatch._seam("_retry_wait", _retry_wait)(count)
        else:
            self.clear_item_retry(key)
            if evidence:
                pending = message.splitlines()[0]
                stops.failure(top, f"{item}: {pending} Next: forge land {item}",
                              source="pending_evidence", identity=item)
            else:
                stops.ended(top, item, code, lines, message=message)
            self.quiet.add(key)

    def retry_network(self, key: tuple[Path, str], branch: str, code: int, now: float, message: str) -> None:
        top, item = key
        if self.resource_waits.get(key, ("",))[0] == runner_dispatch._seam("_DISK_FULL", _DISK_FULL):
            self.clear_item_retry(key)
        count = stops.recovery(top, item).get("retry_count", 0)
        if count < 2:
            stops.retry(top, item, branch, stops._worktree(top, item), now + runner_dispatch._seam("_retry_wait", _retry_wait)(count), count + 1)
        else:
            stops.ended(top, item, code, [], exhausted=True, message=message)
            self.quiet.add(key)

    def schedule_repo_retry(self, top: Path, now: float, problem: str) -> None:
        count = self.repo_attempts.get(top, 0)
        if count < 2:
            self.repo_attempts[top] = count + 1
            self.repo_retries[top] = now + runner_dispatch._seam("_retry_wait", _retry_wait)(count)
        else:
            self.repo_retries.pop(top, None)
            self.repo_attempts.pop(top, None)
            stops.failure(top, f"Forge stopped retrying. {problem} Next: forge next",
                          source="repo_retry", identity=problem)
            self.events.note_self_write(stops._path(top))

    def fail_startable(self, top: Path, now: float, exc: Exception) -> None:
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            raise exc
        runner_dispatch._seam("_log_append", _log_append)(top, f"[runner] startable failed: {exc}\n")
        if not isinstance(exc, repo.Refused):
            self.schedule_repo_retry(top, now, "Forge could not check which parts can start.")

    def record_merge(self, top: Path, item: str) -> None:
        key = (top, item)
        stops.lift(top, item)
        self.clear_item_retry(key)
        self.update_poll(key, None)
        self.quiet.discard(key)
        self.worked_repos.add(top)
        merged = self.merged_by_repo.setdefault(top, [])
        if item not in merged:
            merged.append(item)
            self.tidy_needed.add(top)
            self.pass_needed.add(top)
            self.remote_scan_repos.add(top)

    def record_closed_pr(self, top: Path, item: str) -> None:
        key = (top, item)
        self.update_poll(key, None)
        self.clear_item_retry(key)
        default = repo.default_branch(top)
        if task._merged(f"origin/{default}", item, top):
            self.record_merge(top, item)
            return
        if runner_dispatch._seam("_item_dropped", _item_dropped)(top, item):
            stops.lift(top, item)
            self.quiet.add(key)
            self.pass_needed.add(top)
            return
        reason = f"The pull request for {item} was closed without merging, and its branch is still open."
        step = f"Next: forge land {item} to reopen it, or drop the item if it is no longer needed"
        if stops.recovery(top, item).get("reason") != reason:
            stops.lift(top, item, keep_stop=True)
            stops.ended(top, item, 0, [], message=reason, next_step=step)
            self.events.note_self_write(stops._path(top))
        self.quiet.add(key)
        self.pass_needed.add(top)

    def _sync_repos_and_events(self, arrived: set[Any], now: float) -> tuple[list[Path], set[Path], bool, bool]:
        if not self.info_written:
            self._write_json(self.info_path, self.runner_info)
            self.info_written = True
        else:
            self.sync_disk_waits()

        repos_before = self._runner_events._stat_sig(self.repos_file)
        allowed_repo = runner_dispatch._seam("_allowed_repo", _allowed_repo)
        remembered = [top for top in runner_dispatch._seam("machine", machine).remembered() if allowed_repo(top)]
        self.events.note_if_changed(self.repos_file, repos_before)
        remembered_set = self.events.sync_repos(
            self.seen_repos, remembered, self.remote_checks, self.woken, self.pass_needed, stops._path,
            on_error=lambda top, msg: runner_dispatch._seam("_log_append", _log_append)(top, msg),
        )
        self.pending_repos.intersection_update(remembered_set)
        self.pass_needed.intersection_update(remembered_set)
        if self.disk.prune(remembered_set):
            self.sync_disk_waits()
        open_polling = self.watches.sync_open_pulls(remembered, remembered_set, now)
        current_wake = runner_dispatch._seam("_wake_mtime", _wake_mtime)(self.wake_path)
        wake_changed = current_wake != self.last_wake
        self.last_wake = current_wake
        code_changed = self._runner_events.apply_arrived(
            arrived, remembered, remembered_set, self.pending_repos, self.quiet, self.woken, self.pass_needed,
            wake_changed=wake_changed,
        )
        return remembered, remembered_set, open_polling, code_changed

    def _handle_owner_outcome(
        self, key: tuple[Path, str], branch: str, proc: subprocess.Popen[bytes], outcome: Any,
        claimed: tuple[str | None, bool, bool] | None,
    ) -> None:
        top, item = key
        reason = outcome.reason
        self.clear_item_retry(key)
        if claimed is not None:
            recipient_login, originating, had_local_tree = claimed
            if runner_claim.is_recipient(top, recipient_login, originating=originating):
                if reason == "question" and (child := stops.try_answer(top, item, outcome.detail)):
                    self.start_child(key, *child, branch)
                    self.answering[key] = outcome.message
                else:
                    msg = stops.stop_reason(top, item) or outcome.message
                    stops.ended(top, item, proc.returncode, [], message=msg,
                                recipient_login=recipient_login)
                    if runner_recovery.classify(msg, stops._worktree(top, item)) != "routine":
                        self.quiet.add(key)
            else:
                try:
                    runner_recovery.publish_owner_stop(
                        top, item, branch,
                        stops.stop_reason(top, item) or outcome.message,
                        recipient_login, originating=originating,
                        remove_worktree=not had_local_tree,
                    )
                except Exception as exc:
                    runner_dispatch._seam("_log_append", _log_append)(top, f"[runner] Could not publish owner stop for {item}: {exc}\n")
                self.quiet.add(key)
        elif reason == "question" and (child := stops.try_answer(top, item, outcome.detail)):
            self.start_child(key, *child, branch)
            self.answering[key] = outcome.message
        else:
            msg = stops.stop_reason(top, item) or outcome.message
            stops.ended(top, item, proc.returncode, [], message=msg)
            if runner_recovery.classify(msg, stops._worktree(top, item)) != "routine":
                self.quiet.add(key)

    def _handle_finished_child(
        self, key: tuple[Path, str], proc: subprocess.Popen[bytes], out_path: Path, branch: str,
        lines: list[str], claimed: tuple[str | None, bool, bool] | None, now: float, utc_now: float,
    ) -> bool:
        top, item = key
        if branch == "batch":
            self.clear_item_retry(key)
            if problem := self.batches[top].finish(top, proc.returncode == 0):
                runner_dispatch._seam("_log_append", _log_append)(top, f"[runner] {problem}\n")
                del self.batches[top]
            return False
        outcome = land_outcome.consume(out_path, item) if key not in self.answering else None
        if (batch := self.batches.get(top)) and batch.landing == item:
            batch.advance(top, bool(outcome and (outcome.kind in ("merged", "cleanup")
                                                 or outcome.reason == "queue")))
            if not batch.members:
                del self.batches[top]
        was_merged = key in self.already_merged
        self.already_merged.discard(key)
        resource_output = lines if outcome is None else [outcome.message]
        if proc.returncode and self.schedule_resource_retry(key, proc.returncode, resource_output, now):
            self.answering.pop(key, None)
            return False
        if previous_stop := self.answering.pop(key, None):
            self.clear_item_retry(key)
            if proc.returncode:
                stops.ended(top, item, proc.returncode, [], message=previous_stop)
                self.quiet.add(key)
            return False
        if branch.startswith("story/"):
            code = proc.returncode
            if code in (0, 3) or (outcome is not None and outcome.kind == "owner"):
                self.clear_item_retry(key)
                if code == 0:
                    stops.lift(top, item, keep_stop=True)
                else:
                    if code != 3:
                        stops.ended(top, item, code, lines,
                                    message=outcome.message if outcome is not None else "",
                                    next_step=outcome.detail if outcome is not None else "")
                    self.quiet.add(key)
            else:
                self.schedule_item_retry(key, code, lines, now)
            return False
        if outcome is None:
            if not was_merged and self.watches.check_once(top, branch) == "MERGED":
                self.record_merge(top, item)
                return True
            self.schedule_item_retry(key, proc.returncode, [], now, message=(
                f"Forge could not read the result for {item}.\nNext: forge land {item}"))
            return False
        if outcome.kind == "merged":
            self.record_merge(top, item)
            return True
        if outcome.kind == "cleanup":
            stops.lift(top, item)
            self.clear_item_retry(key)
            self.tidy_needed.add(top)
            self.quiet.add(key)
            return False
        reason = outcome.reason
        if outcome.kind == "owner":
            self._handle_owner_outcome(key, branch, proc, outcome, claimed)
        elif reason in ("human", "queue"):
            self.clear_item_retry(key)
            if stops.recovery(top, item).get("kind") == "routine":
                stops.lift(top, item, keep_stop=True)
            self.update_poll(key, {"branch": branch, "number": self._github_watch.pr_number(outcome.detail),
                                   "next": now + self.poll_initial, "deadline": float("inf")})
            if reason == "human" and (claimed is None or runner_claim.is_recipient(
                    top, claimed[0], originating=claimed[1])):
                url = outcome.detail
                stops.ended(top, item, 0, [],
                            message=f"{item} is ready; a human merges its pull request: {url}",
                            next_step=f"Next: merge {url}")
        elif reason in ("repair", "dependency", "full_run"):
            self.clear_item_retry(key)
            entry: dict[str, Any] = {reason: outcome.detail, "deadline": float("inf")}
            if reason in ("repair", "dependency") and outcome.detail:
                entry.update(watch_branch=self._github_watch.item_branch(outcome.detail), next=now + self.poll_initial)
            self.update_poll(key, entry)
            if reason == "full_run":
                problem = outcome.message.splitlines()[0]
                stops.failure(top, f"{problem} Forge is waiting for a passing run.",
                              source="full_run", identity=problem)
        elif reason == "lock" or (reason == "progress" and outcome.detail in ("built", "batch")):
            self.clear_item_retry(key)
            if reason == "lock":
                self.lock_free_or_watch(top, item)
            self.pending_repos.add(top)
        elif reason == "network":
            self.retry_network(key, branch, proc.returncode, utc_now, outcome.message)
        elif reason in ("evidence", "checks"):
            self.schedule_item_retry(key, proc.returncode, [], now, message=outcome.message,
                                     evidence=reason == "evidence")
        else:
            stops.lift(top, item, keep_stop=True)
            self.clear_item_retry(key)
            self.quiet.add(key)
        return False

    def _collect_finished_children(self, now: float, utc_now: float) -> bool:
        merge_happened = False
        for key in list(self.running):
            proc, out_path, branch = self.running[key]
            if proc.poll() is None or (key in self.retries and now < self.retries[key]):
                continue
            top, item = key
            try:
                lines = self._collect_output(top, item, out_path)
            except OSError as exc:
                if exc.errno != errno.ENOSPC:
                    raise
                self.schedule_resource_retry(key, 1, [runner_dispatch._seam("_DISK_FULL", _DISK_FULL)], now)
                if key in self.quiet:
                    for store in (self.running, self.claimed_recoveries, self.answering):
                        store.pop(key, None)
                    self.running_ready.discard(key)
                continue
            self.pass_needed.add(top)
            self.running.pop(key)
            self.running_ready.discard(key)
            claimed = self.claimed_recoveries.pop(key, None)
            if self._handle_finished_child(key, proc, out_path, branch, lines, claimed, now, utc_now):
                merge_happened = True
        return merge_happened

    def _check_pause_gate(self, remembered: list[Path]) -> bool:
        with self.pause_path.open("ab") as gate:
            if not codex._try_lock(gate):
                self.events.watch_lock(self.pause_path, tag=("install",))
                active_items = [f"{top.name}: {item}" for top, item in self.running]
                if self.runner_info.get("paused") != active_items:
                    self._write_json(self.info_path, {**self.runner_info, "paused": active_items})
                    self.runner_info["paused"] = active_items
            else:
                try:
                    if "paused" in self.runner_info:
                        # Clear the acknowledgement before another installer can claim the gate.
                        self._write_json(self.info_path, {k: v for k, v in self.runner_info.items() if k != "paused"})
                        del self.runner_info["paused"]
                        self.pass_needed.update(remembered)
                finally:
                    codex._unlock(gate)
        return "paused" in self.runner_info

    def _poll_waiting_prs(self, now: float) -> bool:
        merge_happened = False
        for key in list(self.polling):
            top, item = key
            info = self.polling[key]
            with self.isolate_item_disk(key, now):
                if stops.stopped(top, item) or runner_dispatch._seam("_item_dropped", _item_dropped)(top, item) or now >= info["deadline"]:
                    self.update_poll(key, None)
                    self.clear_item_retry(key)
                    self.quiet.add(key)
                    self.pass_needed.add(top)
                    continue
                if info.get("branch") or info.get("watch_branch"):
                    pr_state, next_due = self.watches.poll(
                        top, item, now, due_at=info.get("next", 0.0), stop_on_closed="branch" in info)
                    if pr_state == "MERGED":
                        if "branch" in info:
                            self.record_merge(top, item)
                        else:
                            self.pass_needed.add(top)
                        merge_happened = True
                    elif pr_state == "CLOSED" and "branch" in info:
                        self.record_closed_pr(top, item)
                    else:
                        info["next"] = next_due
        return merge_happened

    def _promote_due_retries(self, now: float, utc_now: float) -> None:
        for key, due in list(self.retries.items()):
            if now >= due:
                self.retries.pop(key, None)
                self.pass_needed.add(key[0])
        for top, due in list(self.repo_retries.items()):
            if now >= due:
                self.repo_retries.pop(top, None)
                self.pass_needed.add(top)
                self.remote_scan_repos.add(top)
        for top, due in list(self.stop_retries.items()):
            if utc_now >= due:
                self.stop_retries.pop(top)
                self.pass_needed.add(top)
        for top, due in list(self.remote_checks.items()):
            if now >= due:
                self.remote_checks.pop(top, None)
                self.pass_needed.add(top)
                self.remote_scan_repos.add(top)

    def _finish_pass(self, remembered_set: set[Path], open_polling: bool, merge_happened: bool) -> int | bool | None:
        if merge_happened or (self.pass_needed & remembered_set):
            return True
        if not (self.running or self.polling or self.retries or self.repo_retries or self.stop_retries or self.pass_needed
                or self.pending_repos or self.remote_checks or open_polling):
            if runner_dispatch._seam("_wake_mtime", _wake_mtime)(self.wake_path) != self.last_wake or self.events.has_pending():
                return True
            for top in sorted(self.worked_repos):
                stops.summary(top, self.merged_by_repo.get(top, []))
            return 0
        return None

    def run_pass(self, arrived: set[Any]) -> int | bool | None:
        now = time.monotonic()
        utc_now = self.epoch + now
        remembered, remembered_set, open_polling, code_changed = self._sync_repos_and_events(arrived, now)
        cloud_send.kick_all(remembered)  # rows a worker spooled leave from here; does nothing unless connected
        merge_happened = self._collect_finished_children(now, utc_now)
        if self._check_pause_gate(remembered):
            return None
        if self._poll_waiting_prs(now):
            merge_happened = True
        self._promote_due_retries(now, utc_now)
        if not self.running and (code_changed or self.pass_needed) and runner_dispatch._seam("_source_mtime", _source_mtime)() != self.source_mtime:
            return runner_dispatch._seam("_RESTART", _RESTART)
        if self.pass_needed:
            live_entries = runner_dispatch._seam("machine", machine).entries()
            for top in remembered:
                if top not in self.pass_needed:
                    continue
                self.pass_needed.discard(top)
                if top in self.repo_retries:
                    continue
                self.pending_repos.discard(top)
                if self._scan_repo(top, live_entries, now, utc_now):
                    merge_happened = True
        return self._finish_pass(remembered_set, open_polling, merge_happened)

    def run(self) -> int:
        try:
            while True:
                arrived = self.events.begin_pass()
                try:
                    result = self.run_pass(arrived)
                except OSError as exc:
                    if exc.errno != errno.ENOSPC:
                        raise
                    next_due = self.disk.runner_wait(self.disk_top, time.monotonic())
                    if next_due is None:
                        self.disk.stop(None, 1, [runner_dispatch._seam("_DISK_FULL", _DISK_FULL)])
                        return 1
                    self.pass_needed.update(self.seen_repos)
                    self.events.wait(next_due)
                    continue
                if self.disk.runner_since is not None:
                    self.disk.runner_since = None
                    self.sync_disk_waits()
                if result is True:
                    continue
                if result is not None:
                    return result
                self.events.wait(None if "paused" in self.runner_info else self.watches.merge_deadline(
                    self._runner_events.next_deadline(
                        self.retries, self.repo_retries, self.stop_retries, self.remote_checks, self.polling, self.epoch)))
        finally:
            self.watches.close()
            self.events.close()
