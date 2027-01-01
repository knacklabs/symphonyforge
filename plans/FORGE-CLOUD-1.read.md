---
reader: codex (gpt-6.3-astra)
read_at: 2027-01-01T11:59:05.445460+00:00
seconds: 139.502
read_hash: fefffe07545ea19349b5e287d464abe4531fa967
round: 1
passed: no
doc_seen: fefffe07545ea19349b5e287d464abe4531fa967
spec_seen: e69de29bb2d1d6434b8b29ae775ad8c2e48c5391
notes_seen: e69de29bb2d1d6434b8b29ae775ad8c2e48c5391
answers_seen: e69de29bb2d1d6434b8b29ae775ad8c2e48c5391
conversation:
session:
loop_choice:
loop_reason:
read_bar: narrow
run_started_at: 2027-01-01T11:56:45.929813+00:00
run_ended_at: 2027-01-01T11:58:59.157636+00:00
usage: {"groups":[{"activity":"read","attempts":1,"billing":"plan","duration_seconds":128.836,"model":"gpt-6.3-astra","price_date":"2027-01-01","tokens":{"cache_read_tokens":652330,"cache_write_1h_tokens":null,"cache_write_5m_tokens":null,"cache_write_tokens":0,"output_tokens":5095,"reasoning_tokens":287,"uncached_input_tokens":75954},"unknown_attempts":0}],"incomplete_history":false,"open_attempts":[{"activity":"read","attempt_id":"legacy:d4654e21-7be7-4e24-badf-686f81406e5a","billing":"unknown","ended_at":"2027-01-01T11:58:59.157636+00:00","model":"gpt-6.3-astra","run_id":"d4654e21-7be7-4e24-badf-686f81406e5a","started_at":"2027-01-01T11:58:59.157636+00:00","status":"completed"}],"settled_attempts":["779ebcb5-f988-4e21-b673-4c931c865414"],"settled_runs":["2c2b783f-be42-4a11-8111-ff2b94a7cdc6"],"until":"2027-01-01T11:58:58.173245+00:00"}
---
# Cold read notes

Written by `forge read`. Under every blocking finding, write one disposition line, amend the
doc, then run `forge read <doc>` again until a round has no blocking notes. Notes marked
`Advisory:` are recorded without requiring a disposition or another round:

- `Disposition: cut` when the edit only removes or narrows plan text;
- `Disposition: defer` when the item moved to the spec's Out of scope;
- `Disposition: keep <one-line reason>` otherwise.

If a repair would add a table, column, flow, sign-in or question, defer it or ask the owner.

A finding inside What counts is cut or deferred. Keep one only when it falls outside that boundary
or is factually wrong or not worth the change, and give as the reason the Leave out line, the
missing Raise line, the cited fact that disproves it, why it is not worth the change, or the
human's `Decided:` line.

Only a genuine trade-off goes to the human, as a question with options.

## Round 1

1. Blocking: Not done: item 1 allows connection without a person confirming.
   Raise: Security
   `plans/FORGE-CLOUD-1.md:24,39,46` promises confirmation before any request but requires it only when standard input is a terminal. A scripted invocation without agent environment variables can bypass that condition. `src/forge/workflows/approval.py:129–133` already refuses non-terminal input and output. Apply that rule before contacting Cloud and test that refusal leaves credentials unchanged and sends no requests.
   Case: normal use - a script runs `forge-cloud connect` with redirected input.
   Gain 5, Work 2, Harm 5
   Disposition: keep - applied approval.py's interactive TTY check (stdin and stdout isatty) before any HTTP call on forge-cloud connect, plus explicit Enter confirmation and a non-TTY refusal test.

2. Blocking: The implementation and protocol that both parts must port are unavailable.
   Raise: Plan gap
   `plans/FORGE-CLOUD-1.md:35–38,50–53` relies on `origin/feat/cloud-rollout`. That reference is absent, this checkout has no configured remote, and no local branch contains the Cloud implementation. The plan supplies neither the default server address nor the five routes, request and response fields, authentication rules, or accepted event schema. Provide an accessible source revision or pin those contracts in CONNECT. A fake server invented alongside the client cannot establish compatibility with Symphony Cloud.
   Case: normal use - a builder implements the connector and an existing receiver rejects its requests.
   Gain 5, Work 3, Harm 3
   Disposition: keep - removed all references to origin/feat/cloud-rollout and pinned DEFAULT_URL, all 5 HTTP routes, request/response schemas, headers, and the allow-listed event envelope directly in plans/FORGE-CLOUD-1.md.

3. Blocking: Not done: item 2 does not establish which repositories may send events.
   Raise: Security
   `plans/FORGE-CLOUD-1.md:8,51–55` promises reporting only for repositories held by the connected account. It specifies remote rechecks for previously unbound repositories but leaves successful bindings unchanged when an existing `origin` switches repositories. `src/forge/workflows/ask_tool.py:369–375` reads the current remote, and `src/forge/git/transport.py:530–535` shares local state across worktrees. Require the current repository to match an authorized binding before delivery. Test switching from an authorized repository to an unauthorized one and assert that no new events reach the server.
   Case: normal use - a developer changes `origin` to a personal fork in an already connected checkout.
   Gain 5, Work 3, Harm 5
   Disposition: keep - required origin URL hash verification on every note/kick/_drain for tracked as well as untracked bindings, invalidating and re-verifying before sending, with an authorized-to-unauthorized fork switch test.

4. Blocking: Unproven: item 2: the actual upload can contain private text while preview passes.
   Raise: Test
   `plans/FORGE-CLOUD-1.md:46,55` checks allowed fields in preview but only delivery and recovery in the sender tests. `src/forge/workflows/owner_choices.py:82–84` records questions containing file paths, and `src/forge/workflows/event_log.py:416–418` records checkout paths. Require the fake receiver to inspect actual uploaded rows from such events, verify the allowed fields and values, and reject any original private text or paths.
   Case: normal use - a worker asks a question during a connected run.
   Gain 5, Work 2, Harm 5
   Disposition: keep - added an upload-payload privacy assertion in tests/test_cloud_send.py ingesting real worker question and lane joined events with file/checkout paths and asserting zero raw paths or private text in POST /api/forge/events.

5. Blocking: Not done: item 1 does not define how disconnect stops an active sender or clears every repository's queue.
   Raise: Security
   `plans/FORGE-CLOUD-1.md:24–25,46,50–54` promises immediate cessation and clean deletion but tests only local removal. Credentials are machine-wide, while `src/forge/git/transport.py:530–535` stores repository state separately. The registry at `src/forge/workflows/lane_state.py:218–237` also drops unavailable checkouts. Define how pending sends and queued rows are invalidated across repositories and connections. Test disconnect during a pending delivery, then reconnect to another receiver and verify that old rows never arrive.
   Case: normal use - a developer disconnects while two repositories have offline work queued.
   Gain 5, Work 4, Harm 5
   Disposition: keep - defined token-id scoped spools, multi-repo disconnect sweep across lane_state.remembered(), and pre-send token_id verification/stale spool purge in _drain(), with a two-repo disconnect-and-reconnect test.

6. Blocking: Trap: Windows file permissions: item 1.
   Raise: Security
   `plans/FORGE-CLOUD-1.md:24,53,67` relies on `0600` and atomic replacement for private storage. `src/forge/state/slack_platform.py:209–227,264–278,298–312` treats Windows access permissions separately from replacement. Reuse its owner-only storage checks for credentials, queues and temporary files, and prove the files are private on Windows as well as POSIX.
   Case: normal use - a Windows developer connects from a checkout whose parent permissions allow other users to read files.
   Gain 5, Work 3, Harm 4
   Disposition: keep - required reusing slack_platform owner-only storage/permission helpers and replace_file() for credentials, queues, and temp files on both POSIX and Windows, with permission assertions.

7. Blocking: The privacy disclosure overstates what Forge can undo and what it sends.
   Raise: Plan gap
   `plans/FORGE-CLOUD-1.md:24–25,41` calls the change reversible and requires an unconditional statement about everything Forge sends from the machine. `src/forge/workflows/close.py:618–636` already sends plan summaries and review material to GitHub. Limit the promise to the Cloud connector. List transmission to the configured receiver as a one-way step because deleting local credentials cannot retract identity or events already received.
   Case: normal use - a developer reads the disclosure before connecting to a custom receiver.
   Gain 5, Work 1, Harm 5
   Disposition: keep - scoped privacy wording strictly to Forge's Cloud connector and added one-way transmission to the configured receiver under Risks.

8. Blocking: Not done: item 2 leaves `forge-cloud enable` without a working commit path.
   Raise: Functional
   `plans/FORGE-CLOUD-1.md:38,54–55,66–67` permits CONNECT to leave `enable` as a stub, but ROLLOUT does not own either CLI file. Even a full implementation must account for `src/forge/workflows/githooks.py:146–154`, which refuses commits on the default branch and branches without a Forge item. Assign the complete command to one task, specify its supported Forge branch and how to reach it, and test a real commit with hooks enabled. Verify a refused invocation leaves the checkout and index unchanged.
   Case: normal use - a team lead runs `forge-cloud enable` from the default checkout.
   Gain 5, Work 3, Harm 3
   Disposition: keep - assigned the complete enable command to cloud_notices.enable (dispatched from CONNECT's CLI parser), required records.require_lane(top) on a Forge work branch, and required real git-hook commit and default-branch refusal tests.

9. Blocking: The two parts have no shared contract for credentials, queued events or the team marker.
   Raise: Plan gap
   `plans/FORGE-CLOUD-1.md:37–38,46,50–55,66–67` leaves CONNECT and ROLLOUT to agree on the machine configuration location and fields, repository binding format, queue location and row format, lock ownership, sender access to credentials, and `plans/cloud.json` contents. The reference implementation is absent. Pin these in CONNECT, including the distinction between private machine configuration and the committed reminder. Specify the interfaces ROLLOUT can call without editing CONNECT's files.
   Case: normal use - the sender reads a connection and a queue created by the first part.
   Gain 4, Work 2, Harm 3
   Disposition: keep - pinned exact config/repo file paths, JSON fields, spool_lock ownership, plans/cloud.json format, and exported cloud_spool/cloud_http interfaces in CONNECT for ROLLOUT to call cleanly.

10. Blocking: Unproven: item 1: browser approval and delivery health can fail while the connection tests pass.
    Raise: Test
    `plans/FORGE-CLOUD-1.md:7–8,19,46,55` names browser approval and status, but no test requires a pending device code to become approved before credentials are saved, checks denial, or invokes `forge-cloud status` to verify delivery health. Specify the visible refusal and unchanged credentials on denial. On approval, run status in a fresh process and verify that it reports the connection, a subsequent delivery failure and recovery.
    Case: normal use - a developer declines browser approval or checks why a connected repository has stopped reporting.
    Gain 4, Work 2, Harm 3
    Disposition: keep - added pending-to-approved polling, browser denial refusal with unchanged credentials, and fresh-process forge-cloud status tests covering connected, failed-delivery, and recovered states.

11. Blocking: Unproven: item 2: disconnected Forge commands and team reminders can contact Cloud.
    Raise: Test
    `plans/FORGE-CLOUD-1.md:11,46,55,59–60` tests cancellation and reminder frequency but never asserts zero Cloud requests from ordinary unconnected commands. `src/forge/workflows/nextstep.py:127–144` already performs unrelated network reads. Count requests specifically at the Cloud receiver while running Forge before connection, with the committed marker present, and after disconnect. Verify that the reminder alone never starts reporting.
    Case: normal use - an unconnected teammate runs `forge next` after pulling the team's marker.
    Gain 5, Work 2, Harm 4
    Disposition: keep - required asserting 0 requests at the Cloud fake receiver across ordinary Forge commands before connect, with plans/cloud.json merged, and after disconnect.

12. Blocking: Unproven: item 2: a slow or unreachable receiver can stall foreground commands.
    Raise: Test
    `plans/FORGE-CLOUD-1.md:9,51,55` requires detached delivery but tests immediate HTTP errors only. A synchronous sender could pass every listed delivery test. `src/forge/state/event_log.py:287–310` records progress under a shared lock. Have the fake server hold a request open and prove that the foreground command returns and another event can be recorded before the response is released. Verify the queued event survives a failed connection.
    Case: normal use - a laptop loses connectivity during a long foreground run.
    Gain 4, Work 2, Harm 3
    Disposition: keep - required a barrier-held fake receiver test proving foreground commands return and record a second event while POST /api/forge/events is still blocked, and queued rows survive a dropped connection.

13. Advisory: Split: CONNECT → connection and consent, event projection and preview.
    Raise: Plan gap
    `plans/FORGE-CLOUD-1.md:33–47,66` combines two independently demonstrable outcomes across roughly 17 hand-edited implementation, template and documentation files. The connection can be approved, inspected and disconnected independently of projecting local event history. Establish the protocol and shared interfaces in the first part and prove the privacy projection in the second.
    Gain 3, Work 2, Harm 2

14. Advisory: Split: ROLLOUT → background delivery, team enablement and reminders.
    Raise: Plan gap
    `plans/FORGE-CLOUD-1.md:49–55,67` combines resilient delivery with a separately demonstrable team adoption flow across 11 production files. The reminder and worker refusal can operate with no connected sender. Give that outcome its own task owning `enable`, the marker, `nextstep.py` and `githooks.py`, with the CLI registration pinned by CONNECT.
    Gain 3, Work 2, Harm 2
