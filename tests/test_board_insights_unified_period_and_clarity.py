"""Regression tests for unified CTO Insights period trends, reconciled money-first metrics,
100%-sum time splits, approval counts in People, and clean Now cards without unknown/overflowing text.
Exercises board_cto, board_cto_metrics, board_cto_people, board_server, insights.js, item.js, and now.js
through live HTTP and real Chrome (with axe accessibility checks).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from test_board_counts import github
from test_board_cto_metrics import _record_body, _seed_mixed_history, team  # noqa: F401 -- pytest fixture reused
from test_board_cto_v2_cost import _usage_receipt
from test_board_cto_v2_metrics import _clear_board_cache, _pr
from test_board_releases_insights import PRELUDE, browse
from test_board_server import clone, get, live, pushed

STORY = "FIX-CTO-BOARD-BUYER-POLISH"

BROWSER_SCRIPT = PRELUDE + r"""
import os
from axe_playwright_python.sync_playwright import Axe

payload = expected['payload']
now_snap = expected['now_snapshot']

with sync_playwright() as p:
    browser = p.chromium.launch(
        channel='chrome',
        executable_path=os.environ.get('PLAYWRIGHT_CHROME_EXECUTABLE_PATH'),
        headless=True,
        args=['--no-sandbox'],
    )
    try:
        for scheme in ('light', 'dark'):
            seen_cto_urls = []
            seen_range_urls = []

            def handle_cto(route):
                seen_cto_urls.append(route.request.url)
                route.fulfill(
                    status=200,
                    content_type='application/json',
                    body=json.dumps(payload),
                )

            def handle_range(route):
                seen_range_urls.append(route.request.url)
                route.continue_()

            page = browser.new_page(viewport={'width': 1440, 'height': 900}, color_scheme=scheme)
            page.route('**/board.json?*page=cto*', handle_cto)
            page.route('**/board.json?*page=item-time*', handle_range)
            page.goto(url + '#insights')
            expect(page.get_by_role('status')).to_have_text('Live', timeout=60000)
            expect(page.locator('main')).to_have_attribute('aria-busy', 'false')

            summary = page.get_by_role('region', name='Executive summary')
            ai_spend = page.get_by_role('region', name='AI spend and efficiency')
            quality = page.get_by_role('region', name='Quality and safety net')
            where = page.get_by_role('region', name='Where time went')
            people = page.get_by_role('region', name='People', exact=True)

            # Default unified period is Last 30 days on both Executive summary and Where time went.
            expect(summary.get_by_role('button', name='Last 30 days')).to_have_attribute('aria-pressed', 'true')
            expect(where.get_by_role('button', name='Last 30 days')).to_have_attribute('aria-pressed', 'true')
            assert any('days=30' in u for u in seen_cto_urls), seen_cto_urls
            assert any('preset=last-30-days' in u for u in seen_range_urls), seen_range_urls

            # Hero cards: stories first with trend badge, 100%-sum time split, hands-off without '+/incomplete', money-first AI cost.
            cards = summary.locator('.cto-card')
            expect(cards).to_have_count(4, timeout=30000)
            expect(cards.nth(0).locator('.cto-label')).to_have_text('Stories delivered')
            expect(cards.nth(0).locator('.cto-value')).to_have_text('3 stories shipped')
            expect(cards.nth(0).locator('.cto-trend')).to_contain_text('+50%')

            expect(cards.nth(1).locator('.cto-label')).to_have_text('Start to merge')
            expect(cards.nth(1).locator('.cto-sub').first).to_have_text('50% building · 33% waiting · 17% other')
            expect(cards.nth(1).locator('.cto-trend')).to_contain_text('−20%')

            expect(cards.nth(2).locator('.cto-label')).to_have_text('Hands-off delivery')
            expect(cards.nth(2).locator('.cto-value')).to_have_text('80% hands-off')
            expect(cards.nth(2).locator('.cto-mix')).to_have_text('4 issues caught before merge')
            expect(cards.nth(2).locator('.cto-mix')).not_to_contain_text('incomplete')
            expect(cards.nth(2).locator('.cto-mix')).not_to_contain_text('+')

            expect(cards.nth(3).locator('.cto-label')).to_have_text('AI cost')
            expect(cards.nth(3).locator('.cto-value')).to_have_text('$6.00 / story')
            expect(cards.nth(3).locator('.cto-sub').first).to_have_text('$2.25 / PR · $18.00 total')
            expect(cards.nth(3).locator('.cto-mix')).to_contain_text('22% rework cost')

            # Money-first AI spend panel: dollar lead, consistent basis (story reads from direct API),
            # plain-English model name, Est. cost column before Tokens.
            expect(ai_spend.locator('.cto-summary')).to_contain_text('$18.00 total spend')
            expect(ai_spend.locator('.cto-summary')).to_contain_text('includes $1.80 plan review')
            expect(ai_spend.locator('.cto-rework-tax')).to_have_text(
                '22% of round-tagged AI work went to rework after round 1.'
            )
            model_headers = [
                ' '.join(t.split())
                for t in ai_spend.locator('.cto-model-table thead th').all_inner_texts()
            ]
            assert model_headers == ['Model', 'Runs', 'Est. cost', 'Tokens'], model_headers
            model_rows = ai_spend.locator('.cto-model-table tbody tr')
            expect(model_rows.nth(0).locator('th')).to_have_text('claude-sonnet-5-6')
            expect(model_rows.nth(1).locator('th')).to_have_text('Older runs (not logged)')
            expect(model_rows.nth(0).locator('td').nth(1)).to_have_text('$15.20')

            # Plain-English Quality and safety net copy.
            expect(quality.locator('.cto-summary')).to_contain_text('4 issues caught and fixed before merge')
            expect(quality.locator('.cto-cat-name').nth(0)).to_have_text('Tests & proof')
            expect(quality.locator('.cto-cat-name').nth(1)).to_have_text('Scope & completeness')
            expect(quality.locator('.cto-cat-name').nth(2)).to_have_text('Simplicity')
            expect(quality.locator('.cto-cat-name').nth(3)).to_have_text('Bugs & correctness')

            # 8-column People table with Approval counts and no 'unknown' text.
            people_headers = [
                ' '.join(t.split())
                for t in people.locator('.people-table thead th').all_inner_texts()
            ]
            assert people_headers == [
                'Person · alphabetical', 'Shipped', 'Approved', 'Share',
                'Median speed', 'First pass', 'Human steps', 'AI cost / PR',
            ], people_headers
            ana_cells = [' '.join(c.split()) for c in people.locator('tbody tr').nth(0).locator('th, td').all_inner_texts()]
            assert ana_cells[2] == '4', ana_cells
            assert 'unknown' not in people.inner_text().lower(), people.inner_text()

            # Period selector syncs 7d and 90d cleanly down to Where time went, and back.
            summary.get_by_role('button', name='Last 7 days').click()
            expect(where.get_by_role('button', name='Last 7 days')).to_have_attribute('aria-pressed', 'true')
            summary.get_by_role('button', name='Last 90 days').click()
            expect(where.get_by_role('button', name='Custom')).to_have_attribute('aria-pressed', 'true')
            where.get_by_role('button', name='Last 30 days').click()
            expect(summary.get_by_role('button', name='Last 30 days')).to_have_attribute('aria-pressed', 'true')

            # Check timeBreakdown shares sum to exactly 100% on a 3-way equal split.
            shares = page.evaluate('''async () => {
                const mod = await import('./item.js' + location.search);
                const node = mod.timeBreakdown({
                    total_seconds: 300,
                    seconds: {
                        building: 100, reviewing: 100, cold_read: 0, own_tests: 100,
                        waiting_for_ci: 0, waiting_in_line: 0, waiting_for_approval: 0,
                        waiting_for_answer: 0, waiting_for_merge: 0,
                        waiting_for_dependency: 0, waiting_for_default_branch: 0,
                        between_steps: 0, unmeasured: 0,
                    },
                });
                return [...node.querySelectorAll('tbody tr:not(:has(th[colspan])) td:last-child')]
                    .map(td => parseInt(td.textContent, 10));
            }''')
            assert sum(shares) == 100, shares

            # Accessibility checks on Insights (desktop + phone).
            found = Axe().run(page).response['violations']
            assert not found, (scheme, 'insights-desktop', [(v['id'], v['nodes'][0]['target']) for v in found])
            page.set_viewport_size({'width': 375, 'height': 812})
            assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), scheme
            found = Axe().run(page).response['violations']
            assert not found, (scheme, 'insights-phone', [(v['id'], v['nodes'][0]['target']) for v in found])
            page.unroute('**/board.json?*page=cto*', handle_cto)
            page.unroute('**/board.json?*page=item-time*', handle_range)
            page.close()

            # Now screen: clean clamped titles, no 'unknown' waiting, 'Unassigned', no 'idle' on Planned cards.
            now_page = browser.new_page(viewport={'width': 1440, 'height': 900}, color_scheme=scheme)
            now_page.route('**/board.json?*', lambda route: route.fulfill(
                status=200,
                content_type='application/json',
                body=json.dumps(now_snap),
            ) if 'page=' not in route.request.url else route.continue_())
            now_page.goto(url)
            expect(now_page.get_by_role('region', name='In flight')).to_be_visible(timeout=60000)
            planned = now_page.get_by_role('region', name='Planned', exact=True)
            expect(planned).not_to_contain_text('idle ')
            chip_title = planned.locator('.chip-title').first
            lines_style = chip_title.evaluate('el => getComputedStyle(el).webkitLineClamp')
            assert lines_style == '2', lines_style
            expect(now_page.get_by_role('region', name='Stories')).to_contain_text('Unassigned')
            expect(now_page.get_by_role('region', name='Stories')).not_to_contain_text('No owner yet')
            figures_text = now_page.get_by_role('region', name='Figures').inner_text()
            assert 'unknown' not in figures_text.lower(), figures_text
            assert '— waiting on people' in ' '.join(figures_text.split()), figures_text
            found = Axe().run(
                now_page, options={'runOnly': ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']}
            ).response['violations']
            assert not found, (scheme, 'now-desktop', [(v['id'], v['nodes'][0]['target']) for v in found])
            now_page.close()
    finally:
        browser.close()
"""


@pytest.mark.platform
def test_1_unified_period_returns_previous_period_trends_time_split_reconciled_costs_and_approvals(
    team, tmp_path, monkeypatch,  # noqa: F811 -- pytest fixture
):
    _clear_board_cache(team)
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setenv("FORGE_NOW", now.isoformat())

    ana = {"login": "ana", "name": "Ana Silva"}
    ben = {"login": "ben", "name": "Ben Ode"}
    t_cur_1 = now - timedelta(days=5)
    t_cur_2 = now - timedelta(days=12)
    t_prior = now - timedelta(days=40)

    def body_with_cost(at: datetime, model: str, uncached: int, output: int, rnd: int = 1) -> str:
        return _record_body({
            "version": 1,
            "state": {
                "status": "merged",
                "touch_tracking": True,
                "touch_ids": [],
                "touch_merge": "automated",
                "steps": [{"step": "start", "at": (at - timedelta(hours=3)).isoformat()}],
            },
            "ended_at": at.isoformat(),
            "summary": {
                "round": 1,
                "until": at.isoformat(),
                "total_seconds": 10800.0,
                "working_seconds": 3600.0,
                "waiting_seconds": 3600.0,
                "unknown_seconds": 3600.0,
                "time_breakdown": {
                    "building": 3600.0, "fixing_findings": 0.0, "own_tests": 0.0, "reviewing": 0.0,
                    "waiting_in_line": 0.0, "waiting_for_ci": 3600.0, "waiting_for_owner": 0.0,
                    "nothing_running": None,
                },
                "intervals": [],
                "seen": [],
                "known": True,
                "rounds": [{"round": 1, "worker_round": 1, "reviewed": True, "line": "Round 1", "findings": []}],
            },
            "events": [
                _usage_receipt(f"u-{model}-{int(at.timestamp())}", "build", model, "api_key",
                               at - timedelta(minutes=30), rnd=rnd, uncached=uncached, output=output),
            ],
            "timings": [],
        })

    teammate = clone(team, tmp_path)
    files = {
        ".factory/fixes/cur-opus.json": json.dumps({
            "kind": "fix", "branch": "fix/cur-opus", "why": "Expensive model fix",
            "done_when": "Done", "status": "merged", "owner": "Ana Silva",
            "steps": [{"step": "start", "at": (t_cur_1 - timedelta(hours=3)).isoformat()},
                      {"step": "merged", "at": t_cur_1.isoformat()}],
        }),
        ".factory/fixes/cur-terra.json": json.dumps({
            "kind": "fix", "branch": "fix/cur-terra", "why": "Cheap model fix",
            "done_when": "Done", "status": "merged", "owner": "Ben Ode",
            "steps": [{"step": "start", "at": (t_cur_2 - timedelta(hours=3)).isoformat()},
                      {"step": "merged", "at": t_cur_2.isoformat()}],
        }),
        ".factory/fixes/prior-fix.json": json.dumps({
            "kind": "fix", "branch": "fix/prior-fix", "why": "Prior period fix",
            "done_when": "Done", "status": "merged", "owner": "Ana Silva",
            "steps": [{"step": "start", "at": (t_prior - timedelta(hours=3)).isoformat()},
                      {"step": "merged", "at": t_prior.isoformat()}],
        }),
    }
    with monkeypatch.context() as dated:
        dated.setenv("GIT_AUTHOR_DATE", t_cur_1.isoformat())
        dated.setenv("GIT_COMMITTER_DATE", t_cur_1.isoformat())
        pushed(teammate, "Seed unified period CTO fixtures", files)
    team.git("fetch", "-q", "origin")
    team.git("merge", "-q", "--ff-only", "origin/main")

    # cur-opus: fewer tokens (110k) but higher USD (claude-opus-5-6: 100k*$4/M + 10k*$20/M = $0.60)
    # cur-terra: more tokens (210k) but lower USD (gpt-6.1-terra: 200k*$1/M + 10k*$5/M = $0.25)
    pr_cur_1 = _pr(1, "fix/cur-opus", t_cur_1, body_with_cost(t_cur_1, "claude-opus-5-6", 100_000, 10_000), ana)
    pr_cur_1["mergedBy"] = ben
    pr_cur_2 = _pr(2, "fix/cur-terra", t_cur_2, body_with_cost(t_cur_2, "gpt-6.1-terra", 200_000, 10_000), ben)
    pr_cur_2["mergedBy"] = ben
    pr_prior = _pr(3, "fix/prior-fix", t_prior, body_with_cost(t_prior, "gpt-6.1-terra", 100_000, 10_000), ana)
    pr_prior["mergedBy"] = ana
    github(SimpleNamespace(repo=team, gh=team.gh), [pr_prior, pr_cur_2, pr_cur_1])
    _clear_board_cache(team)

    with live(team) as url:
        bad_code, _, bad_raw = get(url, "/board.json?page=cto&days=14")
        assert bad_code == 400 and "7, 30, or 90 days" in bad_raw.decode("utf-8"), (bad_code, bad_raw)

        code, _, raw = get(url, "/board.json?page=cto&days=30")
        assert code == 200, raw
        data = json.loads(raw)
        assert data["period_days"] == 30
        assert data["shipped_total"] == 2
        assert data["trends"]["merges_delta_pct"] == 100.0  # 2 vs 1 in prior 30d
        assert data["time_split"] is not None
        assert sum(data["time_split"].values()) == 100

        ai = data["ai_cost"]
        assert ai["merge_cost_usd"] == pytest.approx(ai["total_cost_usd"], abs=0.01)
        assert ai["by_model"][0]["model"] == "claude-opus-5-6", ai["by_model"]
        assert ai["by_model"][1]["model"] == "gpt-6.1-terra", ai["by_model"]

        people = {p["login"]: p for p in data["people"]}
        assert people["ben"]["approved_count"] == 2, people
        assert people["ana"]["approved_count"] == 0, people
        assert people["ana"]["shipped_6w"] == 1 and people["ben"]["shipped_6w"] == 1, people
        assert people["ana"]["share_pct"] == 50.0 and people["ben"]["share_pct"] == 50.0, people


@pytest.mark.platform
def test_2_insights_unified_period_money_first_ui_and_clean_now_cards_accessible(
    team, tmp_path, monkeypatch,  # noqa: F811 -- pytest fixture
):
    _seed_mixed_history(team, tmp_path, monkeypatch)
    now_iso = datetime.now(timezone.utc).isoformat()
    payload = {
        "period_days": 30,
        "trends_incomplete": False,
        "shipped_total": 8,
        "stories_completed": 3,
        "completed_stories_6w": 3,
        "weeks_counted": 4.3,
        "merges_per_week": 1.9,
        "gated_pct": 100.0,
        "pace_delta_pct": 50.0,
        "active_devs": 2,
        "merges_per_active_dev_week": 0.9,
        "merge_mix": {"parts": 5, "fixes": 3, "stories": 0, "outside_forge": 0},
        "trends": {
            "stories_delta_pct": 50.0,
            "merges_delta_pct": 33.3,
            "cycle_delta_pct": -20.0,
            "autonomy_delta_pct": 12.5,
            "cost_per_pr_delta_pct": -10.0,
            "cost_per_story_delta_pct": -15.0,
        },
        "median_cycle_seconds": 3600.0,
        "median_active_seconds": 1800.0,
        "median_wait_seconds": 1200.0,
        "median_unknown_seconds": 600.0,
        "time_split": {"active_pct": 50, "waiting_pct": 33, "untracked_pct": 17},
        "flow_efficiency_pct": 60.0,
        "measured_flow_items": 6,
        "partial_flow_items": 2,
        "median_human_touches": 1.0,
        "total_human_touches": 8,
        "unknown_human_touches": 0,
        "tracked_touch_items": 8,
        "zero_touch_pct": 50.0,
        "autonomous_merge_pct": 80.0,
        "median_story_touches": 2.0,
        "stories_with_touches": 3,
        "items_analyzed": 8,
        "reviewed_items": 8,
        "first_pass_clean": 6,
        "first_pass_clean_rate": 75.0,
        "unknown_review_outcome": 0,
        "total_extra_rounds": 2,
        "total_ci_failures": 1,
        "ci_failed_items": 1,
        "blocking_findings_caught": 4,
        "unknown_blocking_dispositions": 0,
        "blocking_findings_incomplete": False,
        "partial_history": False,
        "categories": {
            "Test / proof": 2,
            "Not done / scope": 1,
            "Simpler / over-engineering": 0,
            "Correctness / bug": 1,
            "Docs / sync": 0,
            "Other": 0,
        },
        "rework_items": [],
        "ai_cost": {
            "status": "complete",
            "total_cost_usd": 18.0,
            "merge_cost_usd": 16.2,
            "cost_per_merge_usd": 2.25,
            "cost_per_story_usd": 6.0,
            "equivalent_cost_usd": 18.0,
            "equivalent_cost_status": "complete",
            "equivalent_cost_per_merge_usd": 2.25,
            "equivalent_cost_per_story_usd": 6.0,
            "priced_items": 8,
            "plan_only_items": 0,
            "measured_usage_items": 8,
            "usage_coverage_pct": 100.0,
            "story_reads_tokens": 90000,
            "story_reads_cost_usd": 1.8,
            "story_reads_cost_status": "complete",
            "story_reads_equivalent_cost_usd": 1.8,
            "total_tokens": 820000,
            "tokens_per_merge": 91250,
            "by_activity": [
                {"activity": "build", "tokens": 500000, "cost_usd": 11.4, "equivalent_cost_usd": 11.4,
                 "cost_status": "complete", "attempts": 8, "reported_attempts": 8},
                {"activity": "review", "tokens": 230000, "cost_usd": 4.8, "equivalent_cost_usd": 4.8,
                 "cost_status": "complete", "attempts": 8, "reported_attempts": 8},
                {"activity": "read", "tokens": 90000, "cost_usd": 1.8, "equivalent_cost_usd": 1.8,
                 "cost_status": "complete", "attempts": 3, "reported_attempts": 3},
            ],
            "by_model": [
                {"model": "claude-sonnet-5-6", "tokens": 600000, "cost_usd": 15.2, "equivalent_cost_usd": 15.2,
                 "cost_status": "complete", "attempts": 14, "reported_attempts": 14, "billing": "api_key"},
                {"model": "unknown", "tokens": 220000, "cost_usd": 2.8, "equivalent_cost_usd": 2.8,
                 "cost_status": "complete", "attempts": 5, "reported_attempts": 5, "billing": "api_key"},
            ],
            "rework_tax_pct": 22.0,
        },
        "people": [
            {
                "name": "Ana Silva", "login": "ana", "open": 1, "stories_owned": 1,
                "approved_count": 4, "shipped_6w": 5, "merges_per_week": 1.2, "share_pct": 62.5,
                "median_cycle_seconds": 3000.0, "first_pass_clean_rate": 80.0,
                "median_human_touches": 1.0, "tokens_per_merge": 90000,
                "cost_per_merge_usd": 2.1, "cost_status": "complete",
            },
            {
                "name": "Ben Ode", "login": "ben", "open": 0, "stories_owned": 0,
                "approved_count": 2, "shipped_6w": 3, "merges_per_week": 0.7, "share_pct": 37.5,
                "median_cycle_seconds": 4200.0, "first_pass_clean_rate": 66.7,
                "median_human_touches": 1.5, "tokens_per_merge": 93000,
                "cost_per_merge_usd": 2.4, "cost_status": "complete",
            },
        ],
    }
    now_snapshot = {
        "repo_root": "/tmp/demo-repo",
        "repo_name": "demo-repo",
        "viewer": "ana",
        "snapshot": {"version": 1, "generated_at": now_iso},
        "team": {
            "needs_you": [],
            "counts": {"finished_last_7_days": {"parts": 1, "fixes": 0}},
        },
        "items": [
            {
                "id": "DEMO-1", "kind": "story", "title": "Billing invoices", "stage": "working", "owner": None,
                "children": [
                    {
                        "id": "DEMO-1/P1", "kind": "task",
                        "title": "Refactor src/forge/workflows/really/deeply/nested/billing/reconciliation/module.py so long paths wrap and clamp cleanly to two lines",
                        "stage": "Can start now", "stalled": True, "idle_seconds": 7200, "owner": None,
                    },
                    {
                        "id": "DEMO-1/P2", "kind": "task", "title": "Merged billing invoice export",
                        "stage": "merged", "merged_at": now_iso, "total_seconds": 3600,
                        "time_breakdown": {"waiting_for_owner": None, "nothing_running": None},
                    },
                ],
            },
        ],
        "dependency_maps": [
            {
                "id": "DEMO-1", "title": "Billing invoices", "stage": "working", "owner": None,
                "parts": [
                    {"id": "DEMO-1/P1", "title": "Part 1", "status": "Can start now"},
                    {"id": "DEMO-1/P2", "title": "Part 2", "status": "Merged"},
                ],
            },
        ],
    }
    with live(team) as url:
        browse(BROWSER_SCRIPT, url, {"payload": payload, "now_snapshot": now_snapshot})
