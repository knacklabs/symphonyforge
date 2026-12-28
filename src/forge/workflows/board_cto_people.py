"""Alphabetical, author-credited per-developer efficiency metrics for the CTO board."""

from __future__ import annotations

import statistics
from typing import Any

from forge.workflows import usage_rates

Item = dict[str, Any]


def _identity(login: str | None, name: str | None) -> str | None:
    if isinstance(login, str) and login.strip():
        return f"login:{login.strip().casefold()}"
    if isinstance(name, str) and name.strip():
        return f"name:{name.strip().casefold()}"
    return None


def _person_entry(
    ident: str,
    people: dict[str, Item],
    *,
    login: str | None = None,
    name: str | None = None,
) -> Item:
    clean_login = login.strip() if isinstance(login, str) and login.strip() else None
    clean_name = name.strip() if isinstance(name, str) and name.strip() else None
    existing = people.get(ident)
    if existing is None:
        existing = {
            "name": clean_name or clean_login or "Unknown",
            "login": clean_login,
            "open": 0,
            "stories_owned": 0,
            "approved_count": 0,
            "period_shipped": 0,
            "shipped_6w": None,
            "cycle_values": [],
            "reviewed_items": 0,
            "first_pass_clean": 0,
            "touch_values": [],
            "usage_groups": [],
            "usage_incomplete": False,
            "usage_tokens": 0,
            "measured_usage_items": 0,
            "priced_items": 0,
            "priced_cost_usd": 0.0,
            "equiv_priced_items": 0,
            "equiv_cost_usd": 0.0,
        }
        people[ident] = existing
    else:
        if clean_login and not existing["login"]:
            existing["login"] = clean_login
        if clean_name and existing["name"] in ("Unknown", existing["login"]):
            existing["name"] = clean_name
    return existing


def _owner_identity(
    row: Item,
    by_name: dict[str, str],
    by_login: dict[str, str],
) -> tuple[str | None, str | None, str | None]:
    raw_owner = row.get("owner")
    owner_name = raw_owner.strip() if isinstance(raw_owner, str) and raw_owner.strip() else None
    raw_login = row.get("developer_login")
    owner_login = raw_login.strip() if isinstance(raw_login, str) and raw_login.strip() else None
    # Match insights.js: prefer developer_login when present; when owner is a display name
    # without a login, merge into an existing person with the same case-insensitive name or login.
    if owner_login:
        return _identity(owner_login, owner_name), owner_login, owner_name
    if owner_name:
        key = owner_name.casefold()
        matched = by_login.get(key) or by_name.get(key)
        if matched:
            return matched, None, owner_name
        login = owner_name if " " not in owner_name else None
        return _identity(login, owner_name), login, owner_name
    return None, None, None


def _author_identity(
    row: Item,
    pr: Item | None,
    by_login: dict[str, str],
    by_name: dict[str, str] | None = None,
) -> tuple[str | None, str | None, str | None]:
    pr_author = (pr or {}).get("author")
    if not isinstance(pr_author, dict):
        pr_author = {}
    login = pr_author.get("login") or row.get("started_by_login")
    name = pr_author.get("name") or row.get("started_by") or login
    clean_login = login.strip() if isinstance(login, str) and login.strip() else None
    clean_name = name.strip() if isinstance(name, str) and name.strip() else None
    if not clean_login and clean_name:
        key = clean_name.casefold()
        matched = by_login.get(key) or (by_name.get(key) if by_name else None)
        if matched:
            return matched, None, clean_name
    return _identity(clean_login, clean_name), clean_login, clean_name


def _format_person_row(
    person: Item,
    *,
    period_days: int | None,
    total_period_shipped: int,
    trends_incomplete: bool,
    period_incomplete: bool,
    weeks_counted: int | None,
    shipped_total: int | None,
) -> Item:
    if period_days is not None:
        shipped_6w = person["period_shipped"]
        merges_per_week = round(shipped_6w * 7.0 / period_days, 1) if period_days > 0 else None
        if period_incomplete:
            share_pct = None
        else:
            share_pct = round(100.0 * shipped_6w / total_period_shipped, 1) if total_period_shipped > 0 else 0.0
    else:
        shipped_6w = person["shipped_6w"]
        if shipped_6w is None and not trends_incomplete:
            shipped_6w = 0
        merges_per_week = (
            round(shipped_6w / weeks_counted, 1)
            if shipped_6w is not None and weeks_counted is not None and weeks_counted > 0
            else None
        )
        if trends_incomplete or shipped_6w is None or shipped_total is None:
            share_pct = None
        elif shipped_total > 0:
            share_pct = round(100.0 * shipped_6w / shipped_total, 1)
        else:
            share_pct = 0.0

    reviewed = person["reviewed_items"]
    clean = person["first_pass_clean"]
    cycle_values = person["cycle_values"]
    touch_values = person["touch_values"]
    usage_est = usage_rates.estimate_cost(
        person["usage_groups"],
        has_legacy_unknown=person["usage_incomplete"],
    )
    equiv_usage_est = usage_rates.estimate_cost(
        person["usage_groups"],
        has_legacy_unknown=person["usage_incomplete"],
        include_non_api=True,
    )
    measured_usage = person["measured_usage_items"]
    priced_items = person["priced_items"]
    equiv_priced_items = person["equiv_priced_items"]
    return {
        "name": person["name"],
        "login": person["login"],
        "open": person["open"],
        "stories_owned": person["stories_owned"],
        "approved_count": person["approved_count"],
        "shipped_6w": shipped_6w,
        "merges_per_week": merges_per_week,
        "share_pct": share_pct,
        "median_cycle_seconds": round(statistics.median(cycle_values), 1) if cycle_values else None,
        "reviewed_items": reviewed,
        "first_pass_clean": clean,
        "first_pass_clean_rate": round(100.0 * clean / reviewed, 1) if reviewed > 0 else None,
        "median_human_touches": round(statistics.median(touch_values), 1) if touch_values else None,
        "tokens_per_merge": round(person["usage_tokens"] / measured_usage) if measured_usage > 0 else None,
        "cost_per_merge_usd": round(person["priced_cost_usd"] / priced_items, 2) if priced_items > 0 else None,
        "cost_status": usage_est["status"],
        "equivalent_cost_per_merge_usd": round(person["equiv_cost_usd"] / equiv_priced_items, 2) if equiv_priced_items > 0 else None,
        "equivalent_cost_status": equiv_usage_est["status"],
    }


def _record_approver(pr: Item | None, people: dict[str, Item]) -> None:
    """Credit actual approving human reviewers from GitHub PR reviews (excluding self-reviews and bots)."""
    if not isinstance(pr, dict):
        return
    raw_reviews = pr.get("reviews")
    reviews = raw_reviews.get("nodes") if isinstance(raw_reviews, dict) else raw_reviews
    if not isinstance(reviews, list):
        return
    pr_author = pr.get("author") if isinstance(pr.get("author"), dict) else {}
    author_login = str(pr_author.get("login") or "").strip().casefold()
    seen: set[str] = set()
    for review in reviews:
        if not isinstance(review, dict):
            continue
        if str(review.get("state") or "").upper() != "APPROVED":
            continue
        reviewer = review.get("author")
        if not isinstance(reviewer, dict):
            continue
        if reviewer.get("__typename") == "Bot" or reviewer.get("is_bot") is True:
            continue
        rev_login = str(reviewer.get("login") or "").strip()
        if not rev_login or rev_login.casefold().endswith("[bot]") or rev_login.casefold() == author_login:
            continue
        rev_name = reviewer.get("name") or rev_login
        rev_ident = _identity(rev_login, rev_name)
        if not rev_ident or rev_ident in seen:
            continue
        seen.add(rev_ident)
        _person_entry(rev_ident, people, login=rev_login, name=rev_name)["approved_count"] += 1


def _week_total(weeks: Any) -> int | None:
    if not isinstance(weeks, list) or not weeks or any(not isinstance(w, dict) for w in weeks):
        return None
    return sum(int(w.get("through") or 0) + int(w.get("around") or 0) for w in weeks)


def _count_extra_period_prs(
    period_prs: list[Item] | None,
    counted_numbers: set[int],
    counted_branches: set[str],
    people: dict[str, Item],
    by_login: dict[str, str],
    by_name: dict[str, str],
) -> None:
    """Count merged period PRs outside Forge item metrics (such as around-Forge merges) in People shares."""
    for pr in period_prs or []:
        if not isinstance(pr, dict):
            continue
        number = pr.get("number")
        branch = pr.get("headRefName")
        if (isinstance(number, int) and number in counted_numbers) or (
            isinstance(branch, str) and branch and branch in counted_branches
        ):
            continue
        _record_approver(pr, people)
        ident, login, name = _author_identity({}, pr, by_login, by_name)
        if ident:
            _person_entry(ident, people, login=login, name=name)["period_shipped"] += 1


def build_people(
    view: Item,
    item_metrics: list[Item],
    *,
    trends_incomplete: bool,
    weeks_counted: int | None,
    shipped_total: int | None,
    row_authors: dict[str, tuple[str | None, str | None]] | None = None,
    period_days: int | None = None,
    period_incomplete: bool = False,
    period_prs: list[Item] | None = None,
) -> list[Item]:
    """Build alphabetical, unranked per-developer rows with author-first efficiency attribution.

    Open work (`open`) and `stories_owned` retain assigned `owner` / `developer_login`.
    Efficiency metrics (`shipped_6w`, `merges_per_week`, `share_pct`, `median_cycle_seconds`,
    `reviewed_items`, `first_pass_clean`, `first_pass_clean_rate`, `median_human_touches`)
    credit the PR author / starter (`started_by_login` / PR `author` login).
    """
    people: dict[str, Item] = {}
    trends = (view.get("team") or {}).get("trends")
    trend_people = trends.get("people") if isinstance(trends, dict) else None
    expected_weeks = len(trends.get("weeks") or []) if isinstance(trends, dict) else 0

    if isinstance(trend_people, list):
        for entry in trend_people:
            if not isinstance(entry, dict):
                continue
            login = entry.get("login")
            name = entry.get("name")
            ident = _identity(login, name)
            if not ident:
                continue
            person = _person_entry(ident, people, login=login, name=name)
            if not trends_incomplete:
                weeks = entry.get("weeks")
                if isinstance(weeks, list) and len(weeks) == expected_weeks:
                    person["shipped_6w"] = _week_total(weeks)
                else:
                    person["shipped_6w"] = None

    all_rows = [
        (
            {**row, "started_by": row_authors[row["id"]][0], "started_by_login": row_authors[row["id"]][1]}
            if row_authors and row.get("id") in row_authors and not row.get("started_by") and not row.get("started_by_login")
            else row
        )
        for parent in view.get("items") or []
        if isinstance(parent, dict)
        for row in (parent, *(child for child in parent.get("children") or [] if isinstance(child, dict)))
    ]

    by_login: dict[str, str] = {
        str(person["login"]).casefold(): ident
        for ident, person in people.items()
        if person.get("login")
    }
    name_idents: dict[str, set[str]] = {}

    def _note_known(login: Any, name: Any) -> None:
        clean_login = login.strip() if isinstance(login, str) and login.strip() else None
        clean_name = name.strip() if isinstance(name, str) and name.strip() else None
        if clean_login:
            ident = f"login:{clean_login.casefold()}"
            by_login[clean_login.casefold()] = ident
            if clean_name:
                name_idents.setdefault(clean_name.casefold(), set()).add(ident)

    for person in people.values():
        _note_known(person.get("login"), person.get("name"))
    for row in all_rows:
        _note_known(row.get("started_by_login"), row.get("started_by"))
        _note_known(row.get("developer_login"), row.get("owner"))
    for metric in item_metrics:
        pr_author = (metric.get("pr") or {}).get("author")
        if isinstance(pr_author, dict):
            _note_known(pr_author.get("login"), pr_author.get("name"))
    for pr in period_prs or []:
        pr_author = pr.get("author") if isinstance(pr, dict) else None
        if isinstance(pr_author, dict):
            _note_known(pr_author.get("login"), pr_author.get("name"))

    by_name: dict[str, str] = {
        key: next(iter(idents)) for key, idents in name_idents.items() if len(idents) == 1
    }

    for row in all_rows:
        # Ensure merged/open item authors appear in the table even without trend rows.
        author_ident, author_login, author_name = _author_identity(row, None, by_login, by_name)
        if author_ident:
            person = _person_entry(author_ident, people, login=author_login, name=author_name)
            if person.get("name") and str(person["name"]).casefold() not in name_idents:
                by_name.setdefault(str(person["name"]).casefold(), author_ident)

    for row in all_rows:
        owner_ident, owner_login, owner_name = _owner_identity(row, by_name, by_login)
        if owner_ident:
            person = _person_entry(owner_ident, people, login=owner_login, name=owner_name)
            if person.get("name") and str(person["name"]).casefold() not in name_idents:
                by_name.setdefault(str(person["name"]).casefold(), owner_ident)
            if person.get("name"):
                by_name.setdefault(str(person["name"]).casefold(), owner_ident)
            kind = row.get("kind")
            stage = row.get("stage")
            if kind == "story":
                if stage != "done" and row.get("state") != "done":
                    person["stories_owned"] += 1
            elif stage not in ("merged", "done"):
                person["open"] += 1

    counted_pr_numbers: set[int] = set()
    counted_branches: set[str] = set()
    for metric in item_metrics:
        row = metric["row"]
        pr = metric.get("pr")
        if isinstance(pr, dict):
            if isinstance(pr.get("number"), int):
                counted_pr_numbers.add(pr["number"])
            if isinstance(pr.get("headRefName"), str) and pr["headRefName"]:
                counted_branches.add(pr["headRefName"])
        if isinstance(row.get("branch"), str) and row["branch"]:
            counted_branches.add(row["branch"])
        _record_approver(pr, people)
        ident, login, name = _author_identity(row, pr, by_login, by_name)
        if not ident:
            continue
        person = _person_entry(ident, people, login=login, name=name)
        person["period_shipped"] += 1
        cycle = metric.get("total_seconds")
        if isinstance(cycle, (int, float)) and not isinstance(cycle, bool) and cycle >= 0:
            person["cycle_values"].append(float(cycle))
        if metric.get("reviewed"):
            person["reviewed_items"] += 1
            if metric.get("first_pass_clean"):
                person["first_pass_clean"] += 1
        touches = metric.get("touches")
        if isinstance(touches, int) and not isinstance(touches, bool) and touches >= 0:
            person["touch_values"].append(touches)
        usage = metric.get("usage")
        if isinstance(usage, dict):
            person["usage_groups"].extend(usage.get("groups") or [])
            if usage.get("incomplete_history"):
                person["usage_incomplete"] = True
            person["usage_tokens"] += int(usage.get("tokens") or 0)
            if usage.get("measured"):
                person["measured_usage_items"] += 1
            est = usage.get("estimate") or {}
            if est.get("usd") is not None:
                person["priced_items"] += 1
                person["priced_cost_usd"] += float(est["usd"])
            equiv_est = usage.get("equivalent_estimate") or {}
            if equiv_est.get("usd") is not None:
                person["equiv_priced_items"] += 1
                person["equiv_cost_usd"] += float(equiv_est["usd"])

    _count_extra_period_prs(period_prs, counted_pr_numbers, counted_branches, people, by_login, by_name)

    total_period_shipped = sum(p["period_shipped"] for p in people.values())
    result = [
        _format_person_row(
            person,
            period_days=period_days,
            total_period_shipped=total_period_shipped,
            trends_incomplete=trends_incomplete,
            period_incomplete=period_incomplete,
            weeks_counted=weeks_counted,
            shipped_total=shipped_total,
        )
        for person in people.values()
    ]
    result.sort(key=lambda entry: (str(entry["name"]).casefold(), str(entry["login"] or "").casefold()))
    return result
