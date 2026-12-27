"""Background runner: moves approved stories and started fixes to merge without an open chat."""
from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from forge import __version__
from forge.workflows import repo_runtime as repo
from forge.workflows import close, doctor, event_log, ideas, land, land_outcome, lane_state as machine, merge, nextstep, runner_batch, runner_claim, runner_log, runner_recovery, status_facts, stops, work_queue, workqueue
from forge.workflows import native_offer as native
from forge.workflows import task_records as task
from forge.workflows import codex_records as codex
from forge.workflows import plan_records as story

from forge.workflows import runner_env
from forge.workflows.runner_env import (
    _PREVIOUS_PIN,
    _SKIP_ENV,
    _allowed_repo,
    _child_cmd,
    _read_json,
    _runner_env,
    _spawn,
    _start_runner,
    _state_dir,
    _write_json,
    active,
    install_lock,
    resume_after_install,
    signal_wake,
    wake,
)
_POLL_INITIAL = 60.0
_POLL_CAP = 1800.0
_POLL_MAX_AGE = 86400.0
_DISK_RETRY = 300.0
_DISK_FULL = "No space left on device"
_UNPUBLISHED_PIN = re.compile(r"no version of symphony-forge==([\w.!+_-]+\b)")
from forge.workflows.runner_log import _TRANSIENT_HTTP, _transient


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
        _log_append(top, "".join(f"[{item}] {line}\n" for line in lines))
    return lines


def _wake_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def main() -> int:
    if os.environ.get("FORGE_BOX_GUEST"):
        return 0
    state_dir = _state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "runner.lock"
    with lock_path.open("ab") as lock:
        if not codex._try_lock(lock):
            return 0
        os.environ["FORGE_RUNNER"] = "1"
        info_path = state_dir / "runner.json"
        wake_path = state_dir / "runner.wake"
        info = codex.identity(os.getpid()) or {"pid": os.getpid()}
        try:
            result = _loop(wake_path, info_path, info)
        finally:
            try:
                info_path.unlink(missing_ok=True)
            except OSError:
                pass
            codex._unlock(lock)
    if result == _RESTART:
        _start_runner(Path.cwd())
        return 0
    return result


def _source_mtime() -> float:
    return max((_wake_mtime(path) for path in Path(__file__).resolve().parents[1].rglob("*.py")), default=0.0)


def _still_red(top: Path, item: str) -> bool:
    try:
        return bool(merge.red(top, item=item))
    except repo.Refused as error:  # GitHub did not answer: keep waiting and ask on the next pass
        _log_append(top, f"[runner] full run check failed: {error}\n")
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
    return _dependency_dropped(top, item)


class RunnerLoop:
    """State and phase helpers for the background runner loop."""

    def __init__(self, wake_path: Path, info_path: Path, runner_info: dict[str, Any]) -> None:
        from forge import github_watch, recovery as _recovery
        from forge.adapters import runner_events
        from forge.workflows import mainred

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
        self.disk = workqueue.DiskWaits(_DISK_FULL, _DISK_RETRY, _POLL_MAX_AGE,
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
        self.poll_initial = min(_POLL_INITIAL, self.remote_interval) if self.remote_interval_env is not None else _POLL_INITIAL
        self.poll_cap = min(_POLL_CAP, max(self.poll_initial * 4, self.remote_interval)) if self.remote_interval_env is not None else _POLL_CAP
        self.epoch = time.time() - time.monotonic()
        self.source_mtime = _source_mtime()
        self.last_wake = _wake_mtime(wake_path)
        self.pause_path = install_lock()
        self.previous_pin = os.environ.pop(_PREVIOUS_PIN, None)
        self.info_written = False
        self.disk_top = Path.cwd()
        self.repos_file = machine._repos_file()
        self.events = runner_events.EventWaiter()
        self.events.arm_runner(wake_path, self.repos_file, Path(__file__).resolve().parents[1],
                               on_error=lambda msg: _log_append(self.disk_top, msg))
        self.watches = github_watch.RunnerWatch(self.events, poll=self.poll_initial, max_poll=self.poll_cap, on_error=_log_append)

    def start_child(self, key: tuple[Path, str], proc: subprocess.Popen[bytes], out_path: Path, branch: str) -> None:
        self.running[key] = (proc, out_path, branch)
        self.events.watch_child(proc, tag=("child", *key))

    def lock_free_or_watch(self, top: Path, item: str, kind: str = "land") -> bool:
        if not _lock_free(top, item, kind):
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
        _write_json(self.info_path, self.runner_info)

    def sync_disk_waits(self) -> None:
        self.disk.sync(self.runner_info, self.info_path, self.resource_waits, _write_json)

    def clear_item_retry(self, key: tuple[Path, str]) -> None:
        self.retries.pop(key, None)
        self.attempts.pop(key, None)
        if (prev := self.resource_waits.pop(key, None)) and prev[0] == _DISK_FULL:
            self.sync_disk_waits()

    def schedule_repo_disk_retry(self, top: Path, now: float) -> None:
        self.disk.schedule_repo(top, now, self.repo_retries)
        self.sync_disk_waits()

    def schedule_resource_retry(self, key: tuple[Path, str], code: int, lines: list[str], now: float) -> bool:
        was_disk = self.resource_waits.get(key, ("",))[0] == _DISK_FULL
        status = self.disk.schedule_item(key, lines, now, self.resource_waits, self.retries,
                                         pin_pattern=_UNPUBLISHED_PIN, poll_initial=_POLL_INITIAL, poll_cap=_POLL_CAP)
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
            self.schedule_resource_retry(key, 1, [_DISK_FULL], now)

    def schedule_item_retry(self, key: tuple[Path, str], code: int, lines: list[str], now: float, *,
                            message: str = "", evidence: bool = False) -> None:
        top, item = key
        count = self.attempts.get(key, 0)
        if count < 2:
            if (prev := self.resource_waits.pop(key, None)) and prev[0] == _DISK_FULL:
                self.sync_disk_waits()
            self.attempts[key] = count + 1
            self.retries[key] = now + _retry_wait(count)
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
        if self.resource_waits.get(key, ("",))[0] == _DISK_FULL:
            self.clear_item_retry(key)
        count = stops.recovery(top, item).get("retry_count", 0)
        if count < 2:
            stops.retry(top, item, branch, stops._worktree(top, item), now + _retry_wait(count), count + 1)
        else:
            stops.ended(top, item, code, [], exhausted=True, message=message)
            self.quiet.add(key)

    def schedule_repo_retry(self, top: Path, now: float, problem: str) -> None:
        count = self.repo_attempts.get(top, 0)
        if count < 2:
            self.repo_attempts[top] = count + 1
            self.repo_retries[top] = now + _retry_wait(count)
        else:
            self.repo_retries.pop(top, None)
            self.repo_attempts.pop(top, None)
            stops.failure(top, f"Forge stopped retrying. {problem} Next: forge next",
                          source="repo_retry", identity=problem)
            self.events.note_self_write(stops._path(top))

    def fail_startable(self, top: Path, now: float, exc: Exception) -> None:
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            raise exc
        _log_append(top, f"[runner] startable failed: {exc}\n")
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
        if _item_dropped(top, item):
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
            _write_json(self.info_path, self.runner_info)
            self.info_written = True
        else:
            self.sync_disk_waits()

        repos_before = self._runner_events._stat_sig(self.repos_file)
        remembered = [top for top in machine.remembered() if _allowed_repo(top)]
        self.events.note_if_changed(self.repos_file, repos_before)
        remembered_set = self.events.sync_repos(
            self.seen_repos, remembered, self.remote_checks, self.woken, self.pass_needed, stops._path,
            on_error=_log_append,
        )
        self.pending_repos.intersection_update(remembered_set)
        self.pass_needed.intersection_update(remembered_set)
        if self.disk.prune(remembered_set):
            self.sync_disk_waits()
        open_polling = self.watches.sync_open_pulls(remembered, remembered_set, now)
        current_wake = _wake_mtime(self.wake_path)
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
                    _log_append(top, f"[runner] Could not publish owner stop for {item}: {exc}\n")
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
                _log_append(top, f"[runner] {problem}\n")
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
                lines = _collect_output(top, item, out_path)
            except OSError as exc:
                if exc.errno != errno.ENOSPC:
                    raise
                self.schedule_resource_retry(key, 1, [_DISK_FULL], now)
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
                    _write_json(self.info_path, {**self.runner_info, "paused": active_items})
                    self.runner_info["paused"] = active_items
            else:
                try:
                    if "paused" in self.runner_info:
                        # Clear the acknowledgement before another installer can claim the gate.
                        _write_json(self.info_path, {k: v for k, v in self.runner_info.items() if k != "paused"})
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
                if stops.stopped(top, item) or _item_dropped(top, item) or now >= info["deadline"]:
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

    def _fetch_and_reconcile_waits(
        self, top: Path, default: str, waiting_merge: list[tuple[Path, str]],
        unavailable: set[str], local_names: set[str], to_start: list[str],
        has_unblocked: bool, now: float, resumed: set[tuple[Path, str]],
    ) -> bool:
        check_dependencies = any("dependency" in self.polling[key] for key in waiting_merge)
        refs = [] if to_start or has_unblocked or top in self.tidy_needed or check_dependencies else [default]
        fetched = repo.run("git", "fetch", "-q", "origin", *refs, cwd=top)
        if fetched.returncode != 0:
            if _DISK_FULL in f"{fetched.stderr}{fetched.stdout}":
                raise OSError(errno.ENOSPC, _DISK_FULL)
            _log_append(top, f"[runner] git fetch failed: {fetched.stderr}{fetched.stdout}\n")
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
                      or _dependency_dropped(top, dependency)):
                    self.update_poll(key, None)
                    self.quiet.add(key)
                    unavailable.add(key[1])
            elif "full_run" in self.polling[key]:
                held.append(key)
        # One check per repo; a pass sends held parts back to their normal land run.
        if held and not _still_red(top, held[0][1]):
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
                        _child_cmd(["task", "start", item]), cwd=top,
                        env=_runner_env({"FORGE_RUNNER": "1"}),
                        stdin=subprocess.DEVNULL, capture_output=True, text=True,
                        encoding="utf-8", errors="replace")
                    combined = f"{done.stdout}{done.stderr}"
                    if combined:
                        _log_append(top, f"[task start {item}] {combined}")
                    if done.returncode == 0:
                        self.clear_item_retry(key)
                        self.worked_repos.add(top)
                    elif _DISK_FULL in combined:
                        self.schedule_resource_retry(key, done.returncode, combined.splitlines(), time.monotonic())
                        continue
                    elif _transient(combined):
                        if self.resource_waits.get(key, ("",))[0] == _DISK_FULL:
                            self.clear_item_retry(key)
                        start_retry = True
                        continue
                    else:
                        was_disk = self.resource_waits.get(key, ("",))[0] == _DISK_FULL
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
                    if _ready_for_human(top, item, tree, state):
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
                        log=_log_append)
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
                    proc, out_path = _spawn(top, item, tree=None if item in reserved else tree,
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
                    _log_append(top, f"[runner] Teammate recovery claim failed for {item}: {exc}\n")
                    claim_failed = f"Forge could not claim {item} for recovery."
                    continue
                if not candidate or not claim:
                    continue
                try:
                    proc, out_path = _spawn(top, item, extra_env={runner_claim.ENV: claim.to_json()})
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
                proc, out_path = _spawn(top, item, mode="plan", tree=tree, pin=source)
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
            _log_append(top, f"[runner] Could not check pull requests: {exc}\n")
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
            self.start_child((top, first), *_spawn(top, first, mode="batch", pin=payload), "batch")
        elif not batch.checking and not batch.landing:
            approved = next(iter(batch.members))
        merge_ready.difference_update(waiting)
        if batch:
            merge_ready = set(batch.members)
        return local, ordered, merge_ready, waiting, approved, batch, ci_ctx

    def _scan_repo(self, top: Path, live_entries: list[dict[str, Any]], now: float, utc_now: float) -> bool:
        merge_happened = False
        try:
            repo_pin = repo._pin((top / "forge.toml").read_text(encoding="utf-8"))
            if repo_pin not in (__version__, self.previous_pin):
                return False
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                self.schedule_repo_disk_retry(top, now)
            return False
        use_recovery = repo_pin == __version__
        elsewhere = remote_claim_wait = False
        try:
            try:
                stop_file = stops._path(top)
                stop_before = self._runner_events._stat_sig(stop_file)
                from forge.workflows import doctor; doctor.retain_local(top)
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
                _log_append(top, f"[runner] idea notice failed: {exc}\n")
            try:
                current, unstarted = work_queue.runner_current_parts(top)
            except Exception as exc:
                self.fail_startable(top, now, exc)
                return False
            forge_dir = repo.forge_dir(top)
            remote_scan = use_recovery and (wake or top not in self.recovered_repos or top in self.remote_scan_repos)
            scan = runner_recovery.scan_repo(
                top, use_recovery=use_recovery, remote_scan=remote_scan, quiet=self.quiet, forge_dir=forge_dir,
                attempts=self.attempts, retries=self.retries, now=now, retry_wait=_retry_wait, log=_log_append,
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
                                   and not _ready_for_human(top, item, tree, state)))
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
                    _log_append(top, f"[runner] tidy_finished failed: {exc}\n")
                self.tidy_needed.discard(top)
                local_items, refreshed_plans, pending_after = runner_recovery.refresh_after_tidy(
                    top, use_recovery=use_recovery, quiet=self.quiet, forge_dir=forge_dir,
                    attempts=self.attempts, retries=self.retries, now=now, retry_wait=_retry_wait, log=_log_append)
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
                if _DISK_FULL in detail:
                    raise OSError(errno.ENOSPC, _DISK_FULL) from exc
                _log_append(top, f"[runner] git fetch failed: {detail}\n")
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

    def _finish_pass(self, remembered_set: set[Path], open_polling: bool, merge_happened: bool) -> int | bool | None:
        if merge_happened or (self.pass_needed & remembered_set):
            return True
        if not (self.running or self.polling or self.retries or self.repo_retries or self.stop_retries or self.pass_needed
                or self.pending_repos or self.remote_checks or open_polling):
            if _wake_mtime(self.wake_path) != self.last_wake or self.events.has_pending():
                return True
            for top in sorted(self.worked_repos):
                stops.summary(top, self.merged_by_repo.get(top, []))
            return 0
        return None

    def run_pass(self, arrived: set[Any]) -> int | bool | None:
        now = time.monotonic()
        utc_now = self.epoch + now
        remembered, remembered_set, open_polling, code_changed = self._sync_repos_and_events(arrived, now)
        merge_happened = self._collect_finished_children(now, utc_now)
        if self._check_pause_gate(remembered):
            return None
        if self._poll_waiting_prs(now):
            merge_happened = True
        self._promote_due_retries(now, utc_now)
        if not self.running and (code_changed or self.pass_needed) and _source_mtime() != self.source_mtime:
            return _RESTART
        if self.pass_needed:
            live_entries = machine.entries()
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
                        self.disk.stop(None, 1, [_DISK_FULL])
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


def _loop(wake_path: Path, info_path: Path, runner_info: dict[str, Any]) -> int:
    return RunnerLoop(wake_path, info_path, runner_info).run()
