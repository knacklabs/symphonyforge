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

Forge needs no hosted service, and git stays the database. An optional connection to Symphony Cloud (or any compatible server implementing Forge's [open 5-endpoint sync protocol](docs/cloud-protocol.md)) exists. It is off until a person runs `forge-cloud connect` in an interactive terminal, and it is write-only: Forge sends allow-listed counts, timestamps, statuses, and connection-keyed hashes for work in progress and reads nothing back.

- **Off by default, interactive person consent.** The only switch is `cloud.json` in Forge's config directory, written only after a person passes the agent-environment and interactive-TTY checks, reads the disclosure and exact machine/git identity, presses Enter to confirm, and approves in a browser. No `forge.toml` setting or environment variable turns it on or points it elsewhere. Non-default hosts or ports require typed confirmation.
- **One-way transmission.** Transmission to the configured receiver is a one-way step. `forge-cloud disconnect` stops future reporting, revokes the token best-effort, and removes local credentials and queued rows across remembered repositories, but cannot retract git identity or events already received by the remote server.
- **Owner-only local storage.** `cloud.json`, `cloud-repos.json`, spool/sending files, and temporary files use owner-only permissions (`0600`/`0700` on POSIX; owner-only NTFS ACLs on Windows via `slack_platform`).
- **Transport hardening.** Requests enforce `https://` (or loopback `http://` only) as the last decision point inside `src/forge/adapters/cloud_http.py`, register only HTTP/HTTPS handlers (no `file://` or `ftp://`), never follow redirects, and cap responses at 1 MiB. Returned `verification_url` values undergo the same URL safety check before being displayed or opened.
- **Keyed hashes and strict allow-list.** Every event row is rebuilt from a strict allow-list (`src/forge/state/cloud_spool.py`): item and story names use connection-keyed HMAC-SHA256 (`hmac(token_id, "forge-item:" + name)[:32]`) so unrelated connections cannot correlate identical names; `review.findings` is always an integer count; `effort` is restricted to `("low", "medium", "high", "xhigh", "max")`; `model` must match a strict safe identifier pattern. Unauthenticated `forge-cloud show --preview` uses unkeyed SHA-256 and prints a privacy summary header.
- **Only authorized repositories.** A checkout reports only when its `origin` remote matches a repository held by the connected account via token-scoped hashes (`sha256("forge-repo:" + token_id + ":" + owner/name)`). Spool filenames include both token and origin hashes so switching between authorized repositories never mixes offline rows.

**Forge's Cloud connector never sends:**

- Source code, diffs, commit messages, commit hashes, branch names, or file paths.
- Prompts, agent output, transcripts, or any log under the Forge directory.
- Plan text: titles, "why", "done when", scope, notes, or plaintext item names.
- Finding titles, file paths, or reasons; question text or answers.
- Error messages, command lines, process IDs, working directories, or environment variables.
- Provider session/thread IDs, repository/owner names, remote URLs, or host metrics (CPU/memory/load).
- In event batches: git user name, email address, or GitHub login.

At connect, once (unless `--no-git-identity` is passed), Forge sends the machine name and git `user.name`/`user.email` after showing the exact values and asking for confirmation.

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
