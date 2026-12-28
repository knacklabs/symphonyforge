"""Check status reading, observation, runner diagnosis, and failed-check recovery."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from forge.workflows import ci_pools, github_watch, repo_runtime as repo
from forge.workflows.merge_checks import (
    _action_job,
    _ask,
    _job_runtime_seconds,
    cancelled_at_limit,
    evidence_pending,
    matched_timeout_limit,
    timeout_limit,
    write,
)
from forge.workflows.refusals import CHECKS as REFUSALS

PASS, PENDING, RED, SKIPPED, QUEUED = "pass", "pending", "red", "skipped", "queued"


def own_runs(top: Path, item: str, sha: str) -> list[dict[str, Any]]:
    """Forge's own review runs on sha: forge.yml's pull_request_target run."""
    runs = _ask(top, item, ".workflow_runs", "repos/{owner}/{repo}/actions/runs", "--method", "GET",
                "--raw-field", "per_page=100", "--raw-field", f"head_sha={sha}")
    return [run for run in runs if run.get("event") == "pull_request_target"
            and str(run.get("path", "")).partition("@")[0] == ".github/workflows/forge.yml"]


def _no_start(top: Path, item: str, sha: str, branch: str) -> None:
    """Stop when GitHub could not start Forge's review run for this branch's head commit."""
    try:
        runs = _ask(top, item, ".workflow_runs", "repos/{owner}/{repo}/actions/runs", "--method", "GET",
                    "--raw-field", "per_page=100", "--raw-field", "event=pull_request_target",
                    "--raw-field", f"branch={branch}")
    except repo.Refused:
        return  # A failed side lookup must not end the wait; the check status itself still decides.
    if any(run.get("conclusion") == "startup_failure" and run.get("head_sha") == sha
           and str(run.get("path", "")).partition("@")[0] == ".github/workflows/forge.yml"
           for run in runs):
        repo.refuse(REFUSALS["no_start"])


def _tests_workflow(top: Path, item: str, sha: str, branch: str,
                    number: int, watch: github_watch.Subscription) -> dict[str, Any]:
    """An empty result keeps the tests wait pending until the workflow appears."""
    from forge.workflows import prcheck

    workflows = watch.rest(".workflow_runs", "repos/{owner}/{repo}/actions/runs", "--method", "GET",
                           "--raw-field", "per_page=100", "--raw-field", f"head_sha={sha}")
    matches = []
    for run in workflows:
        if (run.get("event") != "pull_request"
                or str(run.get("path", "")).partition("@")[0] != prcheck.WORKFLOW_PATH
                or run.get("head_sha") != sha
                or not all(isinstance(run.get(key), int) for key in ("id", "check_suite_id", "run_attempt"))):
            continue
        pulls = run.get("pull_requests") or []
        if pulls and not any(pr.get("number") == number for pr in pulls):
            continue
        if not pulls and run.get("head_branch") != branch:
            continue
        matches.append(run)
    return max(matches, key=lambda run: (run.get("run_number", 0), run.get("run_attempt", 1)), default={})


def _pool_states(top: Path, item: str, runs: list[dict[str, Any]], statuses: list[dict[str, Any]], *,
                 review_state: str | None = None,
                 workflows: list[dict[str, Any]] = ()) -> tuple[set[str], set[str], bool]:
    def fetch(field: str, endpoint: str) -> list[dict[str, Any]] | None:
        try:
            return _ask(top, item, field, endpoint, paginate=False)
        except repo.Refused:
            return None

    return ci_pools.pool_states(top, runs, statuses, fetch, review_state=review_state, workflows=workflows)


def _review_workflow(top: Path, item: str, run_id: str) -> dict[str, Any]:
    runs = _ask(top, item, "[.]", f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}")
    return runs[0] if runs else {}


def _retry_failed_review(top: Path, item: str, names: list[str],
                         seen: list[tuple[str, str]], statuses: list[dict[str, Any]]) -> str | None:
    from forge.workflows import prcheck

    failed = [i for i, (name, state) in enumerate(seen)
              if state in (RED, SKIPPED) and any(
                  name == want or name.startswith(want + " (") for want in names)]
    if len(failed) != 1:
        return None
    index = failed[0]
    first_status = len(seen) - len(statuses)
    if index < first_status or seen[index] != ("forge-pr-check", RED):
        return None
    status = statuses[index - first_status]
    run_link = re.search(r"/actions/runs/(\d+)(?:/job/\d+)?(?:\?|$)",
                         str(status.get("target_url", "")))
    if not run_link:
        return None
    run_id = run_link[1]
    workflow = _review_workflow(top, item, run_id)
    event = workflow.get("event")
    path = str(workflow.get("path", "")).partition("@")[0]
    if not ((event == "pull_request_target" and path == prcheck.WORKFLOW_PATH)
            or (event == "workflow_run" and path == prcheck.REVIEW_WORKFLOW_PATH)):
        return None
    if workflow.get("status") != "completed":
        receipt = repo.forge_dir(top) / "reruns" / f"{run_id}-1"
        return run_id if workflow.get("run_attempt") == 2 or receipt.is_file() else None
    if workflow.get("run_attempt") == 1 and workflow.get("conclusion") == "failure":
        def observed():
            try:
                current = _review_workflow(top, item, run_id)
            except repo.Refused:
                return None
            attempt, state = current.get("run_attempt"), current.get("status")
            if type(attempt) is int and state:
                return attempt > 1 or state != "completed"
            return None

        done = write(top, ("run", "rerun", run_id, "--failed"), observed, item,
                     "GitHub's restart of the review job",
                     receipt=repo.forge_dir(top) / "reruns" / f"{run_id}-1")
        if done is None or not done.returncode:
            return run_id
    return None


def _recover(top: Path, item: str, sha: str, names: list[str],
             runs: list[dict[str, Any]], seen: list[tuple[str, str]], *,
             workflow_run: dict[str, Any] | None = None) -> bool:
    # Ungrouped test timeouts keep their manual recovery, before any retry can start.
    _tests_timeout(top, item, sha, names, runs, seen, groups=False)
    recovered = _rerun_cancelled(top, item, sha, seen, runs, names, workflow_run=workflow_run)
    if not recovered:
        _tests_timeout(top, item, sha, names, runs, seen)
    return recovered


def _tests_timeout(top: Path, item: str, sha: str, names: list[str],
                   runs: list[dict[str, Any]], seen: list[tuple[str, str]], *, groups: bool = True) -> None:
    if "tests" not in names:
        return
    candidates = [(index, run) for index, run in enumerate(runs) if run.get("status") == "completed"
                  and run.get("conclusion") in ("timed_out", "cancelled")
                  and (run.get("name") == "tests"
                       or str(run.get("name", "")).startswith("tests (")
                       or groups and re.fullmatch(r"test group \d+ of \d+", str(run.get("name", ""))))]
    if not candidates:
        return
    limit = timeout_limit(top, sha)
    timed_out: dict[int, str] = {}
    for index, run in candidates:
        job = run if run.get("runner_id") or run.get("steps") else _action_job(top, item, run)
        seconds = _job_runtime_seconds(job) if job is not None else None
        if run["conclusion"] == "cancelled":
            if job is None or not cancelled_at_limit(
                    {**run, **job, "status": run["status"], "conclusion": "cancelled"}, limit):
                continue
        matched = matched_timeout_limit(seconds, limit)
        minutes = (matched if matched is not None else
                   limit if isinstance(limit, int) else
                   round(seconds / 60) if seconds is not None else None)
        timed_out[index] = f" after {minutes} minutes" if minutes is not None else ""
    if not timed_out:
        return
    ignored = set(timed_out)
    suites = {runs[index].get("check_suite", {}).get("id") for index in timed_out
              if re.fullmatch(r"test group \d+ of \d+", str(runs[index].get("name", "")))}
    if suites:
        # The generated tests aggregate fails when a group times out.
        ignored.update(index for index, run in enumerate(runs)
                       if run.get("name") == "tests" and run.get("conclusion") == "failure"
                       and run.get("check_suite", {}).get("id") in suites)
    # _seen lists check runs first, then commit statuses. Keep every independent
    # failure, including one from another workflow with the same check name.
    _pending(item, names, [entry for index, entry in enumerate(seen) if index not in ignored])
    repo.refuse(REFUSALS["timeout"], duration=next(iter(timed_out.values())), item=item)


def _rerun_cancelled(top: Path, item: str, sha: str, seen: list[tuple[str, str]],
                     runs: list[dict[str, Any]], names: list[str], *,
                     workflow_run: dict[str, Any] | None = None) -> bool:
    """Retry cancellations twice and test-only failures once, sharing run_attempt.
    A newer run of the same workflow and event takes precedence."""
    cancelled = [index for index, run in enumerate(runs)
                 if run.get("status") == "completed" and run.get("conclusion") == "cancelled"]
    groups = [index for index, run in enumerate(runs)
              if re.fullmatch(r"test group \d+ of \d+", str(run.get("name", "")))]
    failed = [index for index, run in enumerate(runs) if seen[index][1] == RED
              and (index in groups or run.get("name") == "tests")]
    retry_suites = {runs[index].get("check_suite", {}).get("id") for index in cancelled + failed}
    cancelled_suites = {runs[index].get("check_suite", {}).get("id") for index in cancelled}
    # A retry's dependent aggregate can show its earlier failure until the workflow ends.
    suites = {runs[index].get("check_suite", {}).get("id") for index in groups} - {None}
    retryable = [index for index in cancelled + failed
                 if runs[index].get("check_suite", {}).get("id") is not None]
    if not retryable:
        return False
    # _pending applies the required-check rule to skipped and neutral checks too.
    _pending(item, names, [entry for index, entry in enumerate(seen) if index not in retryable])
    workflows = ([workflow_run] if workflow_run is not None else
                 _ask(top, item, ".workflow_runs", "repos/{owner}/{repo}/actions/runs", "--method", "GET",
                      "--raw-field", "per_page=100", "--raw-field", f"head_sha={sha}"))
    decided: dict[Any, str | None] = {}
    waiting = ""
    for index in retryable:
        suite = runs[index].get("check_suite", {}).get("id")
        current = next((run for run in workflows if suite is not None and run.get("check_suite_id") == suite), None)
        if current is None or not isinstance(current.get("id"), int):
            continue  # Without its run, nothing can start it again: it stays red.
        if suite not in decided:
            newer = [run for run in workflows if run.get("workflow_id") == current.get("workflow_id")
                     and run.get("event") == current.get("event")
                     and (run.get("run_number") or 0) > (current.get("run_number") or 0)]
            decided[suite] = None
            attempt = current.get("run_attempt") or 1
            if newer:  # The newer run's own checks decide; until they finish, the check is not done.
                decided[suite] = PASS if all(run.get("status") == "completed" for run in newer) else PENDING
            elif current.get("status") != "completed":
                decided[suite] = PENDING  # A rerun is already going; GitHub keeps the run and counts attempts.
            else:
                run_id = str(current["id"])
                can_retry = ((attempt == 1 and (suite not in suites or suite in retry_suites))
                             or (attempt == 2 and suite in cancelled_suites))
                if can_retry:
                    late = ci_pools._restart(top, item, [run_id], attempt, tests_only=workflow_run is not None)
                elif ci_pools._interruption(top, run_id, exhausted_attempt=attempt, tests_only=workflow_run is not None):
                    waiting = "fresh GitHub checks for this revision are missing"
                    decided[suite], late = PENDING, "gh"
                else:
                    late = "gh"
                    if suite in suites and suite in retry_suites:
                        _pending(item, [], seen)
                if late and late != "gh":
                    waiting = "GitHub has not started the failed test jobs again"
                    decided[suite] = PENDING
                if not late:
                    if suite not in cancelled_suites:
                        print("Started the failed test jobs again once; waiting for them.", flush=True)
                    else:
                        print(f"Run {current['id']} was cancelled. Started it again; waiting for it.", flush=True)
                    decided[suite] = PENDING
        if decided[suite]:
            seen[index] = (seen[index][0], decided[suite])
    if waiting:
        _pending(item, names, seen)
        evidence_pending(item, waiting)
    return any(decided.values())


def _matches(name: str, names: list[str]) -> list[str]:
    return [want for want in names if name == want or name.startswith(want + " (")]


def _pending(item: str, names: list[str], seen: list[tuple[str, str]]) -> str:
    # A matrix job reports as "tests (ubuntu-latest)", and so on; each counts as its named
    # check, and every one must pass. Checks forge.toml doesn't name go by their own name.
    groups: dict[str, list[str]] = {want: [] for want in names}
    for name, state in seen:
        matches = _matches(name, names)
        if state == SKIPPED:
            state = RED if matches else PASS
        for want in matches or [name]:
            groups.setdefault(want, []).append(state)
    red, missing, pending = [], [], []
    for want, states in groups.items():
        if not states:
            missing.append(want)
        elif RED in states:  # failed, cancelled or timed out (a named one skipped too): red
            red.append(want)
        elif PENDING in states or QUEUED in states:
            pending.append(want)
    if red:
        repo.refuse(REFUSALS["red"], names=", ".join(red), item=item)
    return "; ".join([f"{name} has not reported" for name in missing]
                     + [f"{name} is still {'running' if PENDING in groups[name] else 'queued'}"
                        for name in pending])


def queued_reason(top: Path, sha: str, item: str = "", *, number: int | None = None, branch: str = "") -> str:
    """Doctor recovers queued runs, then diagnoses runner activity after five minutes."""
    now = datetime.fromisoformat(repo.now())
    queued = False
    queued_names = set()
    untimed_suites = set()
    checks = _ask(top, item, ".check_runs",
                  f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs?per_page=100")
    checks = [check for check in checks if check.get("head_sha", sha) == sha]
    if _cancel_superseded(top, item, checks, number=number, branch=branch):
        return ""
    for check in checks:
        if check.get("status") != "queued" or check.get("head_sha", sha) != sha:
            continue
        try:
            if datetime.fromisoformat(check["started_at"]) <= now - timedelta(minutes=5):
                queued = True
                queued_names.add(check.get("name", ""))
        except (KeyError, ValueError, TypeError):
            if suite := check.get("check_suite", {}).get("id"):
                untimed_suites.add(suite)
    if not queued and not untimed_suites:
        return ""
    since = now - timedelta(days=7)
    cutoff = since.isoformat(timespec="seconds").replace("+00:00", "Z")
    until = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    # Separate query fields avoid cmd.exe interpreting an ampersand in a gh.cmd argument.
    runs = _ask(top, item, ".workflow_runs",
                "repos/{owner}/{repo}/actions/runs", "--method", "GET",
                "--raw-field", "per_page=100", "--raw-field", f"created={cutoff}..{until}",
                paginate=False)
    # Queued checks may have no start time; their linked current workflow attempt has one.
    for run in runs[:100]:
        if run.get("check_suite_id") not in untimed_suites or run.get("status") != "queued":
            continue
        try:
            if since <= datetime.fromisoformat(run["run_started_at"]) <= now - timedelta(minutes=5):
                queued = True
                queued_names.update(check.get("name", "") for check in checks
                                    if check.get("status") == "queued"
                                    and check.get("check_suite", {}).get("id") == run["check_suite_id"])
        except (KeyError, ValueError, TypeError):
            pass
    if not queued:
        return ""
    cfg = repo.config(top)
    runners = {key: cfg[key] for key in ("runner", "test_runner") if cfg.get(key)}
    missing = {}
    started_labels = set()
    # One newest-first page of runs and one page of latest jobs per run bound the lookup.
    for run in runs[:100]:
        if run.get("conclusion") == "success":
            continue
        try:
            if not since <= datetime.fromisoformat(run["created_at"]) <= now:
                continue
        except (KeyError, ValueError, TypeError):
            continue
        jobs = _ask(top, item, ".jobs",
                    f"repos/{{owner}}/{{repo}}/actions/runs/{run['id']}/jobs?per_page=100",
                    paginate=False)
        if run.get("head_sha") == sha:
            # The matrix's result job and a single test job both appear as "tests".
            labels = {label.casefold() for job in jobs if job.get("status") == "queued"
                      and job.get("name") in queued_names for label in job.get("labels") or []}
            missing.update({key: runner for key, runner in runners.items() if runner.casefold() in labels})
        for job in jobs:
            if not job.get("runner_id"):
                continue
            try:
                if datetime.fromisoformat(job["started_at"]) <= now:
                    started_labels.update(label.casefold() for label in job.get("labels") or [])
            except (KeyError, ValueError, TypeError):
                pass
        if all(runner.casefold() in started_labels for runner in runners.values()):
            return ""
    # Keep the ordinary runner diagnosis when the sampled jobs supply no current labels.
    if not missing:
        missing = {"runner": cfg["runner"]}
    missing = {key: runner for key, runner in missing.items() if runner.casefold() not in started_labels}
    if not missing:
        return ""
    settings = ", ".join(f"{key} = {json.dumps(runner)}" for key, runner in sorted(missing.items()))
    return ("Checks have been queued for at least five minutes: likely missing runner; "
            "no matching job started in this repo's sampled non-successful runs from the "
            f"last seven days using {settings} in forge.toml")


def _cancel_superseded(top: Path, item: str, checks: list[dict[str, Any]], *,
                       number: int | None, branch: str, requested: set[int] | None = None) -> bool:
    """Recover only the selected PR's generated forge.yml concurrency groups."""
    suites = {check.get("check_suite", {}).get("id") for check in checks
              if check.get("status") == "queued"} - {None}
    if not suites or not (number or branch):
        return False
    if requested is None:
        requested = set()

    def belongs(run: dict[str, Any]) -> bool:
        # Never borrow identity from a commit-scoped check suite. Empty PR lists
        # are usable only with the selected PR's head branch, not its commit.
        prs = {pr.get("number") for pr in run.get("pull_requests") or []}
        return ((prs == {number} if prs else run.get("head_branch") == branch)
                and str(run.get("path", "")).partition("@")[0] == ".github/workflows/forge.yml")
    try:
        # Read active runs only, including old blockers outside doctor's history window.
        runs = {run["id"]: run for status in ("queued", "pending", "in_progress")
                for run in _ask(top, item, ".workflow_runs", "repos/{owner}/{repo}/actions/runs",
                                "--method", "GET", "--raw-field", "per_page=100",
                                "--raw-field", f"status={status}") if isinstance(run.get("id"), int)}
    except repo.Refused:
        return False  # Recovery is optional when GitHub cannot supply run identities.
    pending: dict[int, int] = {}
    for current in runs.values():
        if (current.get("check_suite_id") not in suites
                or not belongs(current)
                or current.get("status") not in ("queued", "pending")
                or current.get("event") not in ("pull_request", "pull_request_target")
                or not current.get("workflow_id") or not current.get("name") or not current.get("head_branch")
                or not isinstance(current.get("run_number"), int)):
            continue
        same = [run for run in runs.values()
                if belongs(run) and all(run.get(key) == current[key] for key in ("workflow_id", "event", "head_branch"))
                and (run.get("name") or "").casefold() == current["name"].casefold()
                and isinstance(run.get("run_number"), int)]
        if any(run["run_number"] > current["run_number"] for run in same):
            continue  # A stale head must not cancel runs on behalf of a superseded run.
        for run in same:
            if (run["run_number"] >= current["run_number"]
                    or run.get("status") not in ("queued", "pending", "in_progress")
                    or run["id"] in requested):
                continue
            done = repo.run("gh", "run", "cancel", str(run["id"]), cwd=top, timeout=60)
            if done.returncode == 0:
                requested.add(run["id"])
                pending[run["id"]] = current["id"]
            else:
                print(f"Could not cancel older run {run['id']}: {done.stderr.strip() or done.stdout.strip()}.",
                      flush=True)
    if pending:
        time.sleep(2)
    for run_id, current_id in pending.items():
        shown = repo.run("gh", "run", "view", str(run_id), "--json", "status", cwd=top, timeout=60)
        try:
            status = json.loads(shown.stdout).get("status") if shown.returncode == 0 else None
        except (ValueError, AttributeError):
            status = None
        if status in ("queued", "pending", "in_progress"):
            state = "in progress" if status == "in_progress" else "queued"
            print(f"Run {run_id} is still {state} after cancellation. "
                  "If needed, use GitHub's force-cancel endpoint: "
                  f"gh api -X POST repos/{{owner}}/{{repo}}/actions/runs/{run_id}/force-cancel", flush=True)
        elif status == "completed":
            print(f"Cancelled older run {run_id}. Waiting for run {current_id}.", flush=True)
        else:
            print(f"Requested cancellation of older run {run_id}. GitHub did not confirm its status.", flush=True)
    return bool(pending)


def observe(top: Path, item: str, sha: str, names: list[str], runs: list[dict[str, Any]]) -> None:
    """Record fresh GitHub evidence only. A cached reply cannot extend a vanished attempt."""
    at = repo.now()
    finished = repo.command_fact(("completed checks", item, sha), top, set)
    for run in runs:
        name = str(run.get("name"))
        grouped = "tests" in names and (name == "docs-check" or re.fullmatch(r"test group \d+ of \d+", name))
        if not run.get("id") or not (grouped or _matches(name, names)):
            continue
        # GitHub gives each rerun a new check run ID even when it omits run_attempt.
        # GitHub IDs can exceed the time record's limit for numeric counts and durations.
        check_id = str(run["id"])
        attempt = run.get("run_attempt") or run.get("attempt") or check_id
        identity = (check_id, attempt)
        if identity in finished:
            continue
        end = run.get("completed_at") if run.get("status") == "completed" else None
        if end:
            finished.add(identity)
        repo.record_event(top, item, "CI check observation", at=at, commit=sha,
                          check_id=check_id, attempt=attempt, required=True,
                          started_at=run.get("started_at"), completed_at=end)


def _status_runs(top: Path, item: str, sha: str, runs: list[dict[str, Any]],
                 statuses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """GitHub creates a new status ID for the result of a pending status."""
    latest = repo.command_fact(("commit statuses", item, sha), top, dict)
    previous = latest.copy()
    latest.clear()
    for row in statuses:
        if not row.get("id") or row.get("sha", sha) != sha:
            continue
        name = row.get("context")
        key = (name, row.get("target_url"))
        prior = previous.get(key)
        terminal = row.get("state") in ("success", "failure", "error")
        attempt = row.get("run_attempt") or row.get("attempt")
        start = row.get("started_at") or row.get("created_at")
        end = row.get("completed_at") or row.get("updated_at") or row.get("created_at")
        if prior and (prior["source"] == row["id"] or terminal and prior["status"] == "pending"):
            if not attempt or attempt == prior["attempt"]:
                attempt, start = prior["attempt"], prior["started_at"] or start
        elif name == "forge-pr-check" and terminal and start == end and not prior:
            # The generated workflow starts after tests and may post only its result.
            start = max((r["completed_at"] for r in runs if r.get("name") == "tests"
                         and r.get("status") == "completed" and r.get("completed_at")), default=start)
        latest[key] = {"id": f"status:{name}", "source": row["id"], "name": name,
                       "attempt": attempt or str(row["id"]), "started_at": start,
                       "status": "completed" if terminal else "pending", "completed_at": end}
    return list(latest.values())


def _seen(top: Path, item: str, sha: str, names: list[str], *,
          tests_run: dict[str, Any] | None = None, watch: github_watch.Subscription | None = None
          ) -> tuple[list[tuple[str, str]], list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Check outcomes on sha and the fields that show a run starting, ending or being replaced."""
    endpoint = f"repos/{{owner}}/{{repo}}/commits/{sha}"
    if tests_run == {}:
        return [], [], [], []
    def read(field: str, url: str) -> list[dict[str, Any]]:
        return watch.rest(field, url) if watch else _ask(top, item, field, url)

    # Every page: a failed matrix job on page two must still count.
    runs = read(".check_runs", f"{endpoint}/check-runs?per_page=100")
    fresh_runs = not watch or watch.fetched
    runs = [run for run in runs if run.get("head_sha", sha) == sha]
    if tests_run is not None:
        # Other workflows can report identical job names. The aggregate belongs to
        # this suite and its groups come from this attempt, including partial retries.
        suite = tests_run["check_suite_id"]
        runs = [run for run in runs if run.get("name") == "tests"
                and run.get("check_suite", {}).get("id") == suite]
        attempt = tests_run["run_attempt"]
        jobs = read(".jobs",
                    f"repos/{{owner}}/{{repo}}/actions/runs/{tests_run['id']}/attempts/{attempt}/jobs?per_page=100")
        # GitHub can still show the previous aggregate while a rerun starts.
        aggregate = next((job for job in jobs if job.get("name") == "tests"), None)
        if aggregate and aggregate.get("check_run_url"):
            runs = [run for run in runs if run.get("url") == aggregate["check_run_url"]
                    or str(run.get("id")) == aggregate["check_run_url"].rsplit("/", 1)[-1]]
        runs.extend({**job, "check_suite": {"id": suite}} for job in jobs
                    if re.fullmatch(r"test group \d+ of \d+", job.get("name", "")))
        statuses = []
    else:
        if fresh_runs:
            observe(top, item, sha, names, runs)
        statuses = read(".statuses", f"{endpoint}/status?per_page=100")
        status_runs = _status_runs(top, item, sha, runs, statuses)
        if not watch or watch.fetched:
            observe(top, item, sha, names, status_runs)
    if any(not entry.get(field) for entries, field in ((runs, "name"), (statuses, "context"))
           for entry in entries):
        repo.refuse(REFUSALS["not_green"], item=item, reason="GitHub reported no check name")
    snapshot = sorted(json.dumps([entry.get(field) for field in fields])
                      for entries, fields in (
                          (runs, ("id", "name", "status", "conclusion", "started_at", "completed_at")),
                          (statuses, ("id", "context", "state", "created_at")))
                      for entry in entries)
    seen = ([(str(run.get("name")), QUEUED if run.get("status") == "queued"
              else PENDING if run.get("status") != "completed"
              else PASS if run.get("conclusion") == "success"
              else SKIPPED if run.get("conclusion") in ("skipped", "neutral") else RED)
             for run in runs]
            + [(str(status.get("context")), {"success": PASS, "pending": PENDING}.get(
                status.get("state"), RED)) for status in statuses])
    return seen, snapshot, runs, statuses
