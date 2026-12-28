"""Regression tests for unified CTO Insights period trends, reconciled money-first metrics,
100%-sum time splits, actual approving-reviewer counts in People, and clean Now cards without
unknown/overflowing text. Exercises board_cto, board_cto_metrics, board_cto_people, board_facts,
board_merge_usage, board_server, insights.js, item.js, and now.js through live HTTP and real Chrome
(with axe accessibility checks at desktop and phone widths).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from test_board_counts import github
from test_board_cto_metrics import _record_body, team  # noqa: F401 -- pytest fixture reused
from test_board_cto_v2_cost import _usage_receipt
from test_board_cto_v2_metrics import _clear_board_cache, _pr
from test_board_releases_insights import PRELUDE, browse
from test_board_server import clone, get, live, pushed

STORY = "FIX-CTO-BOARD-BUYER-POLISH"


def _seed_period_history(team, tmp_path, monkeypatch):
    """Seed real dated merges across 7d, 30d, prior-30d, and 90d UTC windows with actual PR reviews,
    round-tagged multi-model usage receipts, and a 3-way equal-split item-time record."""
    _clear_board_cache(team)
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setenv("FORGE_NOW", now.isoformat())

    ana = {"login": "ana", "name": "Ana Silva"}
    ben = {"login": "ben", "name": "Ben Ode"}
    cara = {"login": "cara", "name": "Cara Lin"}

    t_7d = now - timedelta(days=2)       # Dec 18 (inside 7d, 30d, 90d)
    t_30d = now - timedelta(days=15)     # Dec 5 (inside 30d, 90d; outside 7d)
    t_prior = now - timedelta(days=40)   # Nov 10 (inside prior 30d & cur 90d)
    t_90d = now - timedelta(days=70)     # Oct 11 (inside cur 90d only)

    def body_with_cost(
        at: datetime,
        receipts: list[dict],
        *,
        equal_split: bool = False,
        token_line: str = "",
    ) -> str:
        events = list(receipts)
        if equal_split:
            # 100s building + 100s reviewing + 100s own_tests = 300s (33% + 33% + 34% = 100% largest-remainder).
            events.extend([
                {"id": "r1", "event": "run start", "kind": "worker", "at": (at - timedelta(seconds=300)).isoformat()},
                {"id": "r1e", "event": "run end", "kind": "worker", "run_id": "r1", "at": (at - timedelta(seconds=200)).isoformat()},
                {"id": "r2", "event": "run start", "kind": "review", "at": (at - timedelta(seconds=200)).isoformat()},
                {"id": "r2e", "event": "run end", "kind": "review", "run_id": "r2", "at": (at - timedelta(seconds=100)).isoformat()},
                {"id": "r3", "event": "run start", "kind": "test", "at": (at - timedelta(seconds=100)).isoformat()},
                {"id": "r3e", "event": "run end", "kind": "test", "run_id": "r3", "at": at.isoformat()},
            ])
        record = _record_body({
            "version": 1,
            "state": {
                "status": "merged",
                "touch_tracking": True,
                "touch_ids": [],
                "touch_merge": "automated",
                "steps": [{"step": "start", "at": (at - timedelta(seconds=300 if equal_split else 10800)).isoformat()}],
            },
            "ended_at": at.isoformat(),
            "summary": {
                "round": 0,
                "until": (at - timedelta(hours=1)).isoformat(),
                "total_seconds": 300.0 if equal_split else 10800.0,
                "working_seconds": 300.0 if equal_split else 3600.0,
                "waiting_seconds": 0.0 if equal_split else 3600.0,
                "unknown_seconds": 0.0 if equal_split else 3600.0,
                "time_breakdown": {
                    "building": 100.0 if equal_split else 3600.0,
                    "fixing_findings": 0.0,
                    "own_tests": 100.0 if equal_split else 0.0,
                    "reviewing": 100.0 if equal_split else 0.0,
                    "waiting_in_line": 0.0,
                    "waiting_for_ci": 0.0 if equal_split else 3600.0,
                    "waiting_for_owner": 0.0,
                    "nothing_running": None,
                },
                "intervals": [],
                "seen": [],
                "known": True,
                "rounds": [{"round": 1, "worker_round": 1, "reviewed": True, "line": "Round 1", "findings": []}],
            },
            "events": events,
            "timings": [],
        })
        if token_line:
            return record.replace("## How it went\n", f"## How it went\n{token_line}\n")
        return record

    teammate = clone(team, tmp_path)
    files = {
        ".factory/fixes/cur-7d-opus.json": json.dumps({
            "kind": "fix", "branch": "fix/cur-7d-opus", "why": "Expensive opus fix with rework",
            "done_when": "Done", "status": "merged", "owner": "Ana Silva",
            "finished": t_7d.isoformat(),
            "steps": [{"step": "start", "at": (t_7d - timedelta(seconds=300)).isoformat()},
                      {"step": "merged", "at": t_7d.isoformat()}],
        }),
        ".factory/fixes/cur-30d-terra.json": json.dumps({
            "kind": "fix", "branch": "fix/cur-30d-terra", "why": "Mid-month terra fix",
            "done_when": "Done", "status": "merged", "owner": "Ben Ode",
            "finished": t_30d.isoformat(),
            "steps": [{"step": "start", "at": (t_30d - timedelta(hours=3)).isoformat()},
                      {"step": "merged", "at": t_30d.isoformat()}],
        }),
        ".factory/fixes/prior-30d-fix.json": json.dumps({
            "kind": "fix", "branch": "fix/prior-30d-fix", "why": "Prior 30d baseline fix",
            "done_when": "Done", "status": "merged", "owner": "Ana Silva",
            "finished": t_prior.isoformat(),
            "steps": [{"step": "start", "at": (t_prior - timedelta(hours=3)).isoformat()},
                      {"step": "merged", "at": t_prior.isoformat()}],
        }),
        ".factory/fixes/older-90d-fix.json": json.dumps({
            "kind": "fix", "branch": "fix/older-90d-fix", "why": "Earlier quarter fix",
            "done_when": "Done", "status": "merged", "owner": "Cara Lin",
            "finished": t_90d.isoformat(),
            "steps": [{"step": "start", "at": (t_90d - timedelta(hours=3)).isoformat()},
                      {"step": "merged", "at": t_90d.isoformat()}],
        }),
    }
    with monkeypatch.context() as dated:
        dated.setenv("GIT_AUTHOR_DATE", t_7d.isoformat())
        dated.setenv("GIT_COMMITTER_DATE", t_7d.isoformat())
        pushed(teammate, "Seed unified period CTO fixtures", files)
    team.git("fetch", "-q", "origin")
    team.git("merge", "-q", "--ff-only", "origin/main")

    # cur-7d-opus: round 1 gpt-6.1-terra ($0.15: 100k in, 10k out) + round 2 claude-opus-5-6 ($0.60: 100k in, 10k out).
    # Equal tokens (110k vs 110k -> 50% rework tokens), DIFFERENT dollars ($0.60 / $0.75 = 80.0% rework spend!).
    # Approved by Ben (human reviewer); mergedBy Ana (author) must NOT count as approval.
    pr_7d = _pr(
        1, "fix/cur-7d-opus", t_7d,
        body_with_cost(
            t_7d,
            [
                _usage_receipt("u-r1", "build", "gpt-6.1-terra", "api_key", t_7d - timedelta(minutes=25),
                               rnd=1, uncached=100_000, output=10_000),
                _usage_receipt("u-r2", "build", "claude-opus-5-6", "api_key", t_7d - timedelta(minutes=10),
                               rnd=2, uncached=100_000, output=10_000),
            ],
            equal_split=True,
            token_line="Build tokens: input 200,000 (cached 0), output 20,000",
        ),
        ana,
        [".factory/fixes/cur-7d-opus.json"],
    )
    pr_7d["mergedBy"] = ana
    pr_7d["reviews"] = [
        {"state": "APPROVED", "author": ben},
        {"state": "APPROVED", "author": ben},  # duplicate approval by same reviewer counts once per PR
        {"state": "COMMENTED", "author": cara},  # non-approval review does not count
    ]

    # cur-30d-terra: authored by Ben, mergedBy Ana, self-approved by Ben + bot-approved -> 0 valid approvals!
    pr_30d = _pr(
        2, "fix/cur-30d-terra", t_30d,
        body_with_cost(
            t_30d,
            [_usage_receipt("u-30d", "build", "gpt-6.1-terra", "api_key", t_30d - timedelta(minutes=20),
                            rnd=1, uncached=200_000, output=10_000)],
            token_line="Build tokens: input 200,000 (cached 0), output 10,000",
        ),
        ben,
        [".factory/fixes/cur-30d-terra.json"],
    )
    pr_30d["mergedBy"] = ana
    pr_30d["reviews"] = [
        {"state": "APPROVED", "author": ben},  # self-review ignored
        {"state": "APPROVED", "author": {"login": "dependabot[bot]", "__typename": "Bot"}},  # bot ignored
    ]

    # prior-30d-fix: in prior 30d (and inside cur 90d), approved by Cara.
    pr_prior = _pr(
        3, "fix/prior-30d-fix", t_prior,
        body_with_cost(
            t_prior,
            [_usage_receipt("u-prior", "build", "gpt-6.1-terra", "api_key", t_prior - timedelta(minutes=20),
                            rnd=1, uncached=100_000, output=10_000)],
        ),
        ana,
        [".factory/fixes/prior-30d-fix.json"],
    )
    pr_prior["mergedBy"] = ana
    pr_prior["reviews"] = [{"state": "APPROVED", "author": cara}]

    # older-90d-fix: inside cur 90d only, approved by Ana.
    pr_90d = _pr(
        4, "fix/older-90d-fix", t_90d,
        body_with_cost(
            t_90d,
            [_usage_receipt("u-90d", "build", "gpt-6.1-terra", "api_key", t_90d - timedelta(minutes=20),
                            rnd=1, uncached=100_000, output=10_000)],
        ),
        cara,
        [".factory/fixes/older-90d-fix.json"],
    )
    pr_90d["mergedBy"] = ben
    pr_90d["reviews"] = [{"state": "APPROVED", "author": ana}]

    github(SimpleNamespace(repo=team, gh=team.gh), [pr_90d, pr_prior, pr_30d, pr_7d])
    _clear_board_cache(team)
    return now


LIVE_BROWSER_SCRIPT = PRELUDE + r"""
import os
from axe_playwright_python.sync_playwright import Axe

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
            page = browser.new_page(viewport={'width': 1440, 'height': 900}, color_scheme=scheme)
            page.goto(url + '#insights')
            expect(page.get_by_role('status')).to_have_text('Live', timeout=60000)
            expect(page.locator('main')).to_have_attribute('aria-busy', 'false')

            summary = page.get_by_role('region', name='Executive summary')
            ai_spend = page.get_by_role('region', name='AI spend and efficiency')
            quality = page.get_by_role('region', name='Quality and safety net')
            where = page.get_by_role('region', name='Where time went')
            people = page.get_by_role('region', name='People', exact=True)
            heaviest = page.get_by_role('region', name='Heaviest merges')

            # Default Last 30 days from real live backend: 2 PRs merged, $1.00 total ($0.50 / PR),
            # monetary rework share differs from token share (60.0% spend vs 25.6% tokens).
            expect(summary.get_by_role('button', name='Last 30 days')).to_have_attribute('aria-pressed', 'true')
            expect(where.get_by_role('button', name='Last 30 days')).to_have_attribute('aria-pressed', 'true')
            cards = summary.locator('.cto-card')
            expect(cards).to_have_count(4, timeout=30000)
            expect(cards.nth(0).locator('.cto-value')).to_have_text('2 PRs merged', timeout=15000)
            expect(cards.nth(0).locator('.cto-trend')).to_contain_text('+100%')
            expect(cards.nth(3).locator('.cto-value')).to_have_text('$0.50 / PR')
            expect(cards.nth(3).locator('.cto-sub').first).to_have_text('$1.00 total')
            expect(cards.nth(3).locator('.cto-mix')).to_contain_text('60% rework spend')

            expect(ai_spend.locator('.cto-summary')).to_contain_text('$1.00 total spend')
            expect(ai_spend.locator('.cto-rework-tax')).to_have_text(
                '60% of round-tracked AI spend went to rework after review or CI.'
            )
            model_headers = [
                ' '.join(t.split())
                for t in ai_spend.locator('.cto-model-table thead th').all_inner_texts()
            ]
            assert model_headers == ['Model', 'Runs', 'Est. cost', 'Tokens'], model_headers
            expect(ai_spend.locator('.cto-model-table tbody tr').nth(0).locator('th')).to_have_text('Claude Opus 5.6')

            # People table: 8 columns; Ben has 1 approval (from reviews), Ana has 0 (mergedBy not counted).
            people_headers = [
                ' '.join(t.split())
                for t in people.locator('.people-table thead th').all_inner_texts()
            ]
            assert people_headers == [
                'Person · alphabetical', 'Shipped', 'Approved', 'Share',
                'Median speed', 'First pass', 'Human steps', 'AI cost / PR',
            ], people_headers
            expect(people.locator('tbody tr')).to_have_count(2)
            ana_row = [' '.join(c.split()) for c in people.locator('tbody tr').nth(0).locator('th, td').all_inner_texts()]
            ben_row = [' '.join(c.split()) for c in people.locator('tbody tr').nth(1).locator('th, td').all_inner_texts()]
            assert ana_row[0].startswith('Ana Silva') and ana_row[2] == '0', ana_row
            assert ben_row[0].startswith('Ben Ode') and ben_row[2] == '1', ben_row
            assert 'unknown' not in people.inner_text().lower(), people.inner_text()

            expect(heaviest).to_contain_text('last 30 days')
            expect(heaviest).to_contain_text('PR fix/cur-7d-opus')
            expect(heaviest).to_contain_text('PR fix/cur-30d-terra')
            weekly_panel = page.get_by_role('region', name='Merged per week')
            weekly_30_sum = sum(
                int(t) for t in weekly_panel.locator('.bars .total').all_inner_texts() if t.strip().isdigit()
            )
            assert weekly_30_sum == 2, weekly_panel.inner_text()

            # Switch to Last 7 days: real backend returns 1 PR ($0.75 / PR, 80% rework spend),
            # Merged per week drops to 1, Heaviest merges keeps only the 7d PR, and Where time went
            # renders the 3-way equal split whose live DOM shares sum to exactly 100%.
            summary.get_by_role('button', name='Last 7 days').click()
            expect(cards.nth(0).locator('.cto-value')).to_have_text('1 PR merged', timeout=15000)
            expect(cards.nth(3).locator('.cto-value')).to_have_text('$0.75 / PR')
            expect(ai_spend.locator('.cto-rework-tax')).to_have_text(
                '80% of round-tracked AI spend went to rework after review or CI.'
            )
            expect(where.get_by_role('button', name='Last 7 days')).to_have_attribute('aria-pressed', 'true')
            expect(where).to_contain_text('14 Dec 2026 to 20 Dec 2026', timeout=15000)
            expect(heaviest).to_contain_text('last 7 days')
            expect(heaviest).to_contain_text('PR fix/cur-7d-opus')
            expect(heaviest).not_to_contain_text('PR fix/cur-30d-terra')
            weekly_7_sum = sum(
                int(t) for t in weekly_panel.locator('.bars .total').all_inner_texts() if t.strip().isdigit()
            )
            assert weekly_7_sum == 1, weekly_panel.inner_text()

            rendered_shares = where.locator('> .time-breakdown tbody tr').evaluate_all(
                '''rows => rows
                    .filter(r => !r.querySelector('th[colspan]'))
                    .map(r => parseInt(r.querySelector('td:last-child').textContent, 10))'''
            )
            assert rendered_shares and sum(rendered_shares) == 100, rendered_shares

            # Switch to Last 90 days: real backend returns all 4 PRs, and Where time went syncs
            # to the server's exact UTC 90-day range (22 Sep 2026 to 20 Dec 2026).
            summary.get_by_role('button', name='Last 90 days').click()
            expect(cards.nth(0).locator('.cto-value')).to_have_text('4 PRs merged', timeout=15000)
            expect(where).to_contain_text('22 Sep 2026 to 20 Dec 2026', timeout=15000)
            expect(heaviest).to_contain_text('last 90 days')

            # Switch to Custom date range in Where time went: Executive summary, Merged per week,
            # and Heaviest merges all sync to that exact custom range.
            where.get_by_role('button', name='Custom').click()
            where.get_by_label('From (UTC)').fill('2026-12-01')
            where.get_by_label('To (UTC)').fill('2026-12-10')
            expect(cards.nth(0).locator('.cto-value')).to_have_text('1 PR merged', timeout=15000)
            expect(heaviest).to_contain_text('between 1 Dec 2026 and 10 Dec 2026', timeout=15000)
            expect(heaviest).to_contain_text('PR fix/cur-30d-terra')
            expect(heaviest).not_to_contain_text('PR fix/cur-7d-opus')
            weekly_custom_sum = sum(
                int(t) for t in weekly_panel.locator('.bars .total').all_inner_texts() if t.strip().isdigit()
            )
            assert weekly_custom_sum == 1, weekly_panel.inner_text()

            # Historical custom range outside the loaded weekly inventory shows unavailable
            # coverage instead of falling back to recent snapshot merges or claiming none exist.
            where.get_by_label('From (UTC)').fill('2025-01-01')
            where.get_by_label('To (UTC)').fill('2025-01-31')
            expect(cards.nth(0).locator('.cto-value')).to_have_text('0 PRs merged', timeout=15000)
            expect(weekly_panel).to_contain_text('Weekly breakdown is unavailable for this date range.', timeout=15000)
            expect(weekly_panel.locator('.bars')).to_have_count(0)
            expect(heaviest).to_contain_text('between 1 Jan 2025 and 31 Jan 2025', timeout=15000)
            expect(heaviest).to_contain_text('Heaviest merges are unavailable for this date range.')
            expect(heaviest).not_to_contain_text('PR fix/cur-7d-opus')
            expect(heaviest).not_to_contain_text('PR fix/cur-30d-terra')

            # Accessibility checks on Insights at desktop and phone widths.
            found = Axe().run(page).response['violations']
            assert not found, (scheme, 'insights-desktop', [(v['id'], v['nodes'][0]['target']) for v in found])
            page.set_viewport_size({'width': 375, 'height': 812})
            assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), scheme
            found = Axe().run(page).response['violations']
            assert not found, (scheme, 'insights-phone', [(v['id'], v['nodes'][0]['target']) for v in found])
            page.close()

            # Now screen at desktop AND phone widths: real rendered bounds check on long path card + axe.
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
            expect(now_page.get_by_role('region', name='Stories')).to_contain_text('Unassigned')
            expect(now_page.get_by_role('region', name='Stories')).not_to_contain_text('No owner yet')
            figures_text = now_page.get_by_role('region', name='Figures').inner_text()
            assert 'unknown' not in figures_text.lower(), figures_text
            assert '— waiting on people' in ' '.join(figures_text.split()), figures_text

            def assert_long_chip_contained(width_label):
                chip = planned.locator('.chip').first
                metrics = chip.evaluate('''card => {
                    const cardRect = card.getBoundingClientRect();
                    const title = card.querySelector('.chip-title');
                    const meta = card.querySelector('.chip-meta');
                    const tStyle = getComputedStyle(title);
                    const lh = parseFloat(tStyle.lineHeight) || parseFloat(tStyle.fontSize) * 1.4;
                    const tRect = title.getBoundingClientRect();
                    const mRect = meta.getBoundingClientRect();
                    return {
                        titleScrollW: title.scrollWidth,
                        titleClientW: title.clientWidth,
                        titleScrollH: title.scrollHeight,
                        titleClientH: title.clientHeight,
                        titleHeight: tRect.height,
                        maxTwoLines: lh * 2 + 2,
                        titleFitsX: tRect.left >= cardRect.left - 1 && tRect.right <= cardRect.right + 1,
                        metaFits: mRect.right <= cardRect.right + 1 && mRect.bottom <= cardRect.bottom + 1,
                        docNoOverflow: document.documentElement.scrollWidth <= window.innerWidth,
                    };
                }''')
                assert metrics['titleScrollW'] <= metrics['titleClientW'] + 1, (width_label, metrics)
                assert metrics['titleScrollH'] > metrics['titleClientH'], (width_label, metrics)
                assert metrics['titleHeight'] <= metrics['maxTwoLines'], (width_label, metrics)
                assert metrics['titleFitsX'] and metrics['metaFits'], (width_label, metrics)
                assert metrics['docNoOverflow'], (width_label, metrics)

            assert_long_chip_contained('desktop')
            found = Axe().run(
                now_page, options={'runOnly': ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']}
            ).response['violations']
            assert not found, (scheme, 'now-desktop', [(v['id'], v['nodes'][0]['target']) for v in found])

            now_page.set_viewport_size({'width': 375, 'height': 812})
            assert_long_chip_contained('phone')
            found = Axe().run(
                now_page, options={'runOnly': ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']}
            ).response['violations']
            assert not found, (scheme, 'now-phone', [(v['id'], v['nodes'][0]['target']) for v in found])
            now_page.close()
    finally:
        browser.close()
"""


@pytest.mark.platform
def test_1_unified_period_returns_previous_period_trends_time_split_reconciled_costs_and_approvals(
    team, tmp_path, monkeypatch,  # noqa: F811 -- pytest fixture
):
    _seed_period_history(team, tmp_path, monkeypatch)

    with live(team) as url:
        bad_code, _, bad_raw = get(url, "/board.json?page=cto&days=14")
        assert bad_code == 400 and "7, 30, or 90 days" in bad_raw.decode("utf-8"), (bad_code, bad_raw)

        c7, _, r7 = get(url, "/board.json?page=cto&days=7")
        c30, _, r30 = get(url, "/board.json?page=cto&days=30")
        c90, _, r90 = get(url, "/board.json?page=cto&days=90")
        assert c7 == 200 and c30 == 200 and c90 == 200
        d7, d30, d90 = json.loads(r7), json.loads(r30), json.loads(r90)

        # UTC calendar boundaries match Where time went exactly.
        assert (d7["period_from"], d7["period_to"]) == ("2026-12-14", "2026-12-20")
        assert (d30["period_from"], d30["period_to"]) == ("2026-11-21", "2026-12-20")
        assert (d90["period_from"], d90["period_to"]) == ("2026-09-22", "2026-12-20")

        # Distinct totals across 7d (1), 30d (2), 90d (4) and previous-period delta on 30d (2 vs 1 -> +100%).
        assert d7["shipped_total"] == 1
        assert d30["shipped_total"] == 2
        assert d90["shipped_total"] == 4
        assert d30["trends"]["merges_delta_pct"] == 100.0
        assert d30["time_split"] is not None and sum(d30["time_split"].values()) == 100

        # Monetary rework share ($0.60 / $0.75 = 80.0% on 7d) vs token share (50.0% on 7d).
        assert d7["ai_cost"]["rework_tax_pct"] == pytest.approx(50.0, abs=0.1)
        assert d7["ai_cost"]["rework_cost_pct"] == pytest.approx(80.0, abs=0.1)
        assert d30["ai_cost"]["rework_cost_pct"] == pytest.approx(60.0, abs=0.1)
        assert d30["ai_cost"]["merge_cost_usd"] == pytest.approx(d30["ai_cost"]["total_cost_usd"], abs=0.01)
        assert d30["ai_cost"]["by_model"][0]["model"] == "claude-opus-5-6", d30["ai_cost"]["by_model"]
        assert d30["ai_cost"]["by_model"][1]["model"] == "gpt-6.1-terra", d30["ai_cost"]["by_model"]

        # Actual approving reviewers only: Ben approved pr_7d (1), self-review & bot & mergedBy ignored -> Ana 0.
        people30 = {p["login"]: p for p in d30["people"]}
        assert people30["ben"]["approved_count"] == 1, people30
        assert people30["ana"]["approved_count"] == 0, people30
        assert people30["ana"]["shipped_6w"] == 1 and people30["ben"]["shipped_6w"] == 1
        assert people30["ana"]["share_pct"] == 50.0 and people30["ben"]["share_pct"] == 50.0

        # Historical custom range outside loaded weekly inventory returns null coverage (never empty recent fallback).
        c_hist, _, r_hist = get(url, "/board.json?page=cto&from=2025-01-01&to=2025-01-31")
        assert c_hist == 200, r_hist
        d_hist = json.loads(r_hist)
        assert d_hist["weekly_trends"] is None, d_hist["weekly_trends"]
        assert d_hist["heaviest_merges"] is None, d_hist["heaviest_merges"]

        # Custom from/to range endpoint works and refuses invalid reversed dates.
        bad_range, _, bad_range_raw = get(url, "/board.json?page=cto&from=2026-12-10&to=2026-12-01")
        assert bad_range == 400 and "earlier date first" in bad_range_raw.decode("utf-8"), (bad_range, bad_range_raw)
        c_custom, _, r_custom = get(url, "/board.json?page=cto&from=2026-12-01&to=2026-12-10")
        assert c_custom == 200, r_custom
        d_custom = json.loads(r_custom)
        assert d_custom["shipped_total"] == 1
        assert (d_custom["period_from"], d_custom["period_to"]) == ("2026-12-01", "2026-12-10")

        # Period reporting ignores the legacy sample cap (`last=1`).
        c_uncapped, _, r_uncapped = get(url, "/board.json?page=cto&days=30&last=1")
        assert c_uncapped == 200, r_uncapped
        assert json.loads(r_uncapped)["shipped_total"] == 2


@pytest.mark.platform
def test_3_period_reporting_does_not_truncate_at_200_merges(
    team, tmp_path, monkeypatch,  # noqa: F811 -- pytest fixture
):
    """220 current merges and 205 prior merges inside 30-day windows must report 220 and +7.3%,
    not 200 and 0.0%."""
    _clear_board_cache(team)
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setenv("FORGE_NOW", now.isoformat())
    ana = {"login": "ana", "name": "Ana Silva"}
    t_cur = now - timedelta(days=5)
    t_prior = now - timedelta(days=40)

    teammate = clone(team, tmp_path)
    files: dict[str, str] = {}
    prs: list[dict] = []
    num = 1
    for prefix, count, at in (("cur", 220, t_cur), ("pri", 205, t_prior)):
        started = (at - timedelta(minutes=10)).isoformat()
        ended = at.isoformat()
        for i in range(count):
            slug = f"{prefix}-{i}"
            files[f".factory/fixes/{slug}.json"] = json.dumps({
                "kind": "fix", "branch": f"fix/{slug}", "why": f"Fix {slug}",
                "done_when": "Done", "status": "merged", "owner": "Ana Silva",
                "finished": ended,
                "steps": [{"step": "start", "at": started}, {"step": "merged", "at": ended}],
            })
            prs.append(_pr(num, f"fix/{slug}", at, "", ana, [f".factory/fixes/{slug}.json"]))
            num += 1
    with monkeypatch.context() as dated:
        dated.setenv("GIT_AUTHOR_DATE", t_cur.isoformat())
        dated.setenv("GIT_COMMITTER_DATE", t_cur.isoformat())
        pushed(teammate, "Seed 425 merged fixes across two 30d windows", files)
    team.git("fetch", "-q", "origin")
    team.git("merge", "-q", "--ff-only", "origin/main")
    github(SimpleNamespace(repo=team, gh=team.gh), prs)
    _clear_board_cache(team)

    with live(team) as url:
        code, _, raw = get(url, "/board.json?page=cto&days=30")
        assert code == 200, raw
        data = json.loads(raw)
        assert data["shipped_total"] == 220, data["shipped_total"]
        assert data["items_analyzed"] == 220, data["items_analyzed"]
        assert data["trends"]["merges_delta_pct"] == pytest.approx(7.3, abs=0.1), data["trends"]


@pytest.mark.platform
def test_2_insights_unified_period_money_first_ui_and_clean_now_cards_accessible(
    team, tmp_path, monkeypatch,  # noqa: F811 -- pytest fixture
):
    now = _seed_period_history(team, tmp_path, monkeypatch)
    now_iso = now.isoformat()
    now_snapshot = {
        "repo_root": "/tmp/demo-repo",
        "repo_name": "demo-repo",
        "viewer": "ana",
        "snapshot": {"version": 1, "generated_at": now_iso},
        "team": {
            "needs_you": [],
            "counts": {"finished_last_7_days": {"parts": 2, "fixes": 0}},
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
                    {
                        "id": "DEMO-1/P3", "kind": "task", "title": "Merged billing tax check",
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
                    {"id": "DEMO-1/P3", "title": "Part 3", "status": "Merged"},
                ],
            },
        ],
    }
    with live(team) as url:
        browse(LIVE_BROWSER_SCRIPT, url, {"now_snapshot": now_snapshot})
