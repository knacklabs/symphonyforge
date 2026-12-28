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
from forge.workflows import (
    close,
    codex_records as codex,
    doctor,
    event_log,
    ideas,
    land,
    land_outcome,
    lane_state as machine,
    merge,
    native_offer as native,
    nextstep,
    plan_records as story,
    repo_runtime as repo,
    runner_batch,
    runner_claim,
    runner_env,
    runner_log,
    runner_recovery,
    status_facts,
    stops,
    task_records as task,
    work_queue,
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
    _dependency_dropped,
    _item_dropped,
    _local_started,
    _lock_free,
    _log_append,
    _ready_for_human,
    _retry_wait,
    _source_mtime,
    _still_red,
    _wake_mtime,
)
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
from forge.workflows.runner_log import _TRANSIENT_HTTP, _transient
from forge.workflows.runner_loop import RunnerLoop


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



def _loop(wake_path: Path, info_path: Path, runner_info: dict[str, Any]) -> int:
    return RunnerLoop(wake_path, info_path, runner_info).run()
