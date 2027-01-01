# Optional Symphony Cloud live sync and team rollout

2 parts · Risks: optional write-only telemetry to a configured HTTPS endpoint (off by default until a person confirms) · New moving parts: optional `forge-cloud` CLI and detached background sender writing to a configured HTTPS endpoint (Done when 1, 2)

## What changes for you

- Developers who want live work-in-progress visibility in Symphony Cloud (or any compatible server implementing Forge's open 5-endpoint sync protocol) can run `forge-cloud connect` in their own terminal (agents are refused). Forge prints the full privacy disclosure and the exact machine name and optional git name/email *before* contacting the server, asks for confirmation (with `--no-git-identity` to omit git name/email), and completes a browser device-code approval. (Source: the owner's decision on PR #898, 1 Jan 2027)
- Once connected, Forge projects only strict allow-listed counts, timestamps, status enums, and keyed hashes for repositories held by the connected account — Forge on this machine never sends code, prompts, plan text, findings, questions, or file paths. `forge-cloud show --preview` prints a plain-English privacy summary header above the projected rows, `forge-cloud status` reports delivery health, and `forge-cloud disconnect` removes local tokens and spools cleanly. (Source: the owner's decision on PR #898, 1 Jan 2027)
- A detached background sender flushes queued events without slowing down Forge commands, preserves offline rows during transient server or network errors instead of dropping them, detects newly added GitHub `origin` remotes, flushes progress beats on long foreground runs and final events when `forge merge` removes a worktree, and enforces HTTPS (or localhost HTTP) on every request. (Source: the owner's decision on PR #898, 1 Jan 2027)
- Teams using Symphony Cloud can commit `plans/cloud.json` via `forge-cloud enable` (blocked for worker commits by the pre-commit hook) so `forge next` reminds unconnected teammates once that the team uses Cloud. (Source: the owner's decision on PR #898, 1 Jan 2027)
- New and existing client repos receive `forge-cloud` off by default with zero network traffic until a developer runs `forge-cloud connect`, plus the optional `plans/cloud.json` team reminder and worker pre-commit guard on upgrade. (Source: the owner's decision on PR #898, 1 Jan 2027)

## Why

Engineering leaders using Symphony Cloud want live visibility into in-progress Forge work across laptops without giving up local-first operation, privacy, or speed. Framing the connector as an off-by-default, write-only open protocol with strict consent and resilient local spooling lets teams opt in safely while keeping open-source Forge completely self-contained.

## Done when

1. **A person (never an agent) can connect a machine to Symphony Cloud or a custom `--url` endpoint through `forge-cloud connect`—seeing consent and claimed git identity before any network request, with `--no-git-identity` supported—inspect projected rows and summary via `forge-cloud show --preview`, check status, and disconnect cleanly while Forge's open sync protocol and `BRIEF.md` boundary update are documented.**
2. **Connected Forge commands spool allow-listed events safely without losing offline rows on transient server errors, detect newly added `origin` remotes, flush progress beats and post-merge finish events, and allow teams to commit `plans/cloud.json` via `forge-cloud enable` (guarded against worker commits) so `forge next` reminds unconnected teammates once.**

## Risks

- Connecting a machine opts into sending allow-listed live work timings, counts, hashed identifiers, and (unless `--no-git-identity` is passed) git name/email to the configured HTTPS endpoint. Mitigation: off by default, human-only terminal check, consent printed and confirmed before the first HTTP call, typed host confirmation for non-default hosts, `0600` token/spool permissions, and instant `forge-cloud disconnect`.
- Not one-way: disconnecting deletes local credentials and stops all reporting immediately, and reverting the pull requests removes the optional connector cleanly.

## For the builders

Each new test file starts with `STORY = "FORGE-CLOUD-1"`. Tests invoke real CLI commands (`forge-cloud`, `forge`) against a local fake HTTP server (`tests/cloud_fake.py`) and stub `gh` only. Every round runs `uv run --frozen --python 3.11 pytest -q tests/test_rules.py::test_4_one_test_per_rule tests/test_rules.py::test_5_forge_stays_small` and `uv run --frozen --python 3.11 python scripts/check_forge_imports.py --check`. Keep `src/forge/templates/skill.md` strictly under 61,500 bytes.

### Done-when details

1. Open protocol docs, decision record, HTTP adapter, spool, and `forge-cloud` CLI (part `CONNECT`):
   - Add Decision Record `docs/decisions/0111-symphony-cloud-protocol.md` (`status: accepted`, `confirmed_by: "Ravi Kiran Vemula"`, `date: 2027-01-01`, `stories: [FORGE-CLOUD-1]`) explicitly updating `docs/product/BRIEF.md` ("Out of scope") and recording the open write-only sync protocol boundary.
   - Add `docs/cloud-protocol.md` documenting the 5 JSON HTTP routes and event schema so self-hosted or custom receivers are first-class.
   - Add `src/forge/adapters/cloud_http.py` (no-redirect stdlib HTTP; drop `FileHandler`/`FTPHandler` from opener; enforce `https://` or localhost `http://` inside `_call()` as the last trusted decision point).
   - Add `src/forge/state/cloud_spool.py` with `CLOUD_SINCE = "1.2.75"`, strict allow-list projection, keyed repo-name hashes, `SPOOL_CAP` checked inside `spool_lock` via `os.fstat(handle).st_size` (fixing TOCTOU drop) with full-write loop, and `checked()` rejecting `wait` start rows that omit `reason`.
   - Add `src/forge/cloud.py` entrypoint and `src/forge/workflows/cloud.py` (`connect`, `status`, `show`, `disconnect`, `enable` stub/full), porting from `origin/feat/cloud-rollout` with all review fixes:
     - Print `CONSENT` plus exact `device_name` and claimed `git_name`/`git_email` *before* calling `cloud_http.start_device()`, and when stdin is a TTY require confirmation before transmitting.
     - Add `--no-git-identity` flag on `forge-cloud connect` so developers can omit `git_name`/`git_email`.
     - Scope consent wording and `SECURITY.md` strictly to Forge on this machine: `"Forge on this machine never sends code, prompts, plan text, findings, questions, or file paths."`
     - Drop `"for development and tests"` from `--url` help; reject non-empty URL paths in `_base_url()`; compare `(scheme, hostname, port)` against `DEFAULT_URL` for foreign-host warning and typed confirmation.
     - Use `name in os.environ` (not truthiness) for agent env-var detection; use locale-independent English month names in `status`.
     - Print a concise human-readable privacy summary header above `forge-cloud show --preview` rows (events scanned, rows included vs dropped, 0 free-text fields).
   - Register `forge-cloud = "forge.cloud:main"` in `pyproject.toml`; update `docs/product/BRIEF.md`, `SECURITY.md`, `ARCHITECTURE.md`, `README.md`, `docs/commands.md`, `docs/guide.md`, `AGENTS.md`, `src/forge/templates/brief.md`, `src/forge/templates/run-reference.md`, `src/forge/templates/skill.md` (`< 61,500` bytes), synced skills, and `.test_durations`.
   - Add `tests/cloud_fake.py` and `tests/test_cloud_connect.py` proving: (a) consent and git identity print *before* `start_device()` and cancelling on TTY sends zero HTTP requests; (b) `--no-git-identity` connects without sending git name/email; (c) agent env var (including empty string) is refused; (d) custom `--url` with non-default port or path is rejected/requires typed confirmation, and tampered HTTP `cloud.json` is refused by `cloud_http`; (e) `show --preview` prints summary header and only allow-listed hashed fields; (f) `disconnect` deletes credentials/spools cleanly.
   - Smoke check (packaging/entry-point): run `uv build --wheel` and verify `forge-cloud` console script entry point is declared in wheel metadata; record in `Smoke check:` before `Proof list:`.

2. Resilient background sender, runtime hooks, and team rollout (`plans/cloud.json`) (part `ROLLOUT`, after `CONNECT`):
   - Add `src/forge/workflows/cloud_send.py` and `src/forge/workflows/cloud_notices.py` (porting from `origin/feat/cloud-rollout` with all review fixes):
     - `saved_list()` returns `{}` when expired past `LIST_KEPT` (never `{..., "repos": []}`), and `_drain()` / `403` refresh call `_failed(folder)` and return on any transient `problem` instead of re-binding empty and calling `forget(folder)` (eliminating offline spool wipe).
     - Detect changed `origin` remote on `no_remote` / `not_github` bindings (recheck periodically and invalidate `cloud-repo.json` when the `origin` URL hash changes).
     - Use `slack_platform.replace_file()` for atomic cross-platform replaces; write `_drop()` temp files with `0o600` and clean up `.tmp` on failure.
   - Wire runtime hooks into `src/forge/cli.py` (capturing `forge_dir(Path(top))` *before* `forge merge` removes an item worktree so `item finished` flushes immediately), `src/forge/state/event_log.py`, `src/forge/workflows/event_log.py` (calling `cloud_send.kick(top)` from `record_progress()` when a beat spools), `src/forge/workflows/records.py`, `src/forge/workflows/runner_loop.py`, `src/forge/workflows/nextstep.py`, `src/forge/workflows/doctor_checks.py`, and `src/forge/workflows/githooks.py` (`worker_cloud_marker` pre-commit refusal when `FORGE_WORKER=1` touches `plans/cloud.json`).
   - Add `tests/test_cloud_send.py`, `tests/test_cloud_rollout.py`, and update `tests/test_contracts.py`, `tests/test_machine_views_recent_finished_items.py`, `tests/test_split_commands.py`, `.test_durations` proving: (a) expired repo list + transient `503` (and `403` refresh + transient `503`) preserves spooled rows and delivers them once Cloud recovers; (b) `no_remote` repo that later runs `git remote add origin` automatically binds and flushes without manual `forge-cloud status`; (c) `record_progress()` kicks the sender and post-merge flush runs after worktree deletion; (d) `forge-cloud enable` commits `plans/cloud.json`, `forge next` reminds unconnected devs once, and `FORGE_WORKER=1` pre-commit hook refuses edits to `plans/cloud.json`.

### New and existing repos

- **New client repos** (`forge init`): get optional `forge-cloud` (off by default, zero network calls until connected) and the `plans/cloud.json` worker pre-commit guard.
- **Existing client repos** (`forge upgrade`): get optional `forge-cloud`, the one-time `forge next` team reminder when `plans/cloud.json` exists, and the worker pre-commit guard with no `forge.toml` or `.factory/` migration.

## Tasks

| ID | Name | What it delivers | Covers | Scope | Tests | After | User-facing | Developer |
|---|---|---|---|---|---|---|---|---|
| CONNECT | Open protocol, HTTP adapter, spool, and `forge-cloud` CLI | Adds `0111-symphony-cloud-protocol.md`, `docs/cloud-protocol.md`, `cloud_http.py`, `cloud_spool.py` (`CLOUD_SINCE = "1.2.75"`), `cloud.py`, `workflows/cloud.py` (consent before transmit, `--no-git-identity`, `--preview` summary, URL/scheme hardening), `pyproject.toml`, and docs/SECURITY updates. | 1 | `docs/decisions/0111-symphony-cloud-protocol.md`, `docs/cloud-protocol.md`, `docs/product/BRIEF.md`, `SECURITY.md`, `ARCHITECTURE.md`, `README.md`, `docs/commands.md`, `docs/guide.md`, `AGENTS.md`, `pyproject.toml`, `src/forge/adapters/cloud_http.py`, `src/forge/state/cloud_spool.py`, `src/forge/cloud.py`, `src/forge/workflows/cloud.py`, `src/forge/templates/brief.md`, `src/forge/templates/run-reference.md`, `src/forge/templates/skill.md`, `.claude/skills/forge/`, `.codex/skills/forge/`, `.test_durations` | `tests/cloud_fake.py`, `tests/test_cloud_connect.py` | | no | |
| ROLLOUT | Resilient background sender, hooks, and `plans/cloud.json` team rollout | Adds `cloud_send.py` (no offline wipe on transient errors, origin-change detection, Windows-safe `0o600` atomic writes) and `cloud_notices.py`, wires `cli.py`, `event_log.py`, `records.py`, `runner_loop.py`, `nextstep.py`, `doctor_checks.py`, and `githooks.py` (`worker_cloud_marker`). | 2 | `src/forge/workflows/cloud_send.py`, `src/forge/workflows/cloud_notices.py`, `src/forge/cli.py`, `src/forge/state/event_log.py`, `src/forge/workflows/event_log.py`, `src/forge/workflows/records.py`, `src/forge/workflows/runner_loop.py`, `src/forge/workflows/nextstep.py`, `src/forge/workflows/doctor_checks.py`, `src/forge/workflows/githooks.py`, `.test_durations` | `tests/test_cloud_send.py`, `tests/test_cloud_rollout.py`, `tests/test_contracts.py`, `tests/test_machine_views_recent_finished_items.py`, `tests/test_split_commands.py` | CONNECT | no | |

New moving parts: optional `forge-cloud` CLI and detached background sender writing allow-listed JSONL batches to a configured HTTPS endpoint (Done when 1, 2)
