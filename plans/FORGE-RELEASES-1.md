# Planned releases and board delivery forecasts

2 parts · Risks: none one-way · New moving parts: none

## What changes for you

- Teams can group roadmap stories into named planned releases stored in git (`plans/releases/<slug>.json`) using `forge roadmap release`: create a release with an optional target date, update or clear an existing open release's target date, list open releases and story counts, move stories between releases (or back to `Ongoing`), and close a release with its version while keeping finished stories on the closed release and moving unfinished stories into `Ongoing` or another open release. (Source: the owner's request on PR #898, 1 Jan 2027)
- `forge next` prints active planned releases with target dates (read from the landed default branch) and reminds a repository admin once (only on GitHub repositories that already have roadmap stories) that planned releases are available. (Source: the owner's request on PR #898, 1 Jan 2027)
- `forge board` adds a **Planned releases** section on the Releases tab (and `planned_releases` in `forge board --json`) showing each open release plus `Ongoing` last, story and part counts, likely/cautious delivery forecast weeks from recent non-dropped task velocity, and on-track / at-risk / late status (marking fully merged open releases ahead of target as on track), derived from the landed default branch rather than unmerged local edits. (Source: the owner's request on PR #898, 1 Jan 2027)
- New client repos receive `forge roadmap release`, the one-time release planning reminder, and the Planned releases board section at setup; existing client repos receive them on upgrade with no `forge.toml` or `.factory/` migration. (Source: the owner's request on PR #898, 1 Jan 2027)

Design: none (extends the existing Releases tab in `src/forge/board_app/releases.js` and `pages.css` with a planned releases list using existing tokens and card styles; adds no new page and changes no navigation flow)

## Why

Teams shipping multiple stories toward a milestone need a lightweight, git-native way to group stories into a release, track a target date, and see realistic likely and cautious finish dates on the board without maintaining an external tracker.

## Done when

1. **A developer can create, list, update target dates for, assign stories to, and close named planned releases in git through `forge roadmap release`, and `forge next` shows landed active releases and reminds repository admins once on GitHub repos with roadmap stories without running admin permission checks on non-GitHub, local-only, or zero-story repos.**
2. **The board and its JSON output compute and render each open planned release plus `Ongoing` from the landed default branch with reproducible likely/cautious delivery forecasts (excluding dropped tasks, marking fully merged open releases ahead of target as on track, and matching fixed reference vectors).**

## Risks

Risks: none one-way. Planned release files are plain JSON under `plans/releases/` and optional `"release"` labels in `plans/roadmap.json`; reverting the pull requests removes the feature cleanly without altering existing story or fix records.

## For the builders

Each new test file starts with `STORY = "FORGE-RELEASES-1"`. Tests invoke real CLI commands (`repo.forge(...)`) with third-party edge fakes only (`gh` stub). Every round runs `uv run --frozen --python 3.11 pytest -q tests/test_rules.py::test_4_one_test_per_rule tests/test_rules.py::test_5_forge_stays_small` and `uv run --frozen --python 3.11 python scripts/check_forge_imports.py --check`. Keep `src/forge/templates/skill.md` strictly under 61,500 bytes.

### Done-when details

1. Planned releases CLI, shared record format, reminders, decision record, and docs (part `RECORDS`):
   - **Decision record:** Add `docs/decisions/0110-planned-releases.md` (`status: accepted`, `confirmed_by: "Ravi Kiran Vemula"`, `date: 2027-01-01`, `stories: [FORGE-RELEASES-1]`).
   - **Shared release record contract (`src/forge/state/release_records.py`):**
     - Folder: `FOLDER = "plans/releases"`; file path: `plans/releases/<slug>.json`.
     - Constants & validation: `ONGOING = "ongoing"`, `ONGOING_NAME = "Ongoing"` (always virtual, never has a file), `NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")`, `VERSION = re.compile(r"v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z][0-9A-Za-z.+-]*)?")`, `slug_of(name) = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")`.
     - JSON schema per release file: `{"name": str, "target": "YYYY-MM-DD" | None, "created_at": ISO8601-with-tz, "closed_at": ISO8601-with-tz | None, "version": str | None}`. Extra unknown keys are preserved on write and ignored on read. `parse(slug, text)` returns `{"slug": slug, "name", "target", "created_at", "closed_at", "version"}` or `None` if invalid, `slug_of(name) != slug`, or `slug == "ongoing"`.
     - Roadmap assignment: each item in `plans/roadmap.json` carries optional `"release": "<slug>"`; omitting `"release"` means `Ongoing`.
     - Ordering & readers: `ordered(found)` sorts valid releases by `(_time(created_at), slug)`. `scan(top)` reads the working tree and returns `(ordered_releases, unreadable_relpaths)`. `scan_ref(top, ref)` reads `plans/releases/*.json` from git ref `ref` (via `git ls-tree` / blob reads) and returns the identical `(ordered_releases, unreadable_relpaths)` tuple. `current(found)` returns the first release with `closed_at is None` (or `None` -> `Ongoing`). `label(top)` returns `{"release": cur["slug"]}` when an open release exists else `{}`. `day_words("2027-02-15")` returns `"15 Feb 2027"` using an explicit English month list (locale-independent).
   - **CLI contract (`src/forge/workflows/planned_releases.py`, independent `SINCE = "1.2.75"`):**
     - Refuses `FORGE_WORKER` / `FORGE_RUNNER` env vars (`Only the owner or their coordinator can plan a release.`).
     - Mutating forms require a Forge work branch (`records.require_lane(top)`).
     - `forge roadmap release` (no name and no flags): read-only listing from the current checkout (`scan(top)` and `repo.roadmap(top)`, consistent with editing commands) printing each open release name, target (`target 15 Feb 2027` or `no target date`), and assigned non-superseded story count, plus `Ongoing`.
     - Create vs update vs duplicate/refusal:
       - `forge roadmap release "<name>" [--target YYYY-MM-DD]` when slug does not exist: creates `plans/releases/<slug>.json` and commits (`Plan the release <name>`). Refuses invalid name, `ongoing`, invalid date, or an existing unreadable file at `plans/releases/<slug>.json` without modifying files.
       - `forge roadmap release "<name>" --target YYYY-MM-DD` or `--no-target` when an **open** release with that slug already exists: updates `target` (or clears it to `None`) and commits (`Give the release <name> ...`).
       - `forge roadmap release "<name>"` (with no `--target`/`--no-target`) when an **open** release with that slug already exists: refuses/reports duplicate (`<name> is already planned`) and leaves the committed record unchanged (zero new commit).
       - Any mutation targeting a **closed** release refuses (`release_closed`) leaving files unchanged.
     - `forge roadmap release "<name>" --add <KEY> [<KEY> ...]`: moves existing roadmap stories to `<slug>` (or removes `"release"` when `<name>` is `Ongoing`); refuses unknown roadmap keys or closed release without mutating.
     - `forge roadmap release "<name>" --close [--rest-to "<other>"] [--version <ver>]`: determines finished stories using `plan_records.completed(top)` (`plan_records.py:581-601`, requiring all task merges and a valid `Forge-story-done:` outcome, never a single `Forge-merged:` commit alone), excludes dropped/superseded roadmap entries from unfinished transfers, retains finished stories on `<slug>`, moves ONLY unfinished active stories to `--rest-to` (default `Ongoing`, must be `Ongoing` or another open release), sets `closed_at` and optional validated `version`, and commits both `plans/releases/<slug>.json` and `plans/roadmap.json` in one commit.
   - **Landed-ref `forge next` line & permission-gated reminder (`next_line(top)`, `reminder(top)`):**
     - `next_line(top)` uses `ref = plan_records.landed_ref(top)` (the exact same landed default-branch reference as `board_reads.py:170-175`: `origin/<default>` when present, else local `<default>`, never `HEAD`) via `release_records.scan_ref(top, ref)` so unmerged releases on a local feature branch never appear in `forge next` until merged.
     - `reminder(top)` checks cheapest guards first: skips when any open release already exists on `landed_ref`, skips when `asked-release` flag exists, skips when `roadmap` on `landed_ref` has zero active stories, skips without writing `asked-release` when `remote.origin.url` is missing or not a GitHub remote (so adding a GitHub remote later still allows the admin reminder), and ONLY then runs `gh api repos/{owner}/{repo}` to check `permissions.admin`; prints the one-time reminder only when `admin` is true and writes `asked-release`.
   - Wire into `src/forge/cli.py`, `src/forge/workflows/records.py`, `src/forge/workflows/story.py`, `src/forge/workflows/releases.py`, and `src/forge/workflows/nextstep.py`. Update `docs/commands.md`, `docs/guide.md`, `AGENTS.md` (what new & existing clients get on init/upgrade), `src/forge/templates/settings-reference.md`, `src/forge/templates/run-reference.md`, `src/forge/templates/skill.md` (`< 61,500` bytes), synced skills, `.test_durations`, `tests/test_split_commands.py`, and `tests/test_split_commands_rest.py`.
   - Tests in `tests/test_planned_releases.py` (`STORY = "FORGE-RELEASES-1"`):
     - Create release `"Spring Launch"` (`plans/releases/spring-launch.json`), verify `scan_ref` round-trip returns display name `"Spring Launch"` and roadmap assignment `"release": "spring-launch"`; update target via `--target`, verify updated record + listing; verify bare duplicate creation and closed-release edits refuse/no-op leaving committed records unchanged; verify invalid date refuses cleanly.
     - Mixed close test: release with 1 truly completed story (`plan_records.completed()`), 1 unfinished story whose last listed task merged while an earlier task remains unmerged (proving out-of-order task merge is still unfinished), and 1 retired/superseded story; run `--close --rest-to "Summer" --version v1.6.0`; verify `closed_at` and `version == "v1.6.0"` are committed, finished story stays on closed release, ONLY the unfinished active story moves to `"summer"`, and open listing drops the closed release.
     - Landed-ref test: commit a new release on a local feature branch (no remote); assert `forge next` hides it until merged into the local default branch.
     - Reminder test: count ONLY `gh api repos/{owner}/{repo}` permission calls in the `gh` stub across 5 cases: (1) GitHub admin on repo with >=1 story -> 1 call, prints reminder once then silent on 2nd run; (2) GitHub non-admin -> 1 call, no reminder; (3) non-GitHub remote -> 0 permission calls; (4) local-only repo -> 0 permission calls; (5) GitHub repo with 0 roadmap stories -> 0 permission calls.

2. Board delivery forecasts and Releases UI (part `BOARD`, after `RECORDS`):
   - **Reproducible forecast algorithm (`src/forge/workflows/release_forecast.py`):**
     - Constants: `MIN_WEEKS = 4`, `MIN_PARTS = 10`, `MAX_PARTS = 20_000`, `MAX_WEEKS = 104`.
     - History extraction `_history(history, now)`: counts merged task files under `.factory/stories/*/tasks/` in `history["dates"]`, **excluding** any task whose state in `history["states"]` has `status == "dropped"`. Buckets those merge timestamps into the last 8 complete UTC weeks (`board_trends.full_weeks(now, 8)`) after the earliest merged task (`samples: list[int]`), and collects start-to-merge durations in days for the latest 50 timed tasks (`cycle: list[float]`).
     - Discrete convolution `weeks(total, level, samples)`: starts with `chance = [1.0] + [0.0] * total`; each week `1..104` transitions `after[min(total, done + merged)] += chance[done] / len(samples)` for each `merged in samples`; returns the first `week` where `chance[total] >= level - 1e-9` (else `None`).
     - Cycle-time floor `_floor(cycle, share)`: if `len(cycle) >= 10`, returns `math.ceil(sorted(cycle)[max(0, math.ceil(share * len(cycle)) - 1)])`, else `0`.
     - `forecast(today, samples, remaining, *, ahead=0, beside=0, unplanned=0, cycle=None, closed=False, ongoing=False)`:
       - `left = remaining + ahead`.
       - If `closed` -> `status = "closed"`.
       - Else if `left == 0` -> `status = "ongoing"` if `ongoing`, else `"unplanned"` if `unplanned > 0`, else `"done"`.
       - Else if `len(samples) < 4` or `sum(samples) < 10` -> `status = "not_enough_history"`.
       - Else if `left + beside > 20_000` -> `status = "unknown"`.
       - Else `status = "ongoing"` if `ongoing` else `"partial"` if `unplanned > 0` else `"estimate"`; `monday = today - timedelta(days=today.weekday())`; `likely = week_of(left, 0.5, 0.5)` and `cautious = week_of(left + beside, 0.85, 0.85)` where `week_of` returns `None` if `weeks(...)` returns `None` (>104 weeks), else `max(monday + timedelta(weeks=count), monday_of(today + timedelta(days=_floor(cycle, share)))).isoformat()`.
     - **Simultaneous open releases & `Ongoing` capacity rule:** Open releases are processed in creation order (`before` = all earlier open releases). For each open release: `ahead = sum(remaining_parts of earlier open releases in before)` (earlier open releases finish first), `beside = remaining_parts of Ongoing` (cautious week allows for approved `Ongoing` work running beside it), and `unplanned` includes unplanned stories in this release plus earlier open releases. For `Ongoing`: `ahead = 0` and `beside = sum(remaining_parts of all open releases)`.
     - `target_state(target, today, facts, closed_on="")`:
       - `target is None` -> `"none"`.
       - `closed_on` -> `"met"` if `closed_on <= target` else `"missed"`.
       - `today.isoformat() > target` -> `"past_target"`.
       - `facts["status"] == "done"` -> **`"on_track"`** (fully merged open release ahead of target).
       - `by_target(m)`: `m is not None and (date.fromisoformat(m) + timedelta(days=6)).isoformat() <= target`.
       - `status == "estimate"` and `by_target(cautious)` -> `"on_track"`; `status == "estimate"` and `by_target(likely)` -> `"at_risk"`; `status in ("estimate", "partial")` and not `by_target(likely)` -> `"late"`; otherwise `"unknown"`.
     - **Fixed independent reference vectors** (verified in `tests/fixtures/release-forecast.json` and `tests/test_planned_releases.py`):
       - Vector A (steady pace, on track): `today="2027-01-06"` (Wed, Mon=`2027-01-04`), `samples=[4, 4, 4, 4]`, `remaining=8`, `target="2027-02-01"` -> `status="estimate"`, `likely="2027-01-18"` (2 weeks), `cautious="2027-01-18"` (2 weeks), `target_state="on_track"`.
       - Vector B (variable pace, at risk / late): `today="2027-01-06"`, `samples=[1, 2, 3, 6]`, `remaining=6`, `target="2027-01-24"` -> week 2 reaches 50% (`2027-01-18`), week 4 reaches 85% (`2027-02-01`) -> `status="estimate"`, `likely="2027-01-18"`, `cautious="2027-02-01"`, `target_state="at_risk"` (and `"late"` for `target="2027-01-20"`).
       - Vector C (completed open release ahead of target): `today="2027-01-10"`, `samples=[4, 4, 4, 4]`, `remaining=0`, `unplanned=0`, `target="2027-02-15"` -> `status="done"`, `likely=None`, `cautious=None`, `target_state="on_track"`.
       - Vector D (insufficient history with future target): `today="2027-01-06"`, `samples=[3, 3, 3]`, `remaining=5`, `target="2027-02-15"` -> `status="not_enough_history"`, `target_state="unknown"` (and `target=None` -> `target_state="none"`).
       - Vector E (two simultaneous open releases + `Ongoing`): `today="2027-01-06"`, `samples=[4, 4, 4, 4]`, Release 1 has 8 remaining parts, Release 2 has 8 remaining parts (`ahead=8`), `Ongoing` has 4 remaining parts (`beside=4` for both) -> Release 1 forecasts `likely="2027-01-18"` (2w), `cautious="2027-01-25"` (3w); Release 2 forecasts `likely="2027-02-01"` (4w, waiting on Release 1's 8 parts), `cautious="2027-02-08"` (5w).
       - Vector F (beyond 104 weeks cautious): `today="2027-01-06"`, `samples=[1, 1, 1, 1, 1, 1, 2, 2]`, `remaining=130` -> `likely` reaches 50% within 104 weeks while `cautious` returns `None` without raising.
   - **Landed-snapshot independence (`collect()`):** Read `plans/releases/*.json` via `release_records.scan_ref(top, landed)` and `plans/roadmap.json` plus `plans/<KEY>.md` task counts/completion from `history["landed"]` (`history["states"]`, `history["dates"]`, git blobs at `landed`) rather than local working-tree plans or task edits, so editing a story plan or status on a work branch cannot change the board's default-branch forecast.
   - Wire `planned_releases` and `planned_release_note` into `src/forge/workflows/board_item_time.py`, `src/forge/workflows/board_server.py`, `src/forge/board_app/releases.js`, and `src/forge/board_app/pages.css`.
   - Tests in `tests/test_planned_releases.py` (`STORY = "FORGE-RELEASES-1"`):
     - Verify `forecast()` and `target_state()` against all vectors in `tests/fixtures/release-forecast.json` (including Vectors A–D).
     - Verify `forge board --json` excludes dropped tasks from velocity, reports completed open release ahead of target as `"on_track"`, keeps `Ongoing` last, and from a work branch with conflicting local story plan/status edits still computes the forecast from `origin/<default>` (or local `<default>`).
     - Verify the Releases tab (`board_server.py` summary response + rendered DOM, following `tests/test_board_releases_insights.py`) displays the exact release name, story/part counts, likely/cautious dates, risk state, and `Ongoing` last.
   - Smoke check (packaging/app-shell): run `uv build --wheel` and verify `src/forge/board_app/releases.js` and `pages.css` are packaged in the wheel; record in `Smoke check:` before `Proof list:`.

### New and existing repos

- **New client repos** (`forge init`): get `forge roadmap release`, the one-time admin reminder on GitHub repos with roadmap stories, and the Planned releases section on `forge board`.
- **Existing client repos** (`forge upgrade`): get the exact same commands, reminders, and board section with no `forge.toml` or `.factory/` migration.

## Tasks

| ID | Name | What it delivers | Covers | Scope | Tests | After | User-facing | Developer |
|---|---|---|---|---|---|---|---|---|
| RECORDS | Planned release records, CLI, and reminders | Adds `0110-planned-releases.md`, `release_records.py` (schema, `scan`/`scan_ref`, `day_words`), `planned_releases.py` (`SINCE = "1.2.75"`, list/create/update/add/close, landed-ref `next_line`, GitHub+story-gated `reminder`), CLI/story/nextstep wiring, and docs/guide updates. | 1 | `docs/decisions/0110-planned-releases.md`, `src/forge/state/release_records.py`, `src/forge/workflows/planned_releases.py`, `src/forge/cli.py`, `src/forge/workflows/records.py`, `src/forge/workflows/story.py`, `src/forge/workflows/releases.py`, `src/forge/workflows/nextstep.py`, `docs/commands.md`, `docs/guide.md`, `AGENTS.md`, `src/forge/templates/settings-reference.md`, `src/forge/templates/run-reference.md`, `src/forge/templates/skill.md`, `.claude/skills/forge/run-reference.md`, `.claude/skills/forge/settings-reference.md`, `.codex/skills/forge/run-reference.md`, `.codex/skills/forge/settings-reference.md`, `.test_durations` | `tests/test_planned_releases.py`, `tests/test_split_commands.py`, `tests/test_split_commands_rest.py` | | no | |
| BOARD | Board planned releases forecast and UI | Adds `release_forecast.py` (discrete convolution, landed-ref snapshot reads, dropped-task exclusion, `done` -> `on_track`), wires `board_item_time.py`/`board_server.py`, and renders Planned releases in `releases.js`/`pages.css` with fixed reference vectors. | 2 | `src/forge/workflows/release_forecast.py`, `src/forge/workflows/board_item_time.py`, `src/forge/workflows/board_server.py`, `src/forge/board_app/releases.js`, `src/forge/board_app/pages.css`, `.test_durations` | `tests/fixtures/release-forecast.json`, `tests/test_planned_releases.py` | RECORDS | yes | |

New moving parts: none
