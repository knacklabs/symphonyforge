---
status: accepted
confirmed_by: "Ravi Kiran Vemula"
date: 2027-01-01
stories: [FORGE-RELEASES-1]
supersedes: ""
---

# Planned releases live in git under `plans/releases/`

## Context

Teams shipping multiple stories toward a milestone need a lightweight way to group roadmap stories under a release name and optional target date, and to see likely and cautious finish dates on the board. Keeping releases in an external tracker adds setup, sign-in, and drift between the tracker and the repository's history.

## Decision

Forge stores each planned release as one plain JSON file at `plans/releases/<slug>.json`, managed through `forge roadmap release`. Each roadmap item in `plans/roadmap.json` carries an optional `"release": "<slug>"` field; items without it belong to the virtual `Ongoing` group, which never has a file.

- Creating a release, updating or clearing an open release's target date, assigning stories (or returning them to `Ongoing`), and closing a release with its version tag all commit through a Forge work branch.
- Closing a release retains finished stories (completed via `plan_records.completed()` or marked `status: "done"` on the roadmap) on the closed release, excludes dropped and superseded stories from transfers, and moves unfinished active stories to `--rest-to` (defaulting to `Ongoing`).
- `forge next` reads planned releases from the landed default branch (`origin/<default>`, else local `<default>`, never `HEAD`) and reminds a GitHub repository admin once per checkout only when no open release exists on the landed branch, the roadmap has active stories, and `origin` points to GitHub.
- `forge board` derives planned release counts and delivery forecasts from the same landed default branch.

## Consequences

New client repos receive `forge roadmap release`, the one-time admin reminder, and the Planned releases board section at `forge init`. Existing client repos receive them on `forge upgrade` with no `forge.toml` or `.factory/` migration. Planned releases are optional: a repository that never creates one keeps all work in `Ongoing` with no change to existing story or fix flows. Reverting the pull requests removes the feature cleanly without altering existing story or fix records.
