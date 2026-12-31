"""Cohesive tool, hook, CI, skill, and machine-report helpers for forge doctor."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from forge import __version__
from forge.workflows import checks, review
from forge.workflows import (
    agent_tools,
    antigravity,
    cloud_notices,
    cloud_send,
    codex,
    design_skills,
    init,
    lane_state as machine,
    quicktest,
    repo_runtime as repo,
    sync_output as sync,
)


def check_tools_and_auth(
    top: Path,
    cfg: dict[str, Any],
    *,
    fix: bool,
    workers: str,
    antigravity_selected: bool,
    on_codex: bool,
    on_claude: bool,
    install_map: dict[str, str],
    add: Callable[..., None],
) -> None:
    programs = {"codex": shutil.which(os.environ.get("CODEX_BIN") or "codex"),
                "claude": shutil.which("claude")}
    if (cfg["tools"] in programs and not programs[cfg["tools"]]
            and (not antigravity_selected or cfg["tools"] == "codex" and on_codex
                 or cfg["tools"] == "claude" and on_claude)):
        add(f"{cfg['tools']} is not installed or not on PATH.", install_map[cfg["tools"]])
    # Kits supply their own executables; their repair needs no standalone program.
    routes = agent_tools.setup_routes(cfg, workers=workers)
    sdk_routes = [driver for driver in routes if driver.private_sdk]
    sdk_failed: dict[str, str] = {}
    if fix and shutil.which("uv"):
        for driver in sdk_routes:
            if driver.health(reuse=False):
                try:
                    driver.install_sdk()
                except repo.Refused as refused:
                    sdk_failed[driver.family] = str(refused).partition("\nNext: ")[0]
    for tool in ("git", "gh", "uv"):
        if not shutil.which(tool):
            add(f"{tool} is not installed or not on PATH.", install_map[tool])
    if shutil.which("gh") and repo.run("gh", "auth", "status", cwd=top).returncode:
        add("gh is not signed in to GitHub.", "gh auth login")
    if on_claude and programs["claude"] and init.signed_in("claude", top) is False:
        add("Claude is not signed in.", "run claude and sign in")
    if on_codex and init.signed_in("codex", top) is False:
        add("Codex is not signed in.", "codex login")
    if antigravity_selected:
        if problem := agent_tools.tool("antigravity", cli=True).health():
            add(problem, antigravity.INSTALL)
        else:
            signed_in, reason = antigravity.signed_in(top)
            if signed_in is False:
                add("Antigravity is not signed in.", "run agy and sign in")
            elif signed_in is None:
                add(f"Forge could not check Antigravity's sign-in: {reason}.",
                    "run agy to check it, then forge doctor")
            if os.environ.get("SSH_CONNECTION"):
                signed_in, reason = antigravity.signed_in(top, mode=cfg.get("access", "auto"))
                if signed_in is False:
                    add("Antigravity's full profile for this checkout is not signed in.", reason)
                elif signed_in is None:
                    add(f"Forge could not check Antigravity's sign-in for this checkout: {reason}.",
                        "run agy to check it, then forge doctor")
    for driver in sdk_routes:
        if problem := sdk_failed.get(driver.family) or driver.health(reuse=False):
            add(problem)
    try:  # the reviewer close runs, at the version Forge pins
        review.helper()
    except repo.Refused as refused:
        add(str(refused).partition("\nNext: ")[0], install_map["autoreview"])


def _origin_rename_warning(top: Path) -> str | None:
    """Warn when origin points to a renamed GitHub repository; stay quiet on any lookup failure."""
    try:
        origin = repo.run("git", "remote", "get-url", "origin", cwd=top)
        if origin.returncode != 0:
            return None
        match = _GITHUB_ORIGIN.fullmatch(origin.stdout.strip())
        host = (match["url_host"] or match["ssh_host"]).lower() if match else ""
        if not match or host not in _GITHUB_HOSTS:
            return None
        slug = match["slug"]
        done = repo.run(
            "gh", "api", f"repos/{slug}", "--hostname", "github.com", "--jq", ".full_name",
            cwd=top, timeout=10,
        )
    except (OSError, subprocess.SubprocessError, repo.Refused):
        return None
    full_name = done.stdout.strip()
    if done.returncode != 0 or not _REPO_SLUG.fullmatch(full_name):
        return None
    if full_name.casefold() == slug.casefold():
        return None
    if match["scheme"]:
        scheme = match["scheme"]
        userinfo = "git@" if scheme == "ssh" else ""
        prefix = f"{scheme}://{userinfo}{host}{match['port'] or ''}/"
    else:
        prefix = f"git@{host}:"
    canonical_url = f"{prefix}{full_name}{match['suffix']}"
    return (
        f"origin points to the renamed GitHub repository {slug}; "
        f"its current name is {full_name}. "
        f"Update it with: git remote set-url origin {canonical_url}"
    )


_GITHUB_ORIGIN = re.compile(
    r"^(?:(?P<scheme>https?|ssh)://(?:[^/@]+@)?(?P<url_host>[^/:@]+)(?P<port>:[0-9]+)?/"
    r"|[^@/:]+@(?P<ssh_host>[^/:@]+):)"
    r"(?P<slug>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?P<suffix>(?:\.git)?/?)$"
)
_REPO_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GITHUB_HOSTS = frozenset({"github.com", "ssh.github.com"})


def check_host_hooks_and_ci(
    top: Path,
    cfg: dict[str, Any],
    *,
    wanted: dict[str, str],
    install: str,
    bare_path: str,
    samples: dict[str, dict[str, Any]],
    forge_hooks_fn: Callable[[str], list[tuple[str, str]]],
    prs_fn: Callable[..., Any],
    add: Callable[..., None],
) -> str:
    if not shutil.which("sh"):
        add("sh isn't on PATH, so no host hook can run.", "install Git, which brings sh, and put it on PATH")
    elif wanted and sync.read(top / sync.LAUNCHER) != wanted.get(sync.LAUNCHER):
        add(f"doctor didn't run the host hooks, because {sync.LAUNCHER} differs from what forge sync writes.")
    else:
        env = {**os.environ, "PATH": bare_path} if os.name != "nt" else None  # Windows has no /usr/bin
        bare = f" when run with PATH={bare_path}" if env else ""
        checked: dict[tuple[str, str], subprocess.CompletedProcess[str]] = {}
        for rel in sync.HOSTS:
            generated = set(forge_hooks_fn(wanted.get(rel, "")))
            for event, command in forge_hooks_fn(sync.read(top / rel)):
                if (event, command) not in generated:
                    continue
                key = (event, command)
                if key not in checked:
                    payload = {"session_id": "forge-doctor", "cwd": str(top), "hook_event_name": event,
                               **samples.get(event, {})}
                    checked[key] = subprocess.run(
                        [shutil.which("sh") or "sh", "-c", command], cwd=top,
                        input=json.dumps(payload), capture_output=True, text=True,
                        encoding="utf-8", errors="replace", env=env,
                    )
                done = checked[key]
                if done.returncode:
                    said = (done.stderr.strip() or "it printed nothing").splitlines()
                    fix_step = next((line[6:] for line in said if line.startswith("Next: ")), install)
                    add(f"The {event} hook in {rel} fails with exit code {done.returncode}{bare}: {said[0]}", fix_step)
    if cfg["test_place"] == "ci" and not cfg["checks"]:
        add("forge.toml names no checks, so close has nothing to wait for.",
            "ask your agent to set checks in forge.toml")
    if shutil.which("gh"):
        from forge.workflows import citime
        if warning := citime.warning(top):
            print(f"- Warning: {warning}")
        if warning := _origin_rename_warning(top):
            add(warning, None)
        prs = prs_fn(top, repo.current_branch(top), "--json", "headRefOid,state,number,headRefName")
        for pr in prs if isinstance(prs, list) else []:
            if not isinstance(pr, dict) or pr.get("state") != "OPEN" or not pr.get("headRefOid"):
                continue
            try:
                if reason := checks.queued_reason(top, pr["headRefOid"], number=pr.get("number"),
                                                  branch=pr.get("headRefName") or ""):
                    add(reason, "make a matching runner available or correct the setting in forge.toml, "
                        "then run forge sync only if you change the runner setting")
            except repo.Refused as error:
                add(str(error).partition("\nNext: ")[0], "check gh auth status and GitHub access, "
                    "then run forge doctor")
    protection = (
        repo.run("gh", "api", f"repos/{{owner}}/{{repo}}/branches/{repo.default_branch(top)}/protection", cwd=top)
        if shutil.which("gh") else None
    )
    plan_note = (
        init.skipped(repo.default_branch(top), cfg["checks"])
        if protection and init.no_protection_plan(protection) else ""
    )
    if protection and (protection.returncode == 0 or "Branch not protected" in protection.stdout + protection.stderr):
        try:
            required = json.loads(protection.stdout).get("required_status_checks") or {}
            protected = {entry["context"] for entry in required.get("checks") or []
                         if isinstance(entry, dict) and isinstance(entry.get("context"), str)}
            protected.update(name for name in required.get("contexts") or [] if isinstance(name, str))
        except (ValueError, AttributeError):
            protected = set()
        if protected != set(cfg["checks"]):
            add(
                "forge.toml checks differ from branch protection's required checks: "
                f"Forge names {', '.join(sorted(cfg['checks'])) or 'none'}; protection "
                f"requires {', '.join(sorted(protected)) or 'none'}.",
                "ask your agent to reconcile checks in forge.toml with branch protection",
            )
    if "python -m forge.fasttest" in cfg["fast_test"]:
        add("fast_test still runs python -m forge.fasttest in the client's environment.",
            'replace it with fast_test = "forge test --pytest {base}" in forge.toml')
    if not cfg["test"] and not repo.sample_data(top, cfg):
        add("forge.toml has no test command.", "ask your agent to set test in forge.toml, then run forge sync")
    elif cfg["test_place"] == "ci" and "tests" in cfg["checks"]:
        workflow = sync.read(top / sync.WORKFLOW_PATH)
        tests_job = re.search(r"^  tests:\n(.*?)(?=^  [\w-]+:\n|\Z)", workflow, re.M | re.S)
        tests_job = tests_job[1] if tests_job else ""
        if "forge test --change" not in tests_job:
            add(f"The tests check in {sync.WORKFLOW_PATH} does not run forge test --change.")
    return plan_note


def check_codex_trust_and_skills(
    top: Path,
    cfg: dict[str, Any],
    *,
    workers: str,
    on_codex: bool,
    codex_trust_fn: Callable[[Path, Path], tuple[bool, str]],
    repair: str,
    install_map: dict[str, str],
    add: Callable[..., None],
) -> tuple[bool, str]:
    codex_config = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    trusted, trust = codex_trust_fn(top, codex_config)
    if on_codex and not trusted:
        add("Codex doesn't trust this project, so it would skip Forge's hooks and the "
            "project's Codex settings.", trust)
    skills = {"claude": [Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"), top / ".claude"],
              "codex": [codex_config.parent, Path.home() / ".agents", top / ".codex", top / ".agents"],
              "antigravity": [Path.home() / ".gemini/config", Path.home() / ".gemini/antigravity-cli",
                              Path.home() / ".gemini", top / ".agents", top / ".codex"]}
    hosts = [host for host in skills if cfg["tools"] == host or cfg["tools"] == "both"
             and (workers in (host, "split") or shutil.which(host))
             or host == "antigravity" and workers == "antigravity"]
    client_hosts = set(hosts) & {"claude", "codex"} if cfg["repo"] == "client" else set()
    required = design_skills.required(top) if client_hosts else ()
    legacy: tuple[str, ...] = ()
    if set(hosts) - client_hosts:
        package = top / "package.json"
        packages = json.loads(sync.read(package)) if package.is_file() else {}
        dependencies = {**packages.get("dependencies", {}), **packages.get("devDependencies", {})}
        if (any((top / path).is_file() for path in design_skills.WEB_FOLDERS)
                or design_skills.WEB_DEPS.intersection(dependencies)):
            legacy = ("impeccable", "emil-design-eng")
    for host in hosts:
        for skill in required if host in client_hosts else legacy:
            if not any((folder / "skills" / skill / "SKILL.md").is_file() for folder in skills[host]):
                add(f"{skill} is required for UI work but isn't installed where the "
                    f"{host} worker reads skills.", repair if host in client_hosts else install_map[skill])
    return trusted, trust


def print_doctor_report(
    top: Path,
    cfg: dict[str, Any],
    *,
    rows: list[tuple[str, str | None]],
    item: Any,
    on_codex: bool,
    trusted: bool,
    trust: str,
    plan_note: str,
    compared: str,
) -> list[tuple[str, str | None]]:
    for line in codex.tidy(top):
        print(f"- {line}")
    for problem, fix_step in rows:
        print(f"- Warning: {problem}" if fix_step is None else f"- {problem}\n  Fix: {fix_step}")
    blocking = [(problem, fix_step) for problem, fix_step in rows if fix_step is not None]
    if local := cfg.get("local"):
        entries = [(kind, table) if "model" in table else (f"{kind}.{tool}", entry)
                   for kind, table in local.get("models", {}).items()
                   for tool, entry in ([("", table)] if "model" in table else table.items())]
        print(f"- Note: {repo.LOCAL} overrides " + ", ".join(
            [f"{key} = {local[key]}" for key in ("tools", "workers", "boxes") if key in local]
            + [f"models.{name} ({', '.join(f'{key} {value}' for key, value in entry.items())})"
               for name, entry in entries]) + ".")
    if plan_note:
        print(f"- Note: {plan_note}")
    if cloud_send.ended():
        print(f"- Note: {cloud_send.ENDED}")
    if cloud_note := cloud_notices.doctor_note(top):
        print(f"- Note: {cloud_note}")
    quicktest.combined_note(top, cfg)
    quicktest.suggest(top, cfg)
    quicktest.faster_checks(top)
    if cfg["fast_test"]:
        print(f"- Note: change tests use fast_test ({cfg['fast_test']}) instead of test, with {{base}} as "
              "the merge base with the default branch" + (". The pull request's tests check runs related tests. "
              "The nightly full run covers the rest"
              if cfg["test_place"] == "ci" else "") + ".")
    if on_codex:
        print("- Note: when Codex asks you to approve Forge's hooks, approve them; Forge can't see whether you did.")
    elif cfg["tools"] == "both" and not trusted:
        print("- Note: Codex runs this repo's hooks only in a project it trusts, and it doesn't "
              f"trust this one yet.\n  Fix: {trust}")
    if blocking:
        if compared:
            print(compared)
    else:
        print(f"Everything {'checks' if trusted or cfg['tools'] != 'both' else 'else checks'} out for Forge {cfg['version']}.")
        print(compared)
    cores = getattr(os, "process_cpu_count", os.cpu_count)() or 2
    runners = machine.busy_runners()
    budget = machine.half_cores(runners)
    print(f"This machine: {cores} cores, so {budget} agents at once and "
          f"{machine.test_slots(runners)} test processes shared by all runs.")
    memory = machine.memory()
    free = memory["available_bytes"]
    available = "unknown" if free is None else f"{free / 1e9:.1f} GB"
    print(f"Memory: {available} free, floor {machine.memory_floor(memory) / 1e9:.1f} GB.")
    tests = [run for run in machine.entries() if run["kind"] == "test"]
    processes = machine.test_allocation(tests)
    print(f"Test processes in use: {processes}. Busy runners: {runners} ({runners} cores reserved).")
    for run in tests:
        if "processes" not in run:
            print(f"Older-release test run: {run.get('title') or run.get('item') or run['repo_name']}; "
                  f"counts as {machine.half_cores(0)} test processes.")
    if os.name != "nt":
        ps = repo.run("ps", "-axo", "command=")
        if ps.returncode == 0 and re.search(
                r"^(?:\S*/)?Runner\.Listener(?:\s|$)|"
                r"^(?:(?:\S*/)?(?:bash|sh|dash|zsh)\s+)?(?:\S*/)?actions-runner/run\.sh(?:\s|$)",
                ps.stdout, re.M):
            print("- Warning: a GitHub Actions self-hosted runner runs on this machine. "
                  "Its CPUs count against Forge's load limit.")
    if on_codex:
        fast = {"needed": "on for every fix, after the first repair round, or when other planned work waits",
                "off": "off", "always": "always on"}[cfg["codex_fast"]]
        from forge.workflows import event_log
        history = event_log.read(top)
        last = next((row for row in reversed(history) if row.get("event") == "codex speed"), None)
        said = ("" if last is None else " The last Codex turn ran with Fast."
                if last["tier"] not in (None, "default") and last["tier"] == last["requested_tier"] else
                " Codex reported a different speed from the one Forge requested."
                if last["tier"] not in (None, "default") else
                " Codex did not report the last turn's speed." if last["tier"] is None else
                " The last Codex turn wanted Fast, but Codex reported normal speed."
                if last.get("fast_wanted") and last["requested_tier"] != "default" else
                " The last Codex turn ran at normal speed.")
        if last and last.get("fast_wanted") and last["requested_tier"] == "default":
            said = f" The last Codex turn wanted Fast, but {last['model']} doesn't offer it." + said
        print(f"- Codex Fast: {fast}; models without Fast run normally.{said}")
    claude = shutil.which("claude")
    version = None
    if claude:
        try:
            checked = subprocess.run([claude, "--version"], cwd=top, input="", capture_output=True,
                                     text=True, encoding="utf-8", errors="replace", timeout=30)
            if checked.returncode == 0:
                version = re.search(r"(\d+)\.(\d+)\.(\d+)", checked.stdout)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if not version or tuple(map(int, version.groups())) < (2, 1, 287):
        print("- Warning: Claude Code is missing or older than v2.1.287; upgrade Claude Code to use the Forge pane.")
    from forge.workflows import host_access
    print(host_access.report(top, cfg, item))
    return blocking
