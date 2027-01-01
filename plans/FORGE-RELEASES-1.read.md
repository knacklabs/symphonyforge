---
reader: codex (gpt-6.3-astra)
read_at: 2027-01-01T11:58:44.940330+00:00
seconds: 119.13
read_hash: cfeae80099fff77e3f5d28de7d56ba75bb11c515
round: 1
passed: no
doc_seen: cfeae80099fff77e3f5d28de7d56ba75bb11c515
spec_seen: e69de29bb2d1d6434b8b29ae775ad8c2e48c5391
notes_seen: e69de29bb2d1d6434b8b29ae775ad8c2e48c5391
answers_seen: e69de29bb2d1d6434b8b29ae775ad8c2e48c5391
conversation: 01a2d120-68a3-7830-8fd1-e25f917a0a0f
session:
loop_choice:
loop_reason:
read_bar: narrow
run_started_at: 2027-01-01T11:56:45.750287+00:00
run_ended_at: 2027-01-01T11:58:39.058853+00:00
usage: {"groups":[{"activity":"read","attempts":1,"billing":"plan","duration_seconds":108.94,"model":"gpt-6.3-astra","price_date":"2027-01-01","tokens":{"cache_read_tokens":586247,"cache_write_1h_tokens":null,"cache_write_5m_tokens":null,"cache_write_tokens":0,"output_tokens":3722,"reasoning_tokens":253,"uncached_input_tokens":81163},"unknown_attempts":0}],"incomplete_history":false,"open_attempts":[{"activity":"read","attempt_id":"legacy:671190d0-e9ed-4573-b07e-aa84a838a1d0","billing":"unknown","ended_at":"2027-01-01T11:58:39.058853+00:00","model":"gpt-6.3-astra","run_id":"671190d0-e9ed-4573-b07e-aa84a838a1d0","started_at":"2027-01-01T11:58:39.058853+00:00","status":"completed"}],"settled_attempts":["a9cca9f1-6e28-472e-a80f-b2a49fc92659"],"settled_runs":["54fa93d8-b90f-40af-86fb-74040037c149"],"until":"2027-01-01T11:58:38.278383+00:00"}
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

1. Blocking: Unproven: item 2: The forecast has no reproducible calculation or independent expected results.
   Raise: Plan gap. `plans/FORGE-RELEASES-1.md:46–51` relies on a commit absent from this checkout and asks the builder to create the reference fixture too. `src/forge/workflows/board_trends.py:102–125` already defines three- and six-week rates, rounding, insufficient history and unplanned work. Specify which rules carry over, how likely and cautious dates determine risk, and give fixed inputs and expected dates before implementation.
   Case: normal use - A release has unfinished stories, some without plans, and the team's recent pace has slowed. Two different forecasts could pass the proposed tests.
   Gain 5, Work 2, Harm 3
   Disposition: keep - pinned the exact discrete-convolution forecast algorithm, constants, risk thresholds, and 4 fixed input-to-expected-output vectors directly in plans/FORGE-RELEASES-1.md without referencing missing commits.

2. Blocking: The two parts lack a shared release record format.
   Raise: Plan gap. `plans/FORGE-RELEASES-1.md:25,35–38,47` names files and helpers but leaves the release fields, open and closed states, roadmap label value, `Ongoing` representation and `scan_ref` return shape undefined. The referenced implementation commit is absent from this checkout. `src/forge/state/item_records.py:35–48` validates only the roadmap's item keys. Have RECORDS pin these shared values and prove that reading a committed assignment returns the same release and story.
   Case: normal use - A release named “Spring Launch” has a different display name and filename. The board must match its assignments to the right release.
   Gain 4, Work 2, Harm 3
   Disposition: keep - pinned the exact plans/releases/<slug>.json schema, slug/regex rules, Ongoing representation, roadmap release key, and scan/scan_ref return tuple in RECORDS with a "Spring Launch" round-trip test.

3. Blocking: Not done: item 1 promises updates but the only target-date command also has to refuse duplicates.
   Raise: Not done. `plans/FORGE-RELEASES-1.md:20,38,43` gives no way to distinguish changing an existing target from creating a duplicate. Define the update command and the duplicate refusal separately. Test a changed target by listing again and checking the committed record, and verify the refusal reason and unchanged record on duplicate creation.
   Case: normal use - A team moves an existing release's target back one week.
   Gain 4, Work 2, Harm 3
   Disposition: keep - separated updating an open release's target (--target / --no-target) from bare duplicate no-op/refusal and closed-release refusal, with tests asserting committed records and unchanged state on refusal.

4. Blocking: Unproven: item 1: Closing a release can move finished stories along with unfinished ones.
   Raise: Test. `plans/FORGE-RELEASES-1.md:7,43` calls for testing close without specifying a mixed release or verifying which stories moved. `src/forge/workflows/plan_records.py:569–601` derives completion from the final task's merge message even when the roadmap lacks a done status. Require that completion rule and check the committed version, retained finished assignment, transferred unfinished assignment and fresh listing after close.
   Case: normal use - One story has merged and another slips to the next release. A command that moves both could pass the proposed close test.
   Gain 4, Work 2, Harm 3
   Disposition: keep - pinned plan_records.py:569-601 merge-based story completion and required a mixed close test checking retained finished assignment, moved unfinished assignment, committed version, and updated listing.

5. Blocking: The local fallback makes `forge next` and the board disagree about merged releases.
   Raise: Functional. `plans/FORGE-RELEASES-1.md:39` selects `HEAD` without a remote while promising to hide unmerged work. `src/forge/git/transport.py:538–545` and `src/forge/workflows/board_reads.py:170–175` use the local default branch in that case. Use the same landed reference for both and test a committed release on a local feature branch.
   Case: normal use - A developer runs `forge next` from a local work branch before merging its release changes.
   Gain 4, Work 2, Harm 3
   Disposition: keep - aligned forge next and forge board on plan_records.landed_ref(top) (origin/<default>, else local <default>, never HEAD) and required a local feature-branch hiding test.

6. Blocking: Unproven: item 1: The reminder test cannot require zero GitHub commands across `forge next`.
   Raise: Test. `plans/FORGE-RELEASES-1.md:29,43` requires real commands and zero `gh` calls. `src/forge/workflows/nextstep.py:136–139` already starts a pull request lookup, and `src/forge/workflows/board_facts.py:196–209` calls `gh pr list` unconditionally. Count only the reminder's permission lookup in the stub. Cover a non-GitHub remote and a GitHub non-admin as well as the named admin, local and empty cases.
   Case: normal use - A repository has no roadmap stories. The existing pull request lookup runs even when the reminder correctly skips its permission check.
   Gain 4, Work 2, Harm 2
   Disposition: keep - scoped the reminder test assertion to gh api repos/{owner}/{repo} permission lookups across all 5 cases (GitHub admin, GitHub non-admin, non-GitHub remote, local-only, and zero-story repo).

7. Blocking: Unproven: item 2: Local story status can still change a default-branch forecast.
   Raise: Plan gap. `plans/FORGE-RELEASES-1.md:47–51` switches the release and roadmap reads but leaves the source of remaining work unspecified. `src/forge/workflows/board_item_time_rows.py:107–111,788–801` combines local roadmap completion, worktree plans and task state in the board's existing maps. Require the forecast to derive completion and remaining work from the landed snapshot. Test an unchanged release assignment with a conflicting local story status or plan.
   Case: normal use - A developer edits a story plan on a work branch. The release name stays correct while its forecast changes before merge.
   Gain 4, Work 2, Harm 3
   Disposition: keep - required release_forecast.collect() to derive story completion and remaining part counts from history["landed"] rather than local working-tree plans, with a conflicting local-branch test.

8. Advisory: Unproven: item 2: The screen test can pass with missing or incorrect delivery information.
   Raise: Test. `plans/FORGE-RELEASES-1.md:51` asks only that the section render cleanly. The Releases tab uses a separate summary response at `src/forge/workflows/board_server.py:532–533`. Follow `tests/test_board_releases_insights.py:52–65` and assert the visible release name, counts, dates, risk and `Ongoing` order against the expected results after loading the tab.
   Gain 3, Work 2, Harm 3

9. Advisory: Split: RECORDS → release commands and records, then `forge next` notices.
   Raise: Plan gap. `plans/FORGE-RELEASES-1.md:33–43,63` combines independently demonstrable record changes and permission-gated notices across seven runtime files plus documentation. `src/forge/workflows/records.py:727–749` and `src/forge/workflows/nextstep.py:127–139` already separate those entry points. Give the first part the shared record reader and command documentation, and the second the notices and their tests. BOARD needs only the reader.
   Gain 3, Work 2, Harm 2
