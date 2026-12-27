"""Scheduled and nightly full-test run checks and shared GitHub response caching."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from forge.workflows import fullrun_ships, plan_records as story, repo_runtime as repo, time_records

Item = dict[str, Any]

FIX_PATH = ".factory/fixes/"


def _cached(top: Path, name: str, fetch: Any, *, stale: bool = False, seconds: float = 60) -> Any:
    """Serialize readers through the fetch and write, then let waiters reuse the answer."""
    from forge.state.locks import _one_at_a_time
    with ExitStack() as guard:
        try:
            guard.enter_context(_one_at_a_time(repo.forge_dir(top) / f"{name}.lock"))
        except OSError:
            pass  # A read-only Git directory must not prevent a view.
        return _read_cached(top, name, fetch, stale=stale, seconds=seconds)


def _read_cached(top: Path, name: str, fetch: Any, *, stale: bool, seconds: float) -> Any:
    cache = repo.forge_dir(top) / f"{name}.json"
    now = time_records.when(repo.now()) or datetime.now(timezone.utc)
    previous = None
    try:
        saved = json.loads(cache.read_text(encoding="utf-8"))
        previous = saved.get("data")
        at = time_records.when(saved.get("fetched_at"))
        if at and 0 <= (now - at).total_seconds() < seconds and "data" in saved:
            return saved["data"]
    except (OSError, ValueError, AttributeError):
        pass
    if not shutil.which("gh"):
        return previous if stale else None
    data = fetch(now)
    if data is None:
        return previous if stale else None
    temp = cache.with_name(f"{name}-{os.getpid()}.tmp")
    try:
        temp.write_text(json.dumps({"fetched_at": repo.now(), "data": data}), encoding="utf-8")
        os.replace(temp, cache)
    except OSError:
        pass  # A read-only Git directory must not prevent a view.
    finally:
        temp.unlink(missing_ok=True)
    return data


def _config(top: Path) -> Item:
    try:
        return repo.config(top)
    except repo.Refused:
        # Optional run notices must not hide next's unreadable-worktree report.
        return {}


def full_workflow(cfg: Item) -> str | None:
    """The workflow whose scheduled and manual runs are Forge's full test run, if the repo has one."""
    return cfg.get("full_suite_workflow") or ("forge.yml" if repo.test_place(cfg) == "ci" else None)


def nightly_full_run(top: Path, now: datetime) -> Item | None:
    """Show the current overdue nightly run and only trust GitHub's first-attempt receipt."""
    cfg = _config(top)
    if not fullrun_ships.fallback_eligible(top, cfg):
        return None
    now = now.astimezone(timezone.utc)
    slot = (now - timedelta(hours=3)).replace(hour=3, minute=0, second=0, microsecond=0)
    if now < slot + timedelta(minutes=30):
        return None
    end = slot + timedelta(days=1)
    branch = repo.default_branch(top)
    workflow = "forge.yml"
    period = f"{slot:%Y-%m-%dT%H:%M:%SZ}..{end:%Y-%m-%dT%H:%M:%SZ}"
    fallback = fullrun_ships.FALLBACK_PATH.rsplit("/", 1)[-1]
    recovery = "Check GitHub Actions. If no full test run appears, start the full test workflow there."

    def read_runs(name: str, event: str) -> list[tuple[datetime, int, Item]] | None:
        runs = []
        for page in range(1, 11):
            response = repo.run("gh", "api", f"repos/{{owner}}/{{repo}}/actions/workflows/{name}/runs",
                                "--method", "GET", "--raw-field", f"event={event}",
                                "--raw-field", f"branch={branch}", "--raw-field", f"created={period}",
                                "--raw-field", "per_page=100", "--raw-field", f"page={page}", cwd=top)
            if response.returncode:
                return None
            try:
                data = json.loads(response.stdout)
                rows = data.get("workflow_runs")
                count = data.get("total_count")
            except (ValueError, AttributeError):
                return None
            if (type(count) is not int or count < 0 or not isinstance(rows, list)
                    or len(rows) < min(100, max(0, count - (page - 1) * 100))):
                return None
            for row in rows:
                if not isinstance(row, dict):
                    return None
                at = time_records.when(row.get("created_at"))
                run_id = row.get("id")
                if (at is None or type(run_id) is not int or run_id <= 0
                        or not isinstance(row.get("head_branch"), str) or not isinstance(row.get("event"), str)):
                    return None
                if row["head_branch"] == branch and row["event"] == event and slot <= at < end:
                    runs.append((at, run_id, row))
            if count <= page * 100:
                return runs
        return None

    def valid_url(value: Any) -> str | None:
        if not isinstance(value, str) or not value.startswith("https://") or "\n" in value:
            return None
        return value

    def actions_url(run: Item | None = None) -> str | None:
        run_url = valid_url((run or {}).get("html_url"))
        if run_url and re.search(r"/actions/runs/\d+$", run_url):
            return re.sub(r"/actions/runs/\d+$", "/actions", run_url)
        response = repo.run("gh", "repo", "view", "--json", "url", "--jq", ".url", cwd=top)
        base = valid_url(response.stdout.strip()) if response.returncode == 0 else None
        return base.rstrip("/") + "/actions" if base else None

    def fetch(_now: datetime) -> Item:
        with ThreadPoolExecutor(3) as pool:
            scheduled = pool.submit(read_runs, workflow, "schedule")
            manual = pool.submit(read_runs, workflow, "workflow_dispatch")
            fallback_runs = pool.submit(read_runs, fallback, "schedule")
            reads = (scheduled.result(), manual.result())
            checks = fallback_runs.result()
        first = min(checks, key=lambda row: row[:2])[2] if checks else None
        confirmed_id = None
        pending = bool(first and first.get("run_attempt") == 1
                       and first.get("status") in ("queued", "in_progress", "waiting", "requested"))
        if first:
            response = repo.run("gh", "api",
                                f"repos/{{owner}}/{{repo}}/actions/runs/{first['id']}/attempts/1/jobs", cwd=top)
            try:
                jobs = json.loads(response.stdout).get("jobs") if response.returncode == 0 else None
                steps = [step for job in jobs if isinstance(job, dict)
                         for step in job.get("steps", []) if isinstance(step, dict)] if isinstance(jobs, list) else []
                confirmed_id = next((int(match[1]) for step in steps if step.get("conclusion") == "success"
                                     and isinstance(step.get("name"), str)
                                     and (match := re.fullmatch(r"Confirmed full run (\d+)", step["name"]))
                                     and int(match[1]) > 0), None)
            except (ValueError, AttributeError, TypeError):
                pass

        if not confirmed_id and any(reads):
            return {}
        actions = actions_url(first)
        if confirmed_id and actions:
            return {"title": "Nightly full test run started", "detail": "Forge confirmed the full test run.",
                    "url": f"{actions}/runs/{confirmed_id}", "link_label": "View the full test run"}
        notice = {"title": "Forge could not confirm the nightly full test run", "detail": recovery,
                  "url": actions, "link_label": "Open GitHub Actions"}
        if not confirmed_id and (first is None or pending) and all(rows is not None for rows in reads):
            notice["title"] = "Nightly full tests are overdue"
            if pending:
                notice["detail"] = "The fallback check is still running."
        return notice

    key = hashlib.sha256(f"{workflow}\0{branch}".encode()).hexdigest()[:12]
    return _cached(top, f"nightly-full-run-{key}-cache", fetch, seconds=60) or None


def full_run_repaired(top: Path, run: Item, why: str) -> bool:
    """Check for a repair that landed after this failure's run started."""
    started = time_records.when(run["created_at"])
    if not started:
        return False
    landed = story.landed_ref(top)
    paths = repo.git("log", "--first-parent", "--diff-filter=A", "--no-renames",
                     f"--since={started.isoformat()}", "--format=", "--name-only",
                     landed, "--", FIX_PATH, cwd=top).splitlines()
    url = run.get("url") or ""
    number = re.search(r"/actions/runs/([0-9]+)$", url)
    reference = rf"(?:\bGitHub run\s+|{re.escape(url.removesuffix(number[1]))}){number[1]}\b" if number else None
    for path in set(filter(None, paths)):
        fix = story.json_of(story.show(top, landed, path))
        reason = fix.get("why") or ""
        if fix.get("kind") == "fix" and (
                reason == why or reason.startswith(why + ": ")
                or reference and re.search(reference, f"{reason}\n{fix.get('done_when', '')}", re.IGNORECASE)):
            return True
    return False


def finished_full_run(top: Path, run: Item, *, strict: bool = False) -> Item | None:
    """The latest successful or failed attempt of a workflow run, including a full test run.
    With strict, an attempt GitHub cannot return raises ValueError with what GitHub said."""
    if run.get("conclusion") in ("success", "failure"):
        return run
    for attempt in range(run["run_attempt"] - 1 if type(run.get("run_attempt")) is int else 0, 0, -1):
        got = repo.run("gh", "api", f"repos/{{owner}}/{{repo}}/actions/runs/{run.get('id')}/attempts/{attempt}", cwd=top)
        try:
            conclusion, read = (json.loads(got.stdout).get("conclusion"), True) if got.returncode == 0 else (None, False)
        except (ValueError, AttributeError):
            conclusion, read = None, False
        if strict and not read:
            raise ValueError(got.stderr.strip() or got.stdout.strip() or "no readable answer")
        if conclusion in ("success", "failure"):
            return {**run, "conclusion": conclusion, "run_attempt": attempt, "earlier": True}
    return None


def run_failure(top: Path, run: Item, branch: str, *, full: bool) -> Item:
    def read(_now: datetime) -> Item | None:
        attempt = ["--attempt", str(run["run_attempt"])] if run.get("earlier") else []
        log = repo.run("gh", "run", "view", str(run["id"]), *attempt, "--log-failed", cwd=top, timeout=60)
        if log.returncode != 0:
            return None
        lines = log.stdout.splitlines()
        steps: dict[tuple[str, str], list[str]] = {}
        for line in lines:
            fields = line.split("\t", 2)
            if len(fields) == 3:
                job, step, message = fields
                steps.setdefault((job, step), []).append(message.partition(" ")[2])
        refusal = (f"The full run must use the latest commit on {branch}. Next: "
                   f"git switch {branch} && git pull, then forge test --full.")
        tests = sorted({found[1] for line in lines if (found := re.search(
            r"(?:FAILED|ERROR|-) (\S+?::[^\s\[]+(?:\[.*?\])?|\S+\.py)(?= - |$)", line))})
        # The generated result step repeats the suite's failure. Other failed steps
        # must account for themselves, even when gh omits step names.
        suite_steps = dict(steps)
        suite_steps.pop(("full-suite-result", "Report full test result"), None)
        unnamed_report = ("full-suite-result", "UNKNOWN STEP")
        report = suite_steps.get(unnamed_report, [])
        if "  FULL_RESULT: failure" in report and any('test "$state" = success' in line for line in report):
            del suite_steps[unnamed_report]
        return {"jobs": sorted({job for job, _ in steps}), "tests": tests,
                "outdated": bool(suite_steps) and not tests and all(
                    refusal in messages and not any(line.startswith("Full run command:") for line in messages)
                    for messages in suite_steps.values())}

    if type(run.get("id")) is int and type(run.get("run_attempt")) is int and run["run_attempt"] > 0:
        logged = _cached(top, f"run-{run['id']}-{run['run_attempt']}-full-result", read, seconds=math.inf)
    else:
        logged = read(datetime.now(timezone.utc)) if run.get("id") else None
    detail = logged or {"jobs": [], "tests": [], "outdated": False}
    return {**detail, "outdated": full and detail["outdated"]}


def replace_outdated_run(top: Path, run: Item) -> bool:
    """Remember a successful dispatch across calls, even before GitHub lists the replacement."""
    def dispatch(_now: datetime) -> bool | None:
        result = repo.run("gh", "workflow", "run", run["file"], "--ref", run["branch"],
                          cwd=top, timeout=60, retry_github=False)
        return True if result.returncode == 0 else None

    return bool(_cached(top, f"run-{run['id']}-replacement", dispatch, seconds=math.inf))


def failed_schedules(top: Path, *, refresh_outdated: bool = False) -> list[Item]:
    """Failed scheduled workflows and manual full runs on the default branch.
    Read each run list once and one log per failed workflow, kept ten minutes.
    The full run (`full_run`) is read from its own list, and its newest finished run decides."""
    branch = repo.default_branch(top)
    cfg = _config(top)
    workflow = cfg.get("full_suite_workflow") or "forge.yml"
    full = full_workflow(cfg)
    ways = ("schedule", "workflow_dispatch")
    fallback_file = fullrun_ships.FALLBACK_PATH.rsplit("/", 1)[-1]
    fetched = False

    def file_of(run: Item) -> str:
        return str(run.get("path") or run.get("workflow_id")).rsplit("/", 1)[-1].removesuffix("@" + branch)

    def fetch(now: datetime) -> list[Item] | None:
        nonlocal fetched
        fetched = True
        # ponytail: the newest 100 scheduled runs of all workflows; a frequent schedule can crowd out a daily one.
        # Separate query fields avoid cmd.exe interpreting an ampersand in a gh.cmd argument.
        def own(event: str) -> Any:
            return repo.run("gh", "api", f"repos/{{owner}}/{{repo}}/actions/workflows/{workflow}/runs",
                            "--method", "GET", "--raw-field", f"event={event}",
                            "--raw-field", f"branch={branch}", "--raw-field", "per_page=100", cwd=top)
        with ThreadPoolExecutor(3) as pool:
            manual_read = pool.submit(own, "workflow_dispatch")
            scheduled_read = pool.submit(own, "schedule") if full else None
            done = repo.run("gh", "api", "repos/{owner}/{repo}/actions/runs", "--method", "GET",
                            "--raw-field", "event=schedule", "--raw-field", f"branch={branch}",
                            "--raw-field", "per_page=100", cwd=top)
            lists = [read.result() for read in (manual_read, scheduled_read) if read]
        try:
            runs = json.loads(done.stdout).get("workflow_runs") if done.returncode == 0 else None
        except (ValueError, AttributeError):
            return None
        if not isinstance(runs, list) or not all(isinstance(run, dict) for run in runs):
            return None
        for read in lists:
            try:
                more = json.loads(read.stdout).get("workflow_runs", []) if not read.returncode else []
            except (ValueError, AttributeError):
                more = []
            if isinstance(more, list) and all(isinstance(run, dict) for run in more):
                runs += more
        # One entry per run: the full workflow's own lists repeat runs of the shared one.
        runs = list({run.get("id", id(run)): run for run in runs}.values())
        runs.sort(key=lambda run: run.get("created_at", ""), reverse=True)

        latest: dict[Any, Item] = {}
        outdated: dict[Any, Item] = {}
        active = set()
        for run in runs:  # newest first
            if file_of(run) == fallback_file:
                continue
            workflow_id = run.get("workflow_id")
            if workflow_id in latest:  # a newer run decided it: read no attempts for this one
                continue
            if full and file_of(run) == full and run.get("event", "schedule") not in ways:
                continue
            if run.get("status") in ("queued", "in_progress", "waiting", "pending", "requested"):
                active.add(workflow_id)
            if (run := finished_full_run(top, run)) is None:
                continue
            if full and file_of(run) == full and run["conclusion"] == "failure":
                run = {**run, **run_failure(top, run, branch, full=True)}
                if run["outdated"]:
                    outdated.setdefault(workflow_id, {**run, "replacement_active": workflow_id in active})
                    continue
            latest[workflow_id] = run

        def failure(run: Item) -> Item:
            detail = run if "outdated" in run else run_failure(top, run, branch, full=False)
            return {"workflow": str(run.get("name") or "workflow"), "branch": branch,
                    "event": run.get("event", "schedule"), "file": file_of(run),
                    "id": run.get("id"), "jobs": detail["jobs"], "tests": detail["tests"],
                    "outdated": detail["outdated"], "replacement_active": run.get("replacement_active", False),
                    "url": run.get("html_url"), "created_at": run.get("created_at")}
        with ThreadPoolExecutor(4) as pool:
            failed = list(pool.map(failure, [*outdated.values(),
                                           *(run for run in latest.values() if run["conclusion"] == "failure")]))
        return sorted(failed, key=lambda run: (run["workflow"], run["file"]))

    # The full run is part of the name: a changed setting reads GitHub again, and an earlier release's list is not reused.
    named = hashlib.sha256(f"{workflow}\0{full or ''}\0outdated".encode()).hexdigest()[:12]
    cache = f"failed-runs-{named}-cache"
    runs = _cached(top, cache, fetch, seconds=600) or []
    # Another checkout may have started the replacement since the cached list was read.
    if refresh_outdated and not fetched and any(run.get("outdated") for run in runs):
        runs = _cached(top, cache, fetch, seconds=0) or []
    return [{**run, "full_run": bool(full) and run["file"] == full and run["event"] in ways}
            for run in runs if "workflow" in run and run["file"] != fallback_file]
