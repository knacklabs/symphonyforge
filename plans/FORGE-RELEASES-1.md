# Planned releases and board delivery forecasts

2 parts · Risks: none one-way · New moving parts: none

## What changes for you

- Teams can group roadmap stories into named planned releases stored in git (`plans/releases/<slug>.json`) using `forge roadmap release`: create a release with a target date, list open releases and story counts, add or move stories between releases, and close a release with its version while moving unfinished stories into `Ongoing` or another release. (Source: the owner's request on PR #898, 1 Jan 2027)
- `forge next` prints the active planned releases with target dates and reminds a repository admin once (only on GitHub repositories that already have roadmap stories) that planned releases are available. (Source: the owner's request on PR #898, 1 Jan 2027)
- `forge board` adds a **Planned releases** section on the Releases tab (and `planned_releases` in `forge board --json`) showing each open release plus `Ongoing` last, story counts, likely/cautious delivery forecast dates from recent non-dropped task velocity, and on-track / at-risk / late status (marking completed open releases ahead of target as on track), read from the default branch rather than uncommitted local edits. (Source: the owner's request on PR #898, 1 Jan 2027)
- New client repos receive `forge roadmap release`, the one-time release planning reminder, and the Planned releases board section at setup; existing client repos receive them on upgrade with no `forge.toml` or `.factory/` migration. (Source: the owner's request on PR #898, 1 Jan 2027)

Design: none (extends the existing Releases tab in `src/forge/board_app/releases.js` and `pages.css` with a planned releases list using existing tokens and card styles; adds no new page and changes no navigation flow)

## Why

Teams shipping multiple stories toward a milestone need a lightweight, git-native way to group stories into a release, track a target date, and see realistic likely and cautious finish dates on the board without maintaining an external tracker.

## Done when

1. **A developer can create, list, update, assign stories to, and close named planned releases in git through `forge roadmap release`, and `forge next` shows active releases and reminds repository admins once on GitHub repos with roadmap stories without probing non-GitHub or local-only repos.**
2. **The board and its JSON output compute and render each open planned release plus `Ongoing` from the default branch with accurate likely/cautious delivery forecasts (excluding dropped tasks, marking fully merged open releases ahead of target as on track, and matching the shared forecast test vectors).**

## Risks

Risks: none one-way. Planned release files are plain JSON under `plans/releases/` and optional `"release"` labels in `plans/roadmap.json`; reverting the pull requests removes the feature cleanly without altering existing story or fix records.

## For the builders

Each new test file starts with `STORY = "FORGE-RELEASES-1"`. Tests invoke real CLI commands (`repo.forge(...)`) with third-party edge fakes only (`gh` stub). Every round runs `uv run --frozen --python 3.11 pytest -q tests/test_rules.py::test_4_one_test_per_rule tests/test_rules.py::test_5_forge_stays_small` and `uv run --frozen --python 3.11 python scripts/check_forge_imports.py --check`. Keep `src/forge/templates/skill.md` strictly under 61,500 bytes.

### Done-when details

1. Planned releases CLI, records, reminders, decision record, and docs (part `RECORDS`):
   - Add Decision Record `docs/decisions/0110-planned-releases.md` (`status: accepted`, `confirmed_by: "Ravi Kiran Vemula"`, `date: 2027-01-01`, `stories: [FORGE-RELEASES-1]`).
   - Add `src/forge/state/release_records.py` (clean schema validation, slug generation, `scan(top)` plus `scan_ref(top, ref)` for reading `plans/releases/*.json` from a git ref, `day_words()` locale-independent English date formatting, and `label()` helper).
   - Add `src/forge/workflows/planned_releases.py` with its own independent `SINCE = "1.2.75"` constant (never coupled to Cloud):
     - `forge roadmap release` (with no arguments) lists open planned releases, target dates, and assigned story counts in plain English.
     - `forge roadmap release "<name>" --target YYYY-MM-DD`, `--add <KEY>`, `--remove <KEY>`, `--move <KEY>`, `--close --rest-to "<name>" --version <ver>`, and `--reopen` (porting from `origin/feat/cloud-rollout` `f6bf38d90` and adapting cleanly to `main`).
     - `next_line(top)` reads `plans/releases/*.json` and `plans/roadmap.json` from `origin/<default>` (falling back to `HEAD` when no remote exists) so unmerged working-tree edits on feature branches never leak into `forge next` and merged releases are visible from older branches.
     - `reminder(top)` checks `remote.origin.url` before calling `gh api` (skipping local-only / non-GitHub repos and writing `asked-release` permanently when no remote exists) and fires only when the repo already has at least one story in `plans/roadmap.json`.
   - Wire `forge roadmap release` into `src/forge/cli.py`, `src/forge/workflows/records.py`, `src/forge/workflows/story.py`, `src/forge/workflows/releases.py`, and `src/forge/workflows/nextstep.py`.
   - Update `docs/commands.md`, `docs/guide.md`, `src/forge/templates/settings-reference.md`, `src/forge/templates/run-reference.md`, `src/forge/templates/skill.md` (concise pointer to `forge roadmap release` and `forge next` reminders while keeping `skill.md < 61,500` bytes), synced `.claude/skills/forge/*` and `.codex/skills/forge/*`, and `AGENTS.md` (documenting what new and existing client repos get on init/upgrade).
   - Update `.test_durations`, `tests/test_split_commands.py`, `tests/test_split_commands_rest.py`, and add `tests/test_planned_releases.py` proving: (a) creating, listing, assigning stories, closing with `--rest-to` + `--version`, and refusal on invalid target/duplicate release without mutating files; (b) `forge next` reading releases from `origin/<default>` rather than dirty/feature working tree; (c) `reminder()` firing once for a GitHub admin on a repo with stories and making zero `gh` calls on local-only or zero-story repos.

2. Board delivery forecasts and Releases UI (part `BOARD`, after `RECORDS`):
   - Add `src/forge/workflows/release_forecast.py` (porting from `origin/feat/cloud-rollout` `458e2a2bd` with two fixes):
     - Read `plans/releases/*.json` and `plans/roadmap.json` from `history["landed"]` (`origin/<default>`) via `release_records.scan_ref` / git blob read rather than the current working tree.
     - Exclude dropped tasks (`state.get("status") == "dropped"`) from velocity sample dates (`samples`).
     - In `target_state()`, when `facts["status"] == "done"` and `today <= target`, return `"on_track"` (not `"unknown"`), so an open release whose stories are all merged ahead of target renders as on track.
   - Wire `planned_releases` into `src/forge/workflows/board_item_time.py`, `src/forge/workflows/board_server.py`, `src/forge/board_app/releases.js`, and `src/forge/board_app/pages.css`.
   - Add `tests/fixtures/release-forecast.json` (including a vector covering `status == "done"` ahead of target -> `"on_track"`) and extend `tests/test_planned_releases.py` proving: (a) `forge board --json` exposes `planned_releases` with open releases + `Ongoing` last, accurate likely/cautious estimates matching the fixture vectors, dropped tasks excluded from velocity, and completed open release ahead of target reported as `"on_track"`; (b) `forge board --json` from an older feature branch still shows releases merged on `origin/<default>` and hides unmerged local release edits; (c) Releases tab renders the planned releases section cleanly.
   - Smoke check (packaging/app-shell): run `uv build --wheel` and verify `src/forge/board_app/releases.js` and `pages.css` are packaged in the wheel; record in `Smoke check:` before `Proof list:`.

### New and existing repos

- **New client repos** (`forge init`): get `forge roadmap release`, the one-time admin reminder on repos with roadmap stories, and the Planned releases section on `forge board`.
- **Existing client repos** (`forge upgrade`): get the exact same commands, reminders, and board section with no `forge.toml` or `.factory/` migration.

## Tasks

| ID | Name | What it delivers | Covers | Scope | Tests | After | User-facing | Developer |
|---|---|---|---|---|---|---|---|---|
| RECORDS | Planned release records, CLI, and reminders | Adds `release_records.py`, `planned_releases.py` (`SINCE = "1.2.75"`, list mode, `origin/<default>` reads, GitHub + story-gated reminder), CLI/story/nextstep wiring, decision record `0110-planned-releases.md`, and docs/guide updates. | 1 | `docs/decisions/0110-planned-releases.md`, `src/forge/state/release_records.py`, `src/forge/workflows/planned_releases.py`, `src/forge/cli.py`, `src/forge/workflows/records.py`, `src/forge/workflows/story.py`, `src/forge/workflows/releases.py`, `src/forge/workflows/nextstep.py`, `docs/commands.md`, `docs/guide.md`, `AGENTS.md`, `src/forge/templates/settings-reference.md`, `src/forge/templates/run-reference.md`, `src/forge/templates/skill.md`, `.claude/skills/forge/`, `.codex/skills/forge/`, `.test_durations` | `tests/test_planned_releases.py`, `tests/test_split_commands.py`, `tests/test_split_commands_rest.py` | | no | |
| BOARD | Board planned releases forecast and UI | Adds `release_forecast.py` (reading `origin/<default>`, excluding dropped tasks, returning `on_track` for merged open releases ahead of target), wires `board_item_time.py`/`board_server.py`, and renders Planned releases in `releases.js`/`pages.css` with shared fixture vectors. | 2 | `src/forge/workflows/release_forecast.py`, `src/forge/workflows/board_item_time.py`, `src/forge/workflows/board_server.py`, `src/forge/board_app/releases.js`, `src/forge/board_app/pages.css`, `.test_durations` | `tests/fixtures/release-forecast.json`, `tests/test_planned_releases.py` | RECORDS | yes | |

New moving parts: none
