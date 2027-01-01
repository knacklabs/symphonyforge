---
reader: codex (gpt-6.3-astra)
read_at: 2027-01-01T12:16:17.666888+00:00
seconds: 127.109
read_hash: c605470bedfd87d655cb5b011c4c50ace616858f
round: 2
passed: yes
doc_seen: c605470bedfd87d655cb5b011c4c50ace616858f
spec_seen: e69de29bb2d1d6434b8b29ae775ad8c2e48c5391
notes_seen: dc43a75d95f0e94b32e1c247a0140f3c734b5b05
answers_seen: e69de29bb2d1d6434b8b29ae775ad8c2e48c5391
conversation:
session:
loop_choice: accept
loop_reason: round limit: builders must prove the open notes
read_bar: narrow
run_started_at: 2027-01-01T12:14:10.539501+00:00
run_ended_at: 2027-01-01T12:16:10.500648+00:00
usage: {"groups":[{"activity":"build","attempts":1,"billing":"unknown","duration_seconds":56.302,"model":"gemini-helium","price_date":"2027-01-01","tokens":{"cache_read_tokens":403110,"cache_write_1h_tokens":null,"cache_write_5m_tokens":null,"cache_write_tokens":0,"output_tokens":6101,"reasoning_tokens":2756,"uncached_input_tokens":70008},"unknown_attempts":0},{"activity":"read","attempts":3,"billing":"plan","duration_seconds":363.883,"model":"gpt-6.3-astra","price_date":"2027-01-01","tokens":{"cache_read_tokens":2929345,"cache_write_1h_tokens":null,"cache_write_5m_tokens":null,"cache_write_tokens":0,"output_tokens":12535,"reasoning_tokens":1491,"uncached_input_tokens":280591},"unknown_attempts":0}],"incomplete_history":false,"open_attempts":[{"activity":"read","attempt_id":"legacy:671190d0-e9ed-4573-b07e-aa84a838a1d0","billing":"unknown","ended_at":"2027-01-01T11:58:39.058853+00:00","model":"gpt-6.3-astra","run_id":"671190d0-e9ed-4573-b07e-aa84a838a1d0","started_at":"2027-01-01T11:58:39.058853+00:00","status":"completed"},{"activity":"read","attempt_id":"legacy:0a1e7bec-a77e-433b-9d4a-6c90b92bb438","billing":"unknown","ended_at":"2027-01-01T12:16:10.500648+00:00","model":"gpt-6.3-astra","run_id":"0a1e7bec-a77e-433b-9d4a-6c90b92bb438","started_at":"2027-01-01T12:16:10.500648+00:00","status":"completed"}],"settled_attempts":["28593e93-8bff-4064-b514-24e7dab28ba8","6dbc93ab-ed9f-4f59-abcc-75cb108dbc85","a9cca9f1-6e28-472e-a80f-b2a49fc92659","f2bd0018-ea92-4e3a-9f5f-a66af91c5f42"],"settled_runs":["54fa93d8-b90f-40af-86fb-74040037c149","584652d9-af85-4f03-8403-c9080cf5b2e9","7156b50f-c3ca-4783-8747-121f8bc2ae8f","88db59c9-c2ae-46ea-9108-34786aedae8f"],"until":"2027-01-01T12:16:09.539990+00:00"}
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

## Round 2

10. Disputed keep 1: An earlier unfinished release can make a fully merged release appear late.
    Raise: Functional. `plans/FORGE-RELEASES-1.md:69–82` adds earlier releases’ remaining work before checking whether this release is done. With eight earlier parts outstanding, zero remaining here and four merges per week, the completed release gets a two-week estimate. `src/forge/workflows/board_facts.py:745–749` already recognizes completion per story. Check this release’s own completion before applying earlier work and add a combined case to vectors C and E.
    Case: normal use - A later release finishes first while the earlier release still has work outstanding.
    Gain 4, Work 2, Harm 3
   Disposition: keep - must prove all: add a test that proves it

11. Disputed keep 4: Closing a release can still transfer stories already marked finished on the roadmap.
    Raise: Functional. `plans/FORGE-RELEASES-1.md:51,58` relies on `plan_records.completed(top)`. The actual function requires `top`, `key` and `ref` and never reads roadmap status (`src/forge/workflows/plan_records.py:569–585`). `src/forge/workflows/board_item_time_rows.py:107–111` and `tests/test_board_status_and_times.py:87–114` recognize roadmap-only completion. Preserve those assignments too and include one in the mixed close test.
    Case: normal use - An existing repository assigns a previously finished story whose only completion record is on the roadmap.
    Gain 4, Work 2, Harm 3
   Disposition: keep - must prove all: add a test that proves it

12. Advisory: Unproven: item 1: The close test does not cover a dropped story.
    Raise: Test. `plans/FORGE-RELEASES-1.md:51,58` promises to exclude dropped stories but tests only superseded entries. `src/forge/workflows/intake.py:385–388` publishes a drop on the story branch, leaving the default branch unchanged, as demonstrated by `tests/test_drop_partly_merged_story.py:74–78`. Use the existing dropped-story lookup at `src/forge/workflows/plan_records.py:722–727` when closing and verify the dropped story stays out of the destination.
    Gain 3, Work 2, Harm 3

13. Advisory: Unproven: item 2: Every reference vector passes if the cycle-time floor is omitted.
    Raise: Test. `plans/FORGE-RELEASES-1.md:65–74,84–94` specifies a floor from ten or more timed tasks, but no vector supplies cycle times. `src/forge/workflows/board_reads.py:238–241` already distinguishes tasks with measured start times. Add a vector with ten 28-day cycles to vector A’s inputs. Both forecast weeks should move to `2027-02-01`, making the existing target late.
    Gain 3, Work 2, Harm 3

14. Advisory: The plan leaves automatic assignment of new roadmap stories undecided.
    Raise: Plan gap. `plans/FORGE-RELEASES-1.md:39–40,55` defines a helper that assigns the oldest open release and requests story wiring. The owner-facing rules describe explicit assignment only. `src/forge/workflows/story.py:167–168` and `src/forge/workflows/records.py:744–749` create roadmap entries separately. Keep both paths in `Ongoing` until explicit assignment and remove the unused automatic-label helper, or specify and test automatic assignment for both paths.
    Gain 3, Work 2, Harm 3

15. Advisory: Unproven: item 1: Clearing a target and moving a story back to `Ongoing` have no observable checks.
    Raise: Test. `plans/FORGE-RELEASES-1.md:47,50,57–58` tests setting a date and moving unfinished work to another named release. Both tests would pass if clearing a date retained the old value or moving to `Ongoing` retained the old assignment. Extend the command journey to verify the committed null target, absence of the roadmap release field and refreshed listing. `src/forge/state/item_records.py:35–48` preserves the roadmap fields available for that check.
    Gain 3, Work 2, Harm 3
