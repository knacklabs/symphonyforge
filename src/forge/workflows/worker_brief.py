"""Worker brief assembly, approval checks, change summaries, and related-test discovery."""
from __future__ import annotations

import json
import re
from pathlib import Path
from string import Template
from typing import Any

from forge.workflows import codex, design, read_notes, repo_runtime as repo, run_records, story, task
from forge.workflows.agent_tools import (
    CONVENTIONS as CONVENTIONS,
    WORKER_REFUSALS as REFUSALS,
)
from forge.workflows.repo_runtime import git, refuse

HERE = Path(__file__).resolve().parent.parent
TEST_PATHS = repo.TEST_PATHS
REVIEW_LOOP = (
    "A fix gets one full review. A story part gets up to two. Ordinary open findings become named follow-ups at the limit. "
    "Repair an open P0 or required finding in the first round. If either remains open after the second review, wait for the owner's choice of one more round, split or accept. "
    "From round two, new blocking P1 `Simpler:` findings also stay open and wait for the owner's choice at the review limit. "
    "When repairing a finding, choose the smallest sufficient fix and reuse any existing helper named in the finding (or explain in the commit why the existing path cannot cover the case) rather than building a larger custom subsystem. "
    "If close applied the owner's policy for a lower required finding, complete that repair round. "
    "At the cold-read limit, open story notes become checks the builders must prove. "
    "A spec or decision keeps them as accepted risks.")
LIVE_RUN = ("Before review round two, run the real flow once (not tests or stubs). "
            "Add `Live run: <what you ran> - <what you saw>` to your `Functional check:` paragraph.")
RELATED_TEST_LIST_LIMIT = 2_000
SETTINGS = ("Workers never edit `forge.toml`. Never edit it even temporarily. It belongs to the "
            "coordinator, through a settings fix the owner asked for. Report a needed settings "
            "change in your last message instead. To run an extra suite, run its command directly "
            "alongside `forge test`.")
SETTINGS_ALLOWED = ("This item's Done-when names `forge.toml`. Edit only the named settings in "
                    "`forge.toml` and nothing else there. To run an extra suite, run its command "
                    "directly alongside `forge test`.")
START_HERE = ("Do not read the coordinator guide (the forge skill's `SKILL.md`): this brief has "
              "everything a worker needs. Start from the files and tests this brief names and "
              "search only affected paths through callers, callees, config, schemas and tests. "
              "Do not use `forge next` to choose work: it guides the coordinator across all items. "
              "Run it when this brief needs it. "
              "If this round has no failed checks or open findings, complete this brief; "
              "do not ask which failure or finding to fix.")
FILE_OWNERSHIP = ("Do not change a file that another open task's Scope owns. "
                  "Leave it and name it in your handback. "
                  "This restriction excludes paths with a segment named tests, test, __tests__ or spec. "
                  "These test paths can be shared. Parts can also share these exact coordinator guide paths: "
                  + ", ".join(sorted(task.COORDINATOR_GUIDES)) + ".")
STORY_FILES = "Never delete story-level files, such as design images, to keep a part narrow."

sample_proof = run_records.sample_proof
commit_nudge = run_records.commit_nudge
design_context = design.design_context


def _approval(key: str, item: str, top: Path) -> str:
    """The story's approval, read from its own branch, where approvals are committed, else from the
    default branch once that branch is gone; refused when the story's record has none, when the
    approved part of the story doc changed since, until it is approved again, and when the
    checkout's own story doc, which the brief is made from, isn't the approved one."""
    doc = f"plans/{key}.md"
    base = f"story/{key}"
    # Only a gone branch falls back: a doc deleted on the branch refuses below as a change.
    if repo.run("git", "rev-parse", "--verify", "-q", f"{base}^{{commit}}").returncode:
        base = task.main_ref()
    state = task.show(base, repo.state_path(key))
    approved = (json.loads(state or "{}").get("approval") or {}).get("hash")
    if not approved:
        refuse(task.REFUSALS["not_approved"], key=key)
    if approved != task.approval_hash(task.show(base, doc) or ""):
        refuse(task.REFUSALS["changed"], key=key)
    # The story's own worktree holds the doc its next approval reads, uncommitted edits included.
    planning = story.stories_here(top).get(key)
    if planning and approved != task.approval_hash(story._text(planning / doc)):  # pyright: ignore[reportPrivateUsage] # reuse story text reader
        refuse(task.REFUSALS["changed"], key=key)
    if approved != task.approval_hash(story._text(top / doc)):  # pyright: ignore[reportPrivateUsage] # reuse story text reader
        if design.kept_plan(top, key) != story._text(top / doc):  # a design part's redraw keeps the approval
            refuse(REFUSALS["brief"], item=item, key=key, top=top, base=base, doc=doc)
        return task.approval_hash(story._text(top / doc)) or approved
    return approved


def _changes(top: Path, start: str) -> tuple[str, set[str]]:
    """Return the turn summary and changed paths, including untracked files and both sides of renames."""
    if repo.run("git", "cat-file", "-e", f"{start}^{{commit}}", cwd=top).returncode:
        start = git("hash-object", "-w", "-t", "tree", "--stdin", cwd=top)
        commits = "The previous commit is unavailable, so the list covers the entire checkout."
    else:
        commits = git("log", "--oneline", f"{start}..HEAD", cwd=top) or "None."
    files = repo.checkout_changes(top, start)
    paths = {path for line in files.splitlines() for path in line.split("\t")[1:]}
    return (f"\n## Since your last turn\n\nThe new commits:\n\n{commits}\n\nChanged files in "
            "the checkout since your last turn ended, new files included:\n\n"
            f"```text\n{files}```\n"), paths


def _existing_tests(top: Path, item: str, scope: list[str]) -> str:
    """The checkout's test files that name a Scope file or folder, listed for the brief."""
    # ponytail: a whole-word match on each entry's last plain name (`board` for `web/board.py`), so
    # a common name such as `index` lists more tests than it should; match imports if that's noisy.
    names = sorted({Path(plain[-1]).stem for entry in scope
                    if (plain := [p for p in Path(entry).parts if not set(p) & set("*?[")])})
    patterns = [arg for name in names for arg in ("-e", name)]
    found = repo.run("git", "grep", "-l", "-w", "-F", *patterns, "--", *TEST_PATHS,
                     cwd=top).stdout.splitlines() if names else []
    listed = ", ".join(f"`{path}`" for path in found)
    if len(listed) > RELATED_TEST_LIST_LIMIT:
        path = codex._item_file(top, item, ".related-tests.txt", "Build")
        path.write_text("\n".join(found) + "\n", encoding="utf-8")
        return f"{len(found)} files listed in `{path.as_posix()}`"
    return listed or "none found"


def _brief(match: re.Match[str], top: Path, state: dict[str, Any],
           findings: list[dict[str, Any]], failing: list[tuple[str, str]],
           note: str | None = None, question: str | None = None,
           round_number: int = 1, changes: tuple[str, set[str]] | None = None) -> tuple[str, str]:
    """The brief from templates/brief.md, where `<!-- if NAME -->` blocks stay only when NAME is
    on, and its subject: the task's name, or the fix's why."""
    on: set[str] = set()
    design_text = ""
    untyped_fix = False
    settings_text = SETTINGS_ALLOWED if task.settings_allowed(match[0], top, state) else SETTINGS
    values: dict[str, str] = {
        "settings": settings_text,
        "test_step": "{forge-test-step}",
        "checkout": top.resolve().as_posix(),
        "start_here": START_HERE,
        "file_ownership": FILE_OWNERSHIP,
        "story_files": STORY_FILES,
        "review_loop": REVIEW_LOOP,
        "live_run": LIVE_RUN,
        "handover": (HERE / "templates" / "handover.md").read_text(encoding="utf-8").strip(),
        "delegation": (HERE / "templates" / "delegation.md").read_text(encoding="utf-8").strip()}
    if note is not None:
        on.add("coordinator")
        values["coordinator"] = note
    if question:
        on.add("answer")
        values.update(question=question, answer=note or "")
    if match["task"]:
        text = (top / "plans" / f"{match['key']}.md").read_text(encoding="utf-8")
        design_text = text
        doc, parsed = task.sections(text), story.parse(text)
        row = task.rows(doc).get(match["task"], {})
        covers = {int(n) for n in re.findall(r"\d+", row.get("Covers", ""))}
        subject = row.get("Name", "")
        moving = re.search(r"^New moving parts:.*", doc.get("Tasks", ""), re.M | re.S)
        on.add("task")
        facing = row.get("User-facing", "").strip().lower()
        user_facing = facing in ("yes", "true")
        scope = task.cell_list(row.get("Scope", ""))
        known_non_ui = facing in ("no", "false") and bool(scope)
        topic_text = "\n".join((*row.values(), doc.get("Why", ""),
                               *(story.item(parsed, n, True) for n in parsed["done"] if n in covers)))
        owed = read_notes.brief(top, f"{match['key']}/{match['task']}")
        if owed:
            on.add("owed")
        values.update(
            owed=owed,
            title=doc["#"], what=doc.get("What changes for you", ""), why=doc.get("Why", ""),
            done="\n".join(story.item(parsed, n, n in covers) for n in parsed["done"]),
            risks=doc.get("Risks", ""), notes=doc.get("Notes", ""),
            moving=moving[0].strip() if moving else "New moving parts: none",
            row="\n".join(f"| {' | '.join(cells)} |" for cells in (
                list(row), ["---"] * len(row), list(row.values()))),
            covers=row.get("Covers", ""), scope=row.get("Scope", ""), tests=row.get("Tests", ""),
            existing_tests=_existing_tests(top, f"{match['key']}/{match['task']}",
                                           scope))
    else:
        on.add("fix")
        scope = []
        fix_kind = state.get("fix_kind")
        user_facing = fix_kind == "ui"
        # Older fixes may also have received the mechanical default without choosing it.
        untyped_fix = fix_kind in (None, "mechanical") and not state.get("fix_kind_explicit")
        subject = state.get("why", "")
        values.update(why=subject, done=state.get("done_when", ""),
                      interfaces=", ".join(f"`{pattern}`" for pattern in
                                           repo.config(top)["interfaces"]) or "none",
                      allowance=state.get("allow_large") or "No recorded allowance")
        known_non_ui = bool(state.get("fix_kind_explicit") and fix_kind and not user_facing)
        topic_text = "\n".join((values["why"], values["done"]))
    sample_data = repo.sample_data(top)
    values["prototype_proof"] = sample_proof() if sample_data else ""
    if not sample_data:
        on.add("automated")
    if not sample_data and not match["task"] and repo.is_prototype(top):
        if design.working_build(top, story.landed_ref(top)):
            template = (HERE / "templates" / "brief.md").read_text(encoding="utf-8")
            values["prototype_proof"] = template.split("<!-- prototype-proof -->\n", 1)[1].split(
                "<!-- sample-data-proof -->\n", 1)[0].strip()
    if user_facing:
        on.add("user-facing")
    summary, changed = changes or ("", None)
    inline_design = user_facing or untyped_fix or changed is not None
    values["design_context"], owned_design = design_context(
        top, design_text, user_facing, inline_design=inline_design, changed=changed)
    values["theme_file"] = " (`apps/web/src/index.css`)" if (top / "apps/web/src/index.css").is_file() else ""
    if owned_design and inline_design:
        on.add("screen-design")
        values["design_folder"] = owned_design
    values["summary"] = (f"Fix round {round_number} on {subject}." if round_number > 1 else
                         f"Build {subject} for {match['key']}." if match["task"] else
                         f"Fix: {subject}.")
    if findings or failing:
        on.add("fix-round")
        values["findings"] = "\n".join(
            f"- {f.get('priority')} {f.get('title', '')} "
            f"({':'.join(str(p) for p in (f.get('file'), f.get('line')) if p) or 'no file'}): "
            f"{f.get('body', '')}"
            for f in findings) or "None."
        values["checks"] = "\n\n".join(
            f"### {name}\n\n```\n{tail}\n```" for name, tail in failing) or "None."
    if changed is not None:
        brief = values["summary"] + "\n\nThe earlier brief in this conversation still applies.\n"
        brief += f"Work in the checkout at `{values['checkout']}`.\n"
        brief += "\n" + START_HERE + "\n"
        brief += "\n" + values["design_context"] + "\n"
        if user_facing:
            brief += ("\nApply DESIGN.md's theme tokens, type and colours to the app's theme file"
                      + values["theme_file"] + ".\n")
            brief += ("Build no screen on the untouched starter theme unless `docs/design/tokens.json` "
                      "exists. `docs/design/tokens.json`, when it exists, is the approved theme. Copy "
                      "it into the theme file by name before the first screen; a theme the client "
                      "approved as neutral counts once its copy is saved there.\n")
            if owned_design:
                brief += (f"Build each screen you touch that is marked Build now at sign-off, or, "
                          f"until sign-off can mark screens Build now, that your Done-when items "
                          f"name, with the components and fields its section of "
                          f"`{owned_design}SCREENS.md` lists. Build nothing for any other screen "
                          f"or field.\n")
        if match["task"]:
            brief += (f"\nScope: {values['scope']}\nTests: {values['tests']}\n"
                      f"Existing related tests: {values['existing_tests']}.\n"
                      f"\n## Current Done when\n\n{values['done']}\n")
            if values["owed"]:
                brief += f"\n{values['owed']}\n"
        brief += "\n" + values["delegation"] + "\n"
        brief += "\n" + FILE_OWNERSHIP + "\n"
        brief += "\n" + STORY_FILES + "\n"
        brief += "\n" + settings_text + "\n"
        brief += "\nNever run `forge stop`: only a person can stop a run, after confirmation in the host.\n"
        brief += "\n" + REVIEW_LOOP + "\n"
        if user_facing:
            brief += "\n" + LIVE_RUN + "\n"
        brief += ("\nBefore you stop, " + values["test_step"] + "\n")
        if not sample_data:
            brief += ("\n`forge close` pushes the committed branch and runs CI on every platform. "
                      "CI output reaches you in your next round. If you need CI evidence, commit and "
                      "stop instead of asking the coordinator to push or run CI. CI is the merge gate. "
                      "Commit your local proof in the `Proof list:` without waiting for CI results or timings.\n")
        if note is not None:
            brief += f"\n## From the coordinator\n\n{note}\n"
        if question:
            brief += f"\n## Your pending question\n\n{question}\n\nThe coordinator answered: {note or ''}\n"
        if findings or failing:
            brief += (f"\n## Fix round\n\n### Open serious findings\n\n{values['findings']}\n"
                      f"\n### Failing checks\n\n{values['checks']}\n")
        return brief + summary + "\n" + values["handover"] + "\n" + values["prototype_proof"] + "\n", subject
    values["standards"] = (HERE / "standards.md").as_posix()
    values["release_notes"] = (HERE / "release-notes").as_posix()
    values["conventions"] = str(CONVENTIONS)
    if re.search(r"\b(?:api[ -]+(?:types|contract)|openapi\.json)\b", topic_text, re.I):
        on.add("api-types-move")
    if not known_non_ui or re.search(
            r"\b(?:playwright|cypress|checkscreen|browser[ -]+tests?)\b|\.spec\.|"
            r"\b(?:apps/web|web|frontend)/", topic_text.replace("\\", "/"), re.I):
        on.add("browser")
    else:
        on.add("browser-reference")
    if user_facing or "browser" in on or untyped_fix:
        on.add("screens")
    uncertain = untyped_fix or bool(match["task"] and not scope)
    if uncertain or re.search(r"\b(?:features?|modules?|record[ -]+(?:kinds?|types?))\b", topic_text, re.I):
        on.add("starter-feature")
    if uncertain or re.search(r"\b(?:tools?|mcp|prompts?|resources?|agents?|reports?)\b", topic_text, re.I):
        on.add("agent-tools")
    database_scope = any(re.search(r"(?:^|[/\\])(?:migrations|prisma|models)(?:[/\\.]|$)", path, re.I)
                         for path in scope)
    if uncertain or database_scope or re.search(
            r"\b(?:databases?|tables?|columns?|index(?:es|ices)?|constraints?|migrations?|schemas?|"
            r"prisma|alembic|quer(?:y|ies)|modules?|notifications?)\b|\.sql\b", topic_text, re.I):
        on.add("database")
    else:
        on.add("database-reference")
    if sample_data:
        on.discard("browser")
    text = (HERE / "templates" / "brief.md").read_text(encoding="utf-8")
    text = text.split("<!-- prototype-proof -->\n", 1)[0]
    text = re.sub(r"<!-- if ([\w-]+) -->\n(.*?)<!-- end -->\n",
                  lambda block: block[2] if block[1] in on else "", text, flags=re.S)
    return Template(text).safe_substitute(values), subject
