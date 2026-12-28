"""Capture high-resolution multi-team buyer demo screenshots of Forge's Now and Insights screens."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading

from forge.workflows import board_server


def _seed_demo_repo(root: Path) -> Path:
    top = root / "platform-suite"
    top.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=top, check=True)
    subprocess.run(["git", "config", "user.name", "Demo Bot"], cwd=top, check=True)
    subprocess.run(["git", "config", "user.email", "demo@example.com"], cwd=top, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/acme/platform-suite.git"], cwd=top, check=True)
    (top / "README.md").write_text("# Platform Suite Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=top, check=True)
    subprocess.run(["git", "commit", "-qm", "Initial commit"], cwd=top, check=True)
    return top


def _demo_payloads(now: datetime) -> tuple[dict, dict, dict]:
    iso = now.isoformat()
    recent_1 = (now - timedelta(hours=6)).isoformat()
    recent_2 = (now - timedelta(days=1)).isoformat()
    recent_3 = (now - timedelta(days=2)).isoformat()
    recent_4 = (now - timedelta(days=3)).isoformat()

    cto = {
        "period_days": 30,
        "trends_incomplete": False,
        "shipped_total": 56,
        "stories_completed": 14,
        "completed_stories_6w": 14,
        "weeks_counted": 4.3,
        "merges_per_week": 13.1,
        "gated_pct": 94.6,
        "pace_delta_pct": 16.7,
        "active_devs": 7,
        "merges_per_active_dev_week": 1.9,
        "merge_mix": {"parts": 35, "fixes": 18, "stories": 0, "outside_forge": 3},
        "trends": {
            "stories_delta_pct": 16.7,
            "merges_delta_pct": 14.3,
            "cycle_delta_pct": -14.7,
            "autonomy_delta_pct": 8.2,
            "cost_per_pr_delta_pct": -10.6,
            "cost_per_story_delta_pct": -11.8,
        },
        "median_cycle_seconds": 1740.0,
        "median_active_seconds": 766.0,
        "median_wait_seconds": 974.0,
        "median_unknown_seconds": 0.0,
        "time_split": {"active_pct": 44, "waiting_pct": 56, "untracked_pct": 0},
        "flow_efficiency_pct": 44.0,
        "measured_flow_items": 56,
        "partial_flow_items": 0,
        "median_human_touches": 1.0,
        "total_human_touches": 52,
        "unknown_human_touches": 0,
        "tracked_touch_items": 56,
        "zero_touch_pct": 48.2,
        "autonomous_merge_pct": 87.5,
        "median_story_touches": 2.0,
        "stories_with_touches": 14,
        "items_analyzed": 56,
        "reviewed_items": 56,
        "first_pass_clean": 42,
        "first_pass_clean_rate": 75.0,
        "unknown_review_outcome": 0,
        "total_extra_rounds": 17,
        "total_ci_failures": 6,
        "ci_failed_items": 5,
        "blocking_findings_caught": 34,
        "unknown_blocking_dispositions": 0,
        "blocking_findings_incomplete": False,
        "partial_history": False,
        "categories": {
            "Test / proof": 12,
            "Correctness / bug": 9,
            "Not done / scope": 6,
            "Simpler / over-engineering": 5,
            "Docs / sync": 2,
            "Other": 0,
        },
        "rework_items": [
            {"title": "Reconcile partial refunds across multi-currency invoices", "extra_rounds": 3, "ci_failures": 1},
            {"title": "Keep checkout webhook retries idempotent under timeout", "extra_rounds": 2, "ci_failures": 2},
            {"title": "Preserve keyboard focus during live queue refresh", "extra_rounds": 2, "ci_failures": 0},
        ],
        "ai_cost": {
            "status": "complete",
            "total_cost_usd": 154.00,
            "merge_cost_usd": 154.00,
            "cost_per_merge_usd": 2.75,
            "cost_per_story_usd": 11.00,
            "equivalent_cost_usd": 154.00,
            "equivalent_cost_status": "complete",
            "equivalent_cost_per_merge_usd": 2.75,
            "equivalent_cost_per_story_usd": 11.00,
            "priced_items": 56,
            "equivalent_priced_items": 56,
            "plan_only_items": 0,
            "measured_usage_items": 56,
            "usage_coverage_pct": 100.0,
            "story_reads_tokens": 20000000,
            "story_reads_cost_usd": 16.80,
            "story_reads_cost_status": "complete",
            "story_reads_equivalent_cost_usd": 16.80,
            "total_tokens": 224000000,
            "tokens_per_merge": 3642857,
            "by_activity": [
                {"activity": "build", "tokens": 148000000, "cost_usd": 96.40, "equivalent_cost_usd": 96.40,
                 "cost_status": "complete", "attempts": 104, "reported_attempts": 104},
                {"activity": "review", "tokens": 56000000, "cost_usd": 40.80, "equivalent_cost_usd": 40.80,
                 "cost_status": "complete", "attempts": 66, "reported_attempts": 66},
                {"activity": "read", "tokens": 20000000, "cost_usd": 16.80, "equivalent_cost_usd": 16.80,
                 "cost_status": "complete", "attempts": 20, "reported_attempts": 20},
            ],
            "by_model": [
                {"model": "claude-sonnet-5-6", "tokens": 98000000, "cost_usd": 84.20, "equivalent_cost_usd": 84.20,
                 "cost_status": "complete", "attempts": 86, "reported_attempts": 86, "billing": "api_key"},
                {"model": "gemini-helium", "tokens": 84000000, "cost_usd": 38.60, "equivalent_cost_usd": 38.60,
                 "cost_status": "complete", "attempts": 62, "reported_attempts": 62, "billing": "api_key"},
                {"model": "gpt-6.2-sol", "tokens": 34000000, "cost_usd": 21.40, "equivalent_cost_usd": 21.40,
                 "cost_status": "complete", "attempts": 32, "reported_attempts": 32, "billing": "api_key"},
                {"model": "claude-opus-5-6", "tokens": 8000000, "cost_usd": 9.80, "equivalent_cost_usd": 9.80,
                 "cost_status": "complete", "attempts": 10, "reported_attempts": 10, "billing": "api_key"},
            ],
            "rework_tax_pct": 18.4,
            "rework_cost_pct": 18.4,
            "equivalent_rework_cost_pct": 18.4,
        },
        "people": [
            {
                "name": "Aarav Mehta", "login": "aarav", "open": 2, "stories_owned": 1,
                "approved_count": 7, "shipped_6w": 8, "merges_per_week": 1.9, "share_pct": 14.0,
                "median_cycle_seconds": 1560.0, "first_pass_clean_rate": 75.0,
                "median_human_touches": 1.0, "tokens_per_merge": 3800000,
                "cost_per_merge_usd": 2.62, "cost_status": "complete",
                "repos": ["billing-api", "customer-portal"],
            },
            {
                "name": "Ananya Nair", "login": "ananya", "open": 1, "stories_owned": 1,
                "approved_count": 5, "shipped_6w": 6, "merges_per_week": 1.4, "share_pct": 11.0,
                "median_cycle_seconds": 2040.0, "first_pass_clean_rate": 66.7,
                "median_human_touches": 1.0, "tokens_per_merge": 4400000,
                "cost_per_merge_usd": 3.05, "cost_status": "complete",
                "repos": ["billing-api"],
            },
            {
                "name": "Deepa Menon", "login": "deepa", "open": 2, "stories_owned": 1,
                "approved_count": 9, "shipped_6w": 11, "merges_per_week": 2.6, "share_pct": 20.0,
                "median_cycle_seconds": 1320.0, "first_pass_clean_rate": 81.8,
                "median_human_touches": 0.0, "tokens_per_merge": 3500000,
                "cost_per_merge_usd": 2.48, "cost_status": "complete",
                "repos": ["customer-portal", "mobile-app"],
            },
            {
                "name": "Karthik Reddy", "login": "karthik", "open": 1, "stories_owned": 1,
                "approved_count": 15, "shipped_6w": 9, "merges_per_week": 2.1, "share_pct": 16.0,
                "median_cycle_seconds": 1740.0, "first_pass_clean_rate": 77.8,
                "median_human_touches": 1.0, "tokens_per_merge": 4000000,
                "cost_per_merge_usd": 2.74, "cost_status": "complete",
                "repos": ["billing-api", "mobile-app"],
            },
            {
                "name": "Priya Sharma", "login": "priya", "open": 1, "stories_owned": 1,
                "approved_count": 11, "shipped_6w": 7, "merges_per_week": 1.6, "share_pct": 12.0,
                "median_cycle_seconds": 1440.0, "first_pass_clean_rate": 85.7,
                "median_human_touches": 0.0, "tokens_per_merge": 3600000,
                "cost_per_merge_usd": 2.54, "cost_status": "complete",
                "repos": ["customer-portal"],
            },
            {
                "name": "Rohan Kulkarni", "login": "rohan", "open": 1, "stories_owned": 0,
                "approved_count": 5, "shipped_6w": 9, "merges_per_week": 2.1, "share_pct": 16.0,
                "median_cycle_seconds": 1860.0, "first_pass_clean_rate": 77.8,
                "median_human_touches": 1.0, "tokens_per_merge": 4200000,
                "cost_per_merge_usd": 2.92, "cost_status": "complete",
                "repos": ["mobile-app"],
            },
            {
                "name": "Vikram Rao", "login": "vikram", "open": 1, "stories_owned": 0,
                "approved_count": 4, "shipped_6w": 6, "merges_per_week": 1.4, "share_pct": 11.0,
                "median_cycle_seconds": 2280.0, "first_pass_clean_rate": 66.7,
                "median_human_touches": 1.0, "tokens_per_merge": 4500000,
                "cost_per_merge_usd": 3.12, "cost_status": "complete",
                "repos": ["billing-api", "customer-portal"],
            },
        ],
    }

    weeks = [(now - timedelta(weeks=w)).date().isoformat() for w in range(5, -1, -1)]
    team_weeks = [
        {"through": 9, "around": 1},
        {"through": 12, "around": 0},
        {"through": 10, "around": 1},
        {"through": 14, "around": 0},
        {"through": 12, "around": 1},
        {"through": 15, "around": 0},
    ]
    trends = {
        "weeks": weeks,
        "team": team_weeks,
        "people": [
            {"name": "Aarav Mehta", "login": "aarav", "weeks": [{"through": n} for n in (1, 2, 1, 2, 2, 2)]},
            {"name": "Ananya Nair", "login": "ananya", "weeks": [{"through": n} for n in (1, 1, 1, 2, 1, 2)]},
            {"name": "Deepa Menon", "login": "deepa", "weeks": [{"through": n} for n in (2, 3, 2, 3, 2, 3)]},
            {"name": "Karthik Reddy", "login": "karthik", "weeks": [{"through": n} for n in (1, 2, 2, 2, 2, 3)]},
            {"name": "Priya Sharma", "login": "priya", "weeks": [{"through": n} for n in (1, 1, 2, 2, 2, 1)]},
            {"name": "Rohan Kulkarni", "login": "rohan", "weeks": [{"through": n} for n in (2, 2, 1, 2, 2, 2)]},
            {"name": "Vikram Rao", "login": "vikram", "weeks": [{"through": n} for n in (1, 1, 1, 1, 1, 2)]},
        ],
    }

    snapshot = {
        "repo_root": "/demo/platform-suite",
        "repo_name": "platform-suite",
        "viewer": "aarav",
        "snapshot": {"version": 1, "generated_at": iso},
        "signoff": {"line": "", "open": []},
        "daily_start_to_merge": {
            "team": {"all": {"line": "Median start to merge today (UTC): 29m"}},
            "me": {"all": {"line": "Median start to merge today (UTC): 24m"}},
        },
        "team": {
            "needs_you": [
                {
                    "id": "OPS-5", "kind": "story", "reason": "approval",
                    "title": "Audit export retention controls",
                    "detail": "Plan ready for owner sign-off.",
                },
                {
                    "id": "PAY-14/P2", "kind": "task", "reason": "owner question",
                    "title": "Keep prorated credits on annual downgrades",
                    "question": "Should unused annual balance apply automatically to the next monthly invoice?",
                    "question_accepted": True, "recipient_login": "aarav",
                },
                {
                    "id": "sso-timeout", "kind": "fix", "reason": "merge",
                    "title": "Retry transient SSO metadata timeouts",
                    "detail": "Checks passed and review is clean.",
                },
            ],
            "counts": {"finished_last_7_days": {"parts": 10, "fixes": 4}},
            "trends": trends,
            "heaviest_merges": {
                "partial": False,
                "groups": [
                    {
                        "model": "claude-sonnet-5-6",
                        "rows": [
                            {"title": "Multi-currency invoice reconciliation", "stage": "Build", "cost_usd": 6.40, "tokens": 7400000,
                             "reported": 4, "runs": 4, "url": "https://github.com/acme/platform-suite/pull/241"},
                            {"title": "Checkout webhook idempotency guards", "stage": "Review", "cost_usd": 4.50, "tokens": 5200000,
                             "reported": 3, "runs": 3, "url": "https://github.com/acme/platform-suite/pull/238"},
                        ],
                    },
                    {
                        "model": "gemini-helium",
                        "rows": [
                            {"title": "Offline push sync conflict resolver", "stage": "Build", "cost_usd": 2.80, "tokens": 6100000,
                             "reported": 3, "runs": 3, "url": "https://github.com/acme/platform-suite/pull/235"},
                        ],
                    },
                ],
            },
        },
        "items": [
            {
                "id": "PAY-14", "kind": "story", "title": "Multi-currency billing reconciliation", "stage": "working", "owner": "aarav",
                "children": [
                    {"id": "PAY-14/P1", "kind": "task", "title": "Currency rounding helpers", "stage": "merged",
                     "owner": "aarav", "merged_at": recent_1, "total_seconds": 1560,
                     "time_breakdown": {"waiting_for_owner": 220, "nothing_running": 0},
                     "part_position": "Part 1 of 4", "story_status": "In progress"},
                    {"id": "PAY-14/P2", "kind": "task", "title": "Prorated credit rules for annual downgrades", "stage": "reviewing",
                     "owner": "aarav"},
                    {"id": "PAY-14/P3", "kind": "task", "title": "Export reconciled ledger CSV for finance audits", "stage": "working",
                     "owner": "karthik"},
                    {"id": "PAY-14/P4", "kind": "task", "title": "Update invoice PDF tax breakdown layout", "stage": "Can start now",
                     "owner": "deepa"},
                ],
            },
            {
                "id": "CHK-8", "kind": "story", "title": "Resilient checkout webhooks", "stage": "working", "owner": "ananya",
                "children": [
                    {"id": "CHK-8/P1", "kind": "task", "title": "Idempotency key store for webhook events", "stage": "ready",
                     "owner": "ananya"},
                    {"id": "CHK-8/P2", "kind": "task", "title": "Dead-letter alert digest for failed retries", "stage": "merged",
                     "owner": "ananya", "merged_at": recent_2, "total_seconds": 1820,
                     "time_breakdown": {"waiting_for_owner": 260, "nothing_running": 0},
                     "part_position": "Part 1 of 2", "story_status": "In progress"},
                ],
            },
            {
                "id": "MOB-11", "kind": "story", "title": "Offline sync queue for mobile app", "stage": "working", "owner": "deepa",
                "children": [
                    {"id": "MOB-11/P1", "kind": "task", "title": "Persist pending mutations across app restarts", "stage": "working",
                     "owner": "rohan"},
                    {"id": "MOB-11/P2", "kind": "task", "title": "Reconcile stale drafts on reconnect", "stage": "reviewing",
                     "owner": "deepa"},
                    {"id": "MOB-11/P3", "kind": "task", "title": "Surface sync conflict banner in settings", "stage": "Can start now",
                     "owner": "priya"},
                ],
            },
            {
                "id": "API-19", "kind": "story", "title": "Usage metering webhook stream", "stage": "working", "owner": "karthik",
                "children": [
                    {"id": "API-19/P1", "kind": "task", "title": "Batch meter events before Stripe sync", "stage": "working",
                     "owner": "vikram"},
                    {"id": "API-19/P2", "kind": "task", "title": "Verify signing key rotation window", "stage": "reviewing",
                     "owner": "ananya"},
                ],
            },
            {
                "id": "sso-timeout", "kind": "fix", "title": "Retry transient SSO metadata timeouts",
                "stage": "ready", "owner": "priya", "children": [],
            },
            {
                "id": "tax-rounding", "kind": "fix", "title": "Round regional VAT line items before invoice sum",
                "stage": "Waiting", "owner": "vikram", "children": [],
            },
            {
                "id": "flaky-lock", "kind": "fix", "title": "Fix duplicate lock acquisition on worker restart",
                "stage": "merged", "owner": "karthik", "merged_at": recent_3, "total_seconds": 1740,
                "time_breakdown": {"waiting_for_owner": 240, "nothing_running": 0}, "children": [],
            },
            {
                "id": "portal-search", "kind": "fix", "title": "Keep customer filter state across pagination",
                "stage": "merged", "owner": "vikram", "merged_at": recent_4, "total_seconds": 1680,
                "time_breakdown": {"waiting_for_owner": 245, "nothing_running": 0}, "children": [],
            },
            *[
                {
                    "id": f"merged-recent-{idx}", "kind": "fix" if idx % 3 == 0 else "task",
                    "title": title, "stage": "merged", "owner": owner,
                    "merged_at": (now - timedelta(days=3, hours=idx * 4)).isoformat(),
                    "total_seconds": 1700,
                    "time_breakdown": {"waiting_for_owner": 240, "nothing_running": 0},
                    "children": [],
                }
                for idx, (title, owner) in enumerate([
                    ("Cache tax jurisdiction lookups per org", "aarav"),
                    ("Stream PDF receipts without buffering", "ananya"),
                    ("Guard webhook replay timestamp skew", "deepa"),
                    ("Trim trailing whitespace on billing emails", "karthik"),
                    ("Deduplicate nightly usage rollup rows", "priya"),
                    ("Persist mobile session refresh tokens", "rohan"),
                    ("Emit structured audit log for plan changes", "vikram"),
                    ("Restore keyboard focus on modal close", "aarav"),
                    ("Compress invoice archive exports", "ananya"),
                    ("Validate currency codes on API upsert", "deepa"),
                ], start=1)
            ],
        ],
        "dependency_maps": [
            {
                "id": "PAY-14", "title": "Multi-currency billing reconciliation", "stage": "working", "owner": "aarav",
                "parts": [
                    {"id": "PAY-14/P1", "title": "Currency rounding", "status": "Merged"},
                    {"id": "PAY-14/P2", "title": "Prorated credits", "status": "Running"},
                    {"id": "PAY-14/P3", "title": "Finance CSV export", "status": "Running"},
                    {"id": "PAY-14/P4", "title": "Invoice PDF layout", "status": "Waiting"},
                ],
            },
            {
                "id": "CHK-8", "title": "Resilient checkout webhooks", "stage": "working", "owner": "ananya",
                "parts": [
                    {"id": "CHK-8/P1", "title": "Idempotency store", "status": "Running"},
                    {"id": "CHK-8/P2", "title": "Dead-letter digest", "status": "Merged"},
                ],
            },
            {
                "id": "MOB-11", "title": "Offline sync queue for mobile app", "stage": "working", "owner": "deepa",
                "parts": [
                    {"id": "MOB-11/P1", "title": "Persist mutations", "status": "Running"},
                    {"id": "MOB-11/P2", "title": "Reconcile stale drafts", "status": "Running"},
                    {"id": "MOB-11/P3", "title": "Conflict banner", "status": "Waiting"},
                ],
            },
            {
                "id": "API-19", "title": "Usage metering webhook stream", "stage": "working", "owner": "karthik",
                "parts": [
                    {"id": "API-19/P1", "title": "Batch meter events", "status": "Running"},
                    {"id": "API-19/P2", "title": "Signing key rotation", "status": "Running"},
                ],
            },
            {
                "id": "OPS-5", "title": "Audit export retention controls", "stage": "planned", "owner": "priya",
                "parts": [
                    {"id": "OPS-5/P1", "title": "Retention policy settings", "status": "Can start now"},
                    {"id": "OPS-5/P2", "title": "Archive verification job", "status": "Waiting"},
                ],
            },
        ],
        "queue": [],
        "lanes": {"agents": {"entries": []}},
    }

    start_date = (now - timedelta(days=29)).date().isoformat()
    end_date = now.date().isoformat()
    # 56 finished items over 30 days (14 stories, 24 standalone parts, 18 fixes) = 27h (97,200s):
    # Running = 44% (building 30% + reviews/reads 6% + own tests 3% + waiting for CI 5%)
    # Waiting = 56% (approval 18% + merge 16% + answer 10% + queue 6% + dependency 4% + between 2%)
    demo_time_rows = [
        ("PAY-13", "story", "Multi-currency settlement ledger", 3240, recent_1),
        ("PAY-14/P1", "task", "Currency rounding helpers", 1560, recent_1),
        ("CHK-8/P2", "task", "Dead-letter alert digest for failed retries", 1820, recent_2),
        ("flaky-lock", "fix", "Fix duplicate lock acquisition on worker restart", 1740, recent_3),
        ("portal-search", "fix", "Keep customer filter state across pagination", 1680, recent_4),
    ]
    kind_cycle = (["story"] * 13) + (["task"] * 22) + (["fix"] * 16)
    for idx, kind in enumerate(kind_cycle, start=1):
        at_iso = (now - timedelta(days=3 + (idx * 26) // len(kind_cycle), hours=(idx * 3) % 20)).isoformat()
        secs = 2700 if kind == "story" else (1500 if kind == "task" else 1170)
        demo_time_rows.append((
            f"HIST-{idx}" if kind == "story" else (f"HIST-{idx}/P1" if kind == "task" else f"fix-{idx}"),
            kind,
            f"Completed {kind} delivery {idx}",
            secs,
            at_iso,
        ))
    # Adjust last item so individual durations sum to exactly 97,200s (27h).
    diff = 97200 - sum(row[3] for row in demo_time_rows)
    last_id, last_kind, last_title, last_secs, last_at = demo_time_rows[-1]
    demo_time_rows[-1] = (last_id, last_kind, last_title, max(300, last_secs + diff), last_at)

    def _split_row(total_s: int) -> dict:
        b = round(total_s * 0.30)
        r = round(total_s * 0.05)
        c = round(total_s * 0.01)
        t = round(total_s * 0.03)
        ci = round(total_s * 0.05)
        appr = round(total_s * 0.18)
        mrg = round(total_s * 0.16)
        ans = round(total_s * 0.10)
        line = round(total_s * 0.06)
        dep = round(total_s * 0.04)
        btw = total_s - (b + r + c + t + ci + appr + mrg + ans + line + dep)
        return {
            "building": b, "reviewing": r, "cold_read": c, "own_tests": t,
            "waiting_for_ci": ci, "waiting_in_line": line, "waiting_for_approval": appr,
            "waiting_for_answer": ans, "waiting_for_merge": mrg,
            "waiting_for_dependency": dep, "waiting_for_default_branch": 0,
            "between_steps": max(0, btw), "unmeasured": 0,
        }

    item_time = {
        "from": start_date,
        "to": end_date,
        "counts": {"story": 14, "task": 24, "fix": 18},
        "total_seconds": 97200,
        "missing_elapsed_count": 0,
        "incomplete": False,
        "seconds": {
            "building": 29160, "reviewing": 4860, "cold_read": 972, "own_tests": 2916,
            "waiting_for_ci": 4860, "waiting_in_line": 5832, "waiting_for_approval": 17496,
            "waiting_for_answer": 9720, "waiting_for_merge": 15552,
            "waiting_for_dependency": 3888, "waiting_for_default_branch": 0,
            "between_steps": 1944, "unmeasured": 0,
        },
        "items": [
            {
                "id": item_id, "kind": kind, "title": title, "merged_at": merged_at,
                "item_time": {"total_seconds": secs, "seconds": _split_row(secs)},
            }
            for item_id, kind, title, secs, merged_at in demo_time_rows
        ],
    }
    cto["weekly_trends"] = trends
    cto["heaviest_merges"] = snapshot["team"]["heaviest_merges"]
    return snapshot, cto, item_time


CAPTURE_SCRIPT = r"""
import json, os, sys
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import expect, sync_playwright

url, out_dir, payload_raw = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
snapshot, cto, item_time = payload_raw['snapshot'], payload_raw['cto'], payload_raw['item_time']

def route_demo(page):
    def handle(route):
        u = route.request.url
        if 'board.json' not in u:
            route.continue_()
            return
        if 'page=cto' in u:
            body = cto
        elif 'page=item-time' in u:
            body = item_time
        else:
            body = snapshot
        route.fulfill(status=200, content_type='application/json', body=json.dumps(body))
    page.on('pageerror', lambda err: print('PAGEERROR:', err, file=sys.stderr))
    page.on('console', lambda msg: print('CONSOLE:', msg.type, msg.text, file=sys.stderr) if msg.type == 'error' else None)
    page.route('**/board.json?*', handle)

with sync_playwright() as p:
    browser = p.chromium.launch(
        channel='chrome',
        executable_path=os.environ.get('PLAYWRIGHT_CHROME_EXECUTABLE_PATH'),
        headless=True,
        args=['--no-sandbox'],
    )
    try:
        for scheme in ('light', 'dark'):
            page = browser.new_page(
                viewport={'width': 1440, 'height': 900},
                device_scale_factor=2,
                color_scheme=scheme,
            )
            route_demo(page)
            page.goto(url)
            expect(page.get_by_role('region', name='In flight')).to_be_visible(timeout=60000)
            expect(page.get_by_role('status')).to_have_text('Live', timeout=60000)
            violations = Axe().run(
                page, options={'runOnly': ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']}
            ).response['violations']
            assert not violations, (scheme, 'now', [(v['id'], v['nodes'][0]['target']) for v in violations])
            page.screenshot(path=os.path.join(out_dir, f'now-{scheme}.png'))
            page.close()

            page = browser.new_page(
                viewport={'width': 1440, 'height': 900},
                device_scale_factor=2,
                color_scheme=scheme,
            )
            route_demo(page)
            page.goto(url + '#insights')
            expect(page.get_by_role('region', name='Executive summary').locator('.cto-card')).to_have_count(4, timeout=60000)
            expect(page.get_by_role('region', name='People', exact=True).locator('tbody tr')).to_have_count(7, timeout=30000)
            violations = Axe().run(
                page, options={'runOnly': ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']}
            ).response['violations']
            assert not violations, (scheme, 'insights', [(v['id'], v['nodes'][0]['target']) for v in violations])
            page.screenshot(path=os.path.join(out_dir, f'insights-top-{scheme}.png'))
            page.screenshot(path=os.path.join(out_dir, f'insights-{scheme}.png'), full_page=True)
            people_panel = page.get_by_role('region', name='People', exact=True)
            people_panel.scroll_into_view_if_needed()
            page.screenshot(path=os.path.join(out_dir, f'insights-people-{scheme}.png'))
            page.close()
    finally:
        browser.close()
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path(".local/board-demo"), help="Directory for PNG screenshots")
    args = parser.parse_args()
    out_dir = args.out.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="forge-board-demo-") as tmp:
        top = _seed_demo_repo(Path(tmp))
        snapshot, cto, item_time = _demo_payloads(datetime.now(timezone.utc))
        snapshots = board_server.Snapshots(top)
        token = secrets.token_urlsafe(24)
        server = board_server.ThreadingHTTPServer(("127.0.0.1", 0), board_server.handler(snapshots, token))
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_address[1]}/?token={token}"
        try:
            uv = shutil.which("uv") or "uv"
            done = subprocess.run(
                [uv, "run", "--no-project", "--python", "3.11",
                 "--with", "playwright==1.55.0", "--with", "axe-playwright-python==0.1.4",
                 "python", "-c", CAPTURE_SCRIPT, url, str(out_dir),
                 json.dumps({"snapshot": snapshot, "cto": cto, "item_time": item_time})],
                capture_output=True, text=True, encoding="utf-8", timeout=240,
            )
            if done.returncode != 0:
                sys.stderr.write(done.stdout + done.stderr)
                return done.returncode
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
    print(f"Saved high-resolution board demo screenshots to {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
