# SPDX-License-Identifier: Apache-2.0
"""The owner report view (#438): one derived model for the HTML page and CSV.

``owner_view`` takes the finished, floored report dictionary (the output of
``reach_around.funnel.release.release_report`` or ``build_report``) and nothing
else. It reads no export and no raw table, so it can print no figure that the
floored report does not already hold. Every number it adds is arithmetic on two
printed numbers (a click rate, a change against the previous window, a bar
width), never a new cut of the data.

Click rate is defined once, here: clicks divided by page views, same window and
same bot class filter (likely human page views), computed only when both counts
are printable under the floor. A value above 100 is never printed as such: the
shown value is capped at 100 and flagged, and the raw counts stay beside it.
The per-link figure is labeled "clicks per 100 views of the page" because a
link has no views of its own.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from reach_around.config.kit import COMMUNITY_PLATFORMS
from reach_around.config.numbers import STALE_DAYS
from reach_around.funnel.floor import FLOOR

RATE_CAP = 100.0
CAPPED_NOTE = "capped at 100: clicks exceed views in this cut"
RATE_LABEL = "clicks per 100 page views"
LINK_RATE_LABEL = "clicks per 100 views of the page"
FOLDED_COUNTRY = "other"
UNKNOWN_NOTE = "unknown or folded (no country recorded)"
AUDIENCE_METRICS: frozenset[str] = frozenset({"followers", "subscribers", "members"})
COMMUNITY_METRICS: frozenset[str] = frozenset({"members"})
SOURCE_LABELS: dict[str, str] = {"api": "API", "hand_kept": "hand-kept"}
NOT_AVAILABLE = "not available"
VIEWS_PER_1000_LABEL = "link-page views per 1,000 followers"
CLICKS_PER_1000_LABEL = "link clicks per 1,000 followers"
NOT_YET = {
    "sources": "Clicks and click rate by source need source-attributed clicks "
    "for the same population as the views; the released clicks by "
    "source are in the table beside it.",
    "devices": "Clicks and click rate by device, browser and system are not "
    "collected for the same cut as views yet.",
    "countries": "Click rate by country needs clicks and views for the same "
    "cut; the released clicks by country are in the table beside it.",
}


def rate(clicks: int | None, views: int | None) -> dict[str, Any]:
    """Click rate for two printable counts, or an empty rate."""
    if clicks is None or views is None or views <= 0:
        return {"value": None, "capped": False}
    raw = clicks * 100 / views
    if raw > RATE_CAP:
        return {"value": RATE_CAP, "capped": True}
    return {"value": round(raw, 1), "capped": False}


def _change(now: int | float | None, before: int | float | None) -> float | None:
    """Percent change between two printable figures; None unless both exist."""
    if now is None or before is None or before <= 0:
        return None
    return round((now - before) * 100 / before, 1)


def _state(report: dict[str, Any], table: str, key: str) -> str:
    """ok, below_floor, withheld (a small remainder made the cut unsafe) or
    not_in_export."""
    funnel = report["funnel"]
    if table in funnel["missing"]:
        return "not_in_export"
    if funnel[key] is None:
        if key == "page_views" and report["bots"].get("views_withheld"):
            return "withheld"
        return "below_floor"
    return "ok"


def _tiles(report: dict[str, Any]) -> dict[str, Any]:
    funnel = report["funnel"]
    prev = report["previous"]
    views, clicks = funnel["page_views"], funnel["clicks"]
    now_rate = rate(clicks, views)
    prev_rate = rate(prev["clicks"], prev["page_views"])
    points = None
    if now_rate["value"] is not None and prev_rate["value"] is not None:
        points = round(now_rate["value"] - prev_rate["value"], 1)
    views_state = _state(report, "view_daily", "page_views")
    clicks_state = _state(report, "click_events", "clicks")
    if now_rate["value"] is not None:
        rate_state = "ok"
    elif "withheld" in (views_state, clicks_state):
        rate_state = "withheld"
    elif "not_in_export" in (views_state, clicks_state):
        rate_state = "not_in_export"
    elif "below_floor" in (views_state, clicks_state):
        rate_state = "below_floor"
    else:
        rate_state = "unavailable"
    return {
        "views": {
            "state": views_state,
            "value": views,
            "previous": prev["page_views"],
            "change_percent": _change(views, prev["page_views"]),
        },
        "clicks": {
            "state": clicks_state,
            "value": clicks,
            "previous": prev["clicks"],
            "change_percent": _change(clicks, prev["clicks"]),
        },
        "click_rate": {
            "state": rate_state,
            "value": now_rate["value"],
            "capped": now_rate["capped"],
            "previous": prev_rate["value"],
            "change_points": points,
            "label": RATE_LABEL,
        },
        "previous_window": {"since": prev["since"], "until": prev["until"]},
    }


def _series_status(day_gap: bool, series_state: str, value: int | None) -> str:
    """gap, not_in_export, withheld, below_floor or ok for one series on one day."""
    if day_gap:
        return "gap"
    if series_state in ("not_in_export", "withheld"):
        return series_state
    return "ok" if value is not None else "below_floor"


def _coverage(report: dict[str, Any]) -> dict[str, Any]:
    """Collection coverage for the window (#402); figures that span a gap say so."""
    cov = report["coverage"]
    return {
        "status": cov["status"],
        "spans_gap": bool(report["funnel"]["spans_collection_gap"]),
        "gap_days": cov["gap_days"],
        "partial_days": cov["partial_days"],
    }


def _daily(report: dict[str, Any]) -> dict[str, Any]:
    daily = report["daily"]
    cov = report["coverage"]
    collection = {g["day"]: "gap" for g in cov["gaps"]}
    collection.update({p["day"]: "partial" for p in cov["partial"]})
    rows = []
    for d in daily["days"]:
        r = rate(d["clicks"], d["views"])
        v_status = _series_status(d["gap"], daily["views_state"], d["views"])
        c_status = _series_status(d["gap"], daily["clicks_state"], d["clicks"])
        if d["gap"]:
            rate_status = "gap"
        elif "below_floor" in (v_status, c_status):
            rate_status = "below_floor"
        elif r["value"] is None:
            rate_status = "withheld"
        else:
            rate_status = "ok"
        rows.append(
            {
                "day": d["day"],
                "views": d["views"],
                "views_status": v_status,
                "clicks": d["clicks"],
                "clicks_status": c_status,
                "rate": r["value"],
                "rate_status": rate_status,
                "rate_capped": r["capped"],
                "collection": collection.get(d["day"], ""),
            }
        )
    return {
        "timezone": "UTC",
        "views_state": daily["views_state"],
        "clicks_state": daily["clicks_state"],
        "days": rows,
    }


def _table(section: dict[str, Any]) -> dict[str, Any]:
    rows = [{"label": r["label"], "views": r["views"]} for r in section["rows"]]
    top = max((r["views"] for r in rows), default=0)
    for r in rows:
        r["bar_percent"] = round(r["views"] * 100 / top) if top else 0
    return {
        "state": section["state"],
        "rows": rows,
        "below_floor": section["other_below_floor"],
        "more_rows": section["more_rows"],
    }


def _links(report: dict[str, Any]) -> dict[str, Any]:
    section = report["links"]
    views = report["funnel"]["page_views"]
    rows = []
    for r in section["rows"]:
        rt = rate(r["views"], views)
        rows.append(
            {
                "label": r["label"],
                "clicks": r["views"],
                "rate": rt["value"],
                "rate_capped": rt["capped"],
            }
        )
    top = max((r["clicks"] for r in rows), default=0)
    for r in rows:
        r["bar_percent"] = round(r["clicks"] * 100 / top) if top else 0
    return {
        "state": section["state"],
        "rate_label": LINK_RATE_LABEL,
        "rows": rows,
        "below_floor": section["other_below_floor"],
        "more_rows": section["more_rows"],
    }


def _released(section: dict[str, Any], key: str) -> dict[str, Any]:
    """Clicks per source or per country from a released period, or its state."""
    if section["state"] != "ok":
        return {"state": section["state"], "rows": []}
    totals = section["sources"] if key == "source" else section["countries"]
    rows = [{"label": r[key], "clicks": r["clicks"]} for r in totals]
    return {"state": "ok", "rows": rows}


def _pairs(section: dict[str, Any], key: str) -> dict[str, Any]:
    if section["state"] != "ok":
        return {"state": section["state"], "rows": []}
    destination_totals = {
        row["destination"]: row["clicks"] for row in section["destinations"]
    }
    return {
        "state": "ok",
        "rows": [
            {
                "label": c[key],
                "destination": c["destination"],
                "clicks": c["clicks"],
                "ratio": round(
                    c["clicks"] * 100 / destination_totals[c["destination"]], 1
                ),
            }
            for c in section["cells"]
        ],
    }


def _floor_count(raw: Any, floor: int) -> tuple[int | None, str, str]:
    """Apply the privacy floor to one aggregate audience count.

    Missing data is always ``not_available`` (never zero). Counts of 1 to
    ``floor - 1`` are suppressed to ``Under <floor>``.
    """
    if raw is None or isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return None, "not_available", NOT_AVAILABLE
    if 0 < raw < floor:
        return None, "below_floor", f"Under {floor}"
    return raw, "ok", str(raw)


def _traffic_display(value: int | None, state: str, floor: int) -> str:
    if state == "ok" and value is not None:
        return str(value)
    if state == "below_floor":
        return f"Under {floor}"
    if state == "withheld":
        return "withheld"
    return NOT_AVAILABLE


def _per_1000(
    numerator: int | None,
    num_state: str,
    denominator: int | None,
    den_state: str,
    floor: int,
) -> dict[str, Any]:
    """Derived ratio per 1,000 audience, computed only when both sides are
    available and at or above the privacy floor."""
    if (
        num_state == "ok"
        and den_state == "ok"
        and numerator is not None
        and denominator is not None
        and numerator >= floor
        and denominator >= floor
    ):
        val = round(numerator * 1000 / denominator, 1)
        return {"state": "ok", "value": val, "display": str(val)}
    if "withheld" in (num_state, den_state):
        return {"state": "withheld", "value": None, "display": "withheld"}
    if (
        "below_floor" in (num_state, den_state)
        or (numerator is not None and 0 < numerator < floor)
        or (denominator is not None and 0 < denominator < floor)
    ):
        return {
            "state": "below_floor",
            "value": None,
            "display": "below the privacy floor",
        }
    return {"state": "not_available", "value": None, "display": NOT_AVAILABLE}


def _combine_group(
    rows: list[dict[str, Any]], *, include_largest: bool
) -> dict[str, Any]:
    """Sum one group of floored audience rows without leaking a small cell."""
    if not rows:
        out: dict[str, Any] = {
            "state": "not_available",
            "value": None,
            "display": NOT_AVAILABLE,
            "platform_count": 0,
            "any_stale": False,
        }
        if include_largest:
            out["largest_single"] = None
        return out
    any_stale = any(bool(r["stale"]) for r in rows)
    if any(r["state"] == "below_floor" for r in rows):
        out = {
            "state": "withheld",
            "value": None,
            "display": "below the privacy floor",
            "platform_count": len(rows),
            "any_stale": any_stale,
        }
        if include_largest:
            out["largest_single"] = None
        return out
    ok_rows = [r for r in rows if r["state"] == "ok" and isinstance(r["value"], int)]
    if not ok_rows:
        out = {
            "state": "not_available",
            "value": None,
            "display": NOT_AVAILABLE,
            "platform_count": 0,
            "any_stale": any_stale,
        }
        if include_largest:
            out["largest_single"] = None
        return out
    total = sum(int(r["value"]) for r in ok_rows)
    out = {
        "state": "ok",
        "value": total,
        "display": str(total),
        "platform_count": len(ok_rows),
        "any_stale": any_stale,
    }
    if include_largest:
        largest = max(int(r["value"]) for r in ok_rows)
        out["largest_single"] = largest if len(ok_rows) >= 2 else None
    return out


def audience_overview(
    report: dict[str, Any], *, stale_days: int = STALE_DAYS
) -> dict[str, Any]:
    """Aggregate-only Audience Overview block for the unified owner report (#411).

    Reads only the already-floored ``report`` dictionary (never raw exports,
    lead tables, imported Beacons history, or private-provider analytics).
    Combines platform followers, subscribers and members (with as-of dates,
    API vs hand-kept labels, stale flags and the privacy floor) alongside
    floored link-page traffic and derived ratios per 1,000 followers.
    """
    raw_floor = report.get("floor", FLOOR)
    floor = max(int(raw_floor), FLOOR) if isinstance(raw_floor, int) else FLOOR
    tiles = _tiles(report)
    views_tile = tiles["views"]
    clicks_tile = tiles["clicks"]
    rate_tile = tiles["click_rate"]
    spans_gap = bool(report["funnel"]["spans_collection_gap"])

    social = report.get("social")
    raw_series = (
        social.get("platforms", [])
        if isinstance(social, dict) and isinstance(social.get("platforms"), list)
        else []
    )

    rows: list[dict[str, Any]] = []
    for series in raw_series:
        if not isinstance(series, dict):
            continue
        metric = series.get("metric")
        platform = series.get("platform")
        latest = series.get("latest")
        if (
            not isinstance(platform, str)
            or not isinstance(metric, str)
            or metric not in AUDIENCE_METRICS
            or not isinstance(latest, dict)
        ):
            continue
        source = latest.get("source")
        if not isinstance(source, str) or source not in SOURCE_LABELS:
            continue

        value, state, display = _floor_count(latest.get("value"), floor)
        as_of_utc = (
            latest["as_of_utc"] if isinstance(latest.get("as_of_utc"), str) else None
        )
        as_of_date = as_of_utc[:10] if as_of_utc and len(as_of_utc) >= 10 else None
        as_of_display = (
            latest["as_of_display"]
            if isinstance(latest.get("as_of_display"), str)
            else None
        )
        raw_stale = series.get("stale_days")
        age_days: int | None
        if isinstance(raw_stale, int) and not isinstance(raw_stale, bool):
            days_old = max(raw_stale, 0)
            age_days = days_old
            is_stale = days_old > stale_days
        else:
            age_days = None
            is_stale = False

        kind = (
            "community"
            if metric in COMMUNITY_METRICS or platform in COMMUNITY_PLATFORMS
            else "audience"
        )
        if kind == "audience":
            ratio_info = _per_1000(
                views_tile["value"],
                views_tile["state"],
                value,
                state,
                floor,
            )
            views_per_1000 = ratio_info["value"]
            views_per_1000_state = ratio_info["state"]
        else:
            views_per_1000 = None
            views_per_1000_state = "not_available"

        rows.append(
            {
                "platform": platform,
                "metric": metric,
                "kind": kind,
                "value": value,
                "state": state,
                "display": display,
                "as_of_utc": as_of_utc,
                "as_of_date": as_of_date,
                "as_of_display": as_of_display,
                "source": source,
                "source_label": SOURCE_LABELS[source],
                "stale_days": age_days,
                "stale": is_stale,
                "stale_limit_days": stale_days,
                "corrected": bool(latest.get("corrected", False)),
                "definition": (
                    latest["definition"]
                    if isinstance(latest.get("definition"), str)
                    else None
                ),
                "era": latest["era"] if isinstance(latest.get("era"), str) else None,
                "views_per_1000": views_per_1000,
                "views_per_1000_state": views_per_1000_state,
            }
        )

    # Pick one primary row per platform so a platform with multiple audience or
    # community metrics is not double-counted (followers wins for audience;
    # members wins for community).
    primary_by_platform: dict[str, dict[str, Any]] = {}
    community_by_platform: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row["kind"] == "audience":
            existing = primary_by_platform.get(row["platform"])
            if existing is None or (
                existing["metric"] != "followers" and row["metric"] == "followers"
            ):
                primary_by_platform[row["platform"]] = row
        elif row["kind"] == "community":
            existing = community_by_platform.get(row["platform"])
            if existing is None or (
                existing["metric"] != "members" and row["metric"] == "members"
            ):
                community_by_platform[row["platform"]] = row
    primary_audience = list(primary_by_platform.values())
    community_rows = list(community_by_platform.values())

    combined_followers = _combine_group(primary_audience, include_largest=True)
    community_members = _combine_group(community_rows, include_largest=False)

    views_ratio = _per_1000(
        views_tile["value"],
        views_tile["state"],
        combined_followers["value"],
        combined_followers["state"],
        floor,
    )
    clicks_ratio = _per_1000(
        clicks_tile["value"],
        clicks_tile["state"],
        combined_followers["value"],
        combined_followers["state"],
        floor,
    )

    any_stale = any(bool(r["stale"]) for r in rows)
    notes = [
        "Aggregate owner-only overview. No personal data, visitor identifiers, "
        "or lead rows.",
        f"Counts under the privacy floor ({floor}) print as Under {floor} "
        "and withhold combined totals and ratios.",
        "Missing data is labeled not available, never zero.",
        "People who follow on more than one platform are counted more than "
        "once; combined followers is not a deduplicated unique count.",
        "Community members (Discord, Matrix) are listed separately and not "
        "added to follower totals.",
        "Link-page views per 1,000 followers compares site-wide floored "
        "link-page views against follower counts; it is a ratio, not platform "
        "attribution.",
    ]
    if any_stale:
        notes.append(
            f"One or more platform counts are stale (older than {stale_days} days)."
        )
    if spans_gap:
        notes.append(
            "Link-page traffic spans a collection gap; counts and ratios cover "
            "only the time collected."
        )

    return {
        "state": "ok" if rows else "not_available",
        "floor": floor,
        "stale_limit_days": stale_days,
        "platforms": rows,
        "combined_followers": combined_followers,
        "community_members": community_members,
        "traffic": {
            "page_views": {
                "state": views_tile["state"],
                "value": views_tile["value"],
                "display": _traffic_display(
                    views_tile["value"], views_tile["state"], floor
                ),
            },
            "clicks": {
                "state": clicks_tile["state"],
                "value": clicks_tile["value"],
                "display": _traffic_display(
                    clicks_tile["value"], clicks_tile["state"], floor
                ),
            },
            "click_rate": {
                "state": rate_tile["state"],
                "value": rate_tile["value"],
                "capped": rate_tile["capped"],
                "label": rate_tile["label"],
                "display": (
                    f"{rate_tile['value']}"
                    + (" (capped)" if rate_tile["capped"] else "")
                    if rate_tile["state"] == "ok" and rate_tile["value"] is not None
                    else (
                        "below the privacy floor"
                        if rate_tile["state"] == "below_floor"
                        else _traffic_display(None, rate_tile["state"], floor)
                    )
                ),
            },
            "spans_collection_gap": spans_gap,
        },
        "ratios": {
            "views_per_1000_followers": {
                **views_ratio,
                "label": VIEWS_PER_1000_LABEL,
            },
            "clicks_per_1000_followers": {
                **clicks_ratio,
                "label": CLICKS_PER_1000_LABEL,
            },
        },
        "notes": notes,
    }


def _stale_text(row: dict[str, Any]) -> str:
    if not row["stale"]:
        return "fresh"
    days = row.get("stale_days")
    return f"stale ({days}d old)" if isinstance(days, int) else "stale"


def _md_cell(value: object) -> str:
    text = str(value).replace("\r", " ").replace("\n", " ")
    return text.replace("|", "\\|").strip()


def audience_overview_lines(overview: dict[str, Any]) -> list[str]:
    """Plain-text lines for the Audience Overview block in the unified report."""
    lines = ["", "Audience overview (aggregate, owner only)"]
    combined = overview["combined_followers"]
    comm = overview["community_members"]
    traffic = overview["traffic"]
    ratios = overview["ratios"]
    gap_suffix = " (spans collection gap)" if traffic["spans_collection_gap"] else ""

    lines.append(
        f"  Combined followers (non-deduplicated): {combined['display']}"
        + (
            f" across {combined['platform_count']} platform(s)"
            if combined["state"] == "ok" and combined["platform_count"]
            else ""
        )
    )
    if combined.get("largest_single") is not None:
        lines.append(f"  Largest single audience: {combined['largest_single']}")
    if comm["platform_count"] or comm["state"] != "not_available":
        lines.append(
            f"  Community members (separate): {comm['display']}"
            + (
                f" across {comm['platform_count']} platform(s)"
                if comm["state"] == "ok" and comm["platform_count"]
                else ""
            )
        )
    lines.append(
        f"  Link-page views{gap_suffix}: {traffic['page_views']['display']}  |  "
        f"Link clicks{gap_suffix}: {traffic['clicks']['display']}  |  "
        f"Click rate: {traffic['click_rate']['display']}"
    )
    lines.append(
        f"  Views per 1,000 followers{gap_suffix}: "
        f"{ratios['views_per_1000_followers']['display']}"
    )
    lines.append(
        f"  Clicks per 1,000 followers{gap_suffix}: "
        f"{ratios['clicks_per_1000_followers']['display']}"
    )
    if not overview["platforms"]:
        lines.append("  Platform counts: not available")
    else:
        for row in overview["platforms"]:
            as_of = row["as_of_date"] or NOT_AVAILABLE
            as_of_text = f"{as_of} UTC" if as_of != NOT_AVAILABLE else as_of
            ratio_str = (
                f"  views/1k: {row['views_per_1000']}"
                if row["views_per_1000"] is not None
                else ""
            )
            stale_str = f", {_stale_text(row)}" if row["stale"] else ""
            lines.append(
                f"  {row['platform']} {row['metric']}: {row['display']} "
                f"(as of {as_of_text}, {row['source_label']}{stale_str}){ratio_str}"
            )
    for note in overview["notes"]:
        lines.append(f"  {note}")
    return lines


def render_audience_overview_markdown(overview: dict[str, Any]) -> str:
    """Markdown rendering of the aggregate Audience Overview block (#411)."""
    combined = overview["combined_followers"]
    comm = overview["community_members"]
    traffic = overview["traffic"]
    ratios = overview["ratios"]
    gap_suffix = " (spans collection gap)" if traffic["spans_collection_gap"] else ""

    lines = [
        "## Audience overview",
        "",
        f"- Combined followers (non-deduplicated): {_md_cell(combined['display'])}",
    ]
    if combined.get("largest_single") is not None:
        lines.append(
            f"- Largest single audience: {_md_cell(combined['largest_single'])}"
        )
    lines.append(f"- Community members (separate): {_md_cell(comm['display'])}")
    lines.append(
        f"- Link-page views{gap_suffix}: {_md_cell(traffic['page_views']['display'])}"
    )
    lines.append(f"- Link clicks{gap_suffix}: {_md_cell(traffic['clicks']['display'])}")
    lines.append(
        f"- Click rate{gap_suffix}: {_md_cell(traffic['click_rate']['display'])}"
    )
    lines.append(
        f"- Views per 1,000 followers{gap_suffix}: "
        f"{_md_cell(ratios['views_per_1000_followers']['display'])}"
    )
    lines.append(
        f"- Clicks per 1,000 followers{gap_suffix}: "
        f"{_md_cell(ratios['clicks_per_1000_followers']['display'])}"
    )
    lines.append("")
    if not overview["platforms"]:
        lines.append("Platform audience counts: not available.")
    else:
        lines.append(
            "| Platform | Metric | Count | As of (UTC) | Source | Freshness | "
            "Views per 1,000 |"
        )
        lines.append("| --- | --- | ---: | --- | --- | --- | ---: |")
        for row in overview["platforms"]:
            as_of = row["as_of_date"] or NOT_AVAILABLE
            ratio_state = row.get("views_per_1000_state")
            if row["views_per_1000"] is not None:
                ratio_cell = str(row["views_per_1000"])
            elif ratio_state == "withheld":
                ratio_cell = "withheld"
            elif ratio_state == "below_floor":
                ratio_cell = "below the privacy floor"
            else:
                ratio_cell = NOT_AVAILABLE
            lines.append(
                "| "
                + " | ".join(
                    (
                        _md_cell(row["platform"]),
                        _md_cell(row["metric"]),
                        _md_cell(row["display"]),
                        _md_cell(as_of),
                        _md_cell(row["source_label"]),
                        _md_cell(_stale_text(row)),
                        _md_cell(ratio_cell),
                    )
                )
                + " |"
            )
    lines.append("")
    for note in overview["notes"]:
        lines.append(f"- {_md_cell(note)}")
    return "\n".join(lines) + "\n"


def owner_view(report: dict[str, Any]) -> dict[str, Any]:
    period = report["period"]
    geo = report["geography"]
    countries = _table(geo)
    if geo["level"] == "country":
        for r in countries["rows"]:
            if r["label"] == FOLDED_COUNTRY:
                r["note"] = UNKNOWN_NOTE
    release = report["release"]
    # ad-hoc: the REQUESTED window, which can be wider than the span of days
    # that have rows; released: the fixed period bounds (already in "period")
    asked = report.get("window") or {}
    if release["period"] is None and asked.get("since") and asked.get("until"):
        window = {"since": asked["since"], "until": asked["until"]}
    else:
        window = {"since": period["since"], "until": period["until"]}
    window_days = None
    if window["since"] and window["until"]:
        first = date.fromisoformat(window["since"])
        window_days = (date.fromisoformat(window["until"]) - first).days + 1
    patterns = report["patterns"]
    pattern_clicks = _table(patterns["clicks"])
    for row in pattern_clicks["rows"]:
        row["clicks"] = row.pop("views")
    has_audience = "social" in report or "audience_overview" in report
    return {
        **({"anonymous": report["anonymous"]} if "anonymous" in report else {}),
        **(
            {
                "audience_overview": (
                    report["audience_overview"]
                    if "audience_overview" in report
                    else audience_overview(report)
                )
            }
            if has_audience
            else {}
        ),
        "site": report["site"],
        "timezone": "UTC",
        "floor": report["floor"],
        "window": window,
        "days_with_data": (None if release["period"] else period.get("days_with_data")),
        "window_days": window_days,
        "period": release["period"],
        "released": release["period"] is not None,
        "counted_classes": report["counted_classes"],
        "coverage": _coverage(report),
        "tiles": _tiles(report),
        "daily": _daily(report),
        "patterns": {
            "day_timezone": patterns["day_timezone"],
            "hour_timezone": patterns["hour_timezone"],
            "views": _table(patterns["views"]),
            "clicks": pattern_clicks,
        },
        "links": _links(report),
        "social_icons": _links({**report, "links": report["social_icons"]}),
        "sources": _table(report["sources"]),
        "devices": _table(report["devices"]),
        "browsers": _table(report["browsers"]),
        "systems": _table(report["systems"]),
        "countries": {"level": geo["level"], **countries},
        "clicks_by_source": _released(report["click_matrix"], "source"),
        "clicks_by_country": _released(report["click_countries"], "country"),
        "source_by_destination": _pairs(report["click_matrix"], "source"),
        "country_by_destination": _pairs(report["click_countries"], "country"),
        "capacity_warning": report["capacity"]["warning"],
        "era": report.get("era"),
        "display": report.get("display"),
        "not_yet": NOT_YET,
    }
