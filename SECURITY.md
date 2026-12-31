# Security and Trust Model

SymphonyForge orchestrates coding agents (Claude Code, Codex, and Antigravity) against local Git repositories and GitHub pull requests. Read this page before enabling Forge on a repository or running unattended background workers.

## Trust model: cooperative agents, human approval

Forge treats coding agents as **cooperative developers**, not untrusted code inside a hardened VM sandbox:

- **Builders default to `access = "auto"`** so they can edit files, run tests, and commit in linked Git worktrees without blanket full-host access:
  - Claude SDK workers default to classifier-guarded `permission_mode = "auto"`, and `forge sync` never writes blanket `Bash`/`Edit`/`Write`/`WebFetch`/`WebSearch` allow rules into `.claude/settings.json` (even under `access = "full"`, which applies at worker launch only).
  - Codex sessions default to `workspace-write` with `auto_review` approvals (with the repository's shared `.git` and per-worktree gitdir writable for linked worktrees), and `.codex/config.toml` always stays at `workspace-write` and `on-request`; review turns run read-only.
  - Antigravity build turns default to `auto` mode without `--dangerously-skip-permissions`: they can read, edit files, and run non-bypass commands inside the worktree under Forge's `PreToolUse` command guard, while rejecting delete prompts, sandbox-bypass requests, and out-of-checkout edits or commands; review and read turns run read-only.
  - Repositories that genuinely need host tools (such as Docker or browsers outside the workspace) can explicitly opt in at worker launch with `access = "full"` on the default branch's `forge.toml` or in the clone's `forge.local.toml` (unmerged worker edits to `forge.toml` never elevate access).
- **The command guard prevents accidents, not determined evasion.** Forge's hook guard blocks common destructive mistakes (`rm -rf`, `--no-verify`, force-pushing the default branch, or merging outside `forge merge`). It is **not** a security boundary against a compromised or prompt-injected worker executing arbitrary code or scripts.
- **Human gates stay in control of shipping:** stories require human plan approval before building, scope/risk questions pause for an explicit owner choice, and default `merge = "human"` leaves merging to a person.

## Mitigations built into Forge

1. **Allowlisted worker environment:** Worker subprocesses (`forge work`, `forge ask`, `forge read`) do not inherit the full host shell environment. Cloud credentials (`AWS_*`, `GOOGLE_API_KEY`), publishing tokens (`UV_PUBLISH_*`), GitHub tokens (`GITHUB_TOKEN`, `GH_TOKEN`), Slack tokens (`FORGE_SLACK_*`), credential-bearing index URLs (`UV_DEFAULT_INDEX`, `UV_INDEX_URL`), and arbitrary secret variables are stripped. Provider API keys are scoped strictly to their own worker family (`ANTHROPIC_API_KEY` for Claude, `OPENAI_API_KEY` for Codex, `GEMINI_API_KEY` for Antigravity). If a build needs an extra non-secret variable, opt it in explicitly with `FORGE_WORKER_ENV_ALLOW`.
2. **Explicit Slack authorization:** `forge-slack listen` accepts wakes only from the configured owner (`user_id`), explicitly approved `[bots]` / `[slack.bots]` owners, and explicitly listed `[people]` / `[slack.people]` teammates. Unlisted channel members and Slack external guests (`is_restricted` / `is_ultra_restricted`) are ignored. Local inbox sockets and token files use owner-only permissions (`0600` on POSIX; owner-only NTFS ACLs on Windows).
3. **Loopback-only status board:** `forge board` binds exclusively to `127.0.0.1`, requires a per-run random token on every route, and serves a strict Content Security Policy.
4. **Trusted-base PR review check:** `.github/workflows/forge-review.yml` runs workflow code from the repository's default branch and treats pull-request diffs as untrusted input. Note that local review verdicts are stored in `.factory/` and verified by hash rather than cryptographic signature; on public repositories, enforce GitHub branch protection with required CI tests and maintainer review before merging external pull requests.
5. **Untrusted input boundaries:** PR comments and GitHub issue bodies are not automatically fed into unattended workers. CI test logs do reach workers during failure-repair rounds, so treat third-party test output with care when running unattended builds on untrusted dependencies.

## Optional connection to Symphony Cloud

Forge needs no hosted service, and git stays the database. An optional connection to Symphony Cloud, a separate closed-source KnackLabs product, exists. It is off until a person runs `forge-cloud connect`, and it is write-only: Forge sends numbers, times, and statuses for work in progress and reads nothing back.

- **Off by default, per machine.** The only switch is the token file `forge-cloud connect` writes after a person approves the request in a browser (`cloud.json` in Forge's config directory, mode `0600`). No setting in `forge.toml` and no environment variable turns it on. `connect`, `enable`, and `disconnect` refuse to run for an agent (a builder, the runner, or a coordinator's shell), and a host other than `symphony.knacklabs.ai` or this machine must be typed again by the person. This guards against a mistake or a planted instruction. It is not a wall: a process running as you can clear its own environment or read the token file, which is why the token can only write these rows and read nothing.
- **A committed file only prints a line.** `plans/cloud.json` on the default branch makes Forge print a reminder that connecting is possible. It holds no address and sends nothing, and Forge ignores any address written in it.
- **Only repositories your workspace added.** A checkout reports only when its `origin` remote is a github.com repository that Symphony Cloud holds for you. Forge matches it locally against a list of salted hashes, so the name of a repository Cloud does not hold never leaves the machine. Nothing at all is sent about any other checkout.
- **Never in the way.** A run only appends a line to a local file. A separate short-lived process sends it over HTTPS with a five-second timeout, follows no redirect, and gives up quietly. Workers never send.
- **See and stop.** `forge-cloud show --preview` prints what recent local events would become, connected or not. `forge-cloud show` prints the exact rows that wait. `forge-cloud disconnect` revokes the token, deletes it, and deletes the waiting rows in this checkout and every checkout Forge knows on this machine. Rows left in any other checkout are never sent.

Every row is rebuilt from an allow-list, so a field not listed here cannot be sent. Every row has:

| Field | What it holds |
|---|---|
| `id` | A random id for the row |
| `type` | `lane`, `run`, `beat`, `phase`, `review`, `pr`, `wait`, or `finished` |
| `at` | When it happened |
| `item`, `story` | A hash of the item's name and of its story's name |
| `kind` | `story`, `task`, or `fix` |
| `round` | The round number |

Each type adds:

| Type | Fields |
|---|---|
| `lane` (waiting in line) | `lane_id`; `phase` (`joined`, `waiting`, `admitted`, `left`); `lane` (`agents`, `tests`); `run_kind`; `wait_reason` (`memory_low`, `load_high`, `test_line_full`, `test_places_full`, `worker_places_full`, `other`) |
| `run` (one agent, test, review, or CI run) | `run_id`; `phase` (`start`, `end`); `run_kind`; `family`, `model`, `effort` (short checked names); `outcome` (from a fixed list); `input_tokens`, `cached_input_tokens`, `output_tokens` |
| `beat` (a run is still alive) | `run_id`; `model`; the three token counts so far; `done`, `total` |
| `phase` | `phase` (`building`, `fixing_findings`) |
| `review` | `review_round`; `outcome` (`clean`, `blocked`, `failed`); `findings` (a count) |
| `pr` | `number` |
| `wait` (waiting for a person or other work) | `wait_id`; `phase` (`start`, `end`); `wait_kind` (`owner`, `dependency`); `reason` (`merge`, `review_loop`, `size`, `stuck`, `merge_conflict`, `approval`, `question`, `dependency`, `other`) |
| `finished` | Nothing more |

Each batch also carries the repository's numeric id in Symphony Cloud, the Forge version, and the send time. Item and story names are sent as an unsalted hash of the name. Fix names are short slugs and can be guessed from the hash.

At connect, once: the name and email address from your git settings. They are shown to you before you approve, shown to the members of your workspaces, and deleted when you remove the machine. If git has neither, or Symphony Cloud would not accept a value, it is left out. The members of your workspaces are also shown that this machine is connected, and since when.

Forge never sends:

- Source code, diffs, commit messages, commit hashes, branch names, and file paths.
- Prompts, agent output, transcripts, and any log under the Forge directory.
- Plan text: titles, "why", "done when", scope, notes, and item names in clear.
- Finding titles, files, and reasons. Question text. Answers.
- Error messages and the reason text on a run's end or a CI result.
- The progress step text, command lines, process ids, working directories, and environment values.
- Provider session and thread ids.
- In an event: the git user name, any email address, or the GitHub login (Symphony Cloud knows the login from the token).
- Repository names, owner names, remote URLs, and host names, including a build host's name.
- CPU, memory, and load figures. Only the fixed reason code for a wait.
- Any other local event or timing row.

Three values are not a number, a time, a list member, or a checked identifier: the machine name and the two git values above. The machine name is derived from the host name and held to letters, digits, spaces, dots, underscores, and hyphens. All three are sent once at connect and shown to you before you approve.

## Recommendations for public and production repositories

- Keep `merge = "human"` (the default) on repositories that deploy to production or accept external contributions.
- Enable GitHub branch protection requiring both `tests` and `forge-pr-check` on your default branch.
- Do not run unattended background workers on a machine holding production cloud credentials or unscoped deploy keys unless isolated in a dedicated container or VM.
- Review any `[people]` and `[bots]` entries in `~/.config/forge/slack.toml` and `forge.toml` before running `forge-slack listen`.

## Reporting a vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Report security issues privately using GitHub Security Advisories:
<https://github.com/knacklabs/symphonyforge/security/advisories/new>

Include a clear description of the issue, reproduction steps, affected Forge version (`forge --version`), and impact. We will acknowledge reports promptly and coordinate a fix before public disclosure.
