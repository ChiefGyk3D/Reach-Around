# SPDX-License-Identifier: Apache-2.0
"""Collected platform figures for the kit's analytics tabs (issue #1257).

The kit's per-platform analytics tiles used to be typed. The Instagram, TikTok
and Threads collectors already gather many of the same figures into the history
file. This is the one reader that lets the build take the latest of them, and
nothing else in the build reads the history's insight figures
(``reach_around.counts.insights.OWNER_REPORT_ONLY`` still holds for every other
path: the link page, the public files and the report).

What it makes, for a platform that already has a row in ``kit.analytics``:

* **Tiles.** One gated tile per figure in ``KIT_FIGURES``, with its window in its
  label ("Reach, last 7 days") and its own UTC day. A window is never relabeled:
  a 7-day figure is never shown as 30 days. A figure whose window the vendor
  defines (the Threads engagement total and the vendor-window views) has no
  honest label, so it is not read at all.
* **The 30-day change.** Computed from the stored follower history when two
  points 28 to 32 days apart exist and the earlier one is 5 or more; otherwise
  left out. Once a history file is read, a typed percent is never shown for these
  platforms.
* **Demographics.** Instagram follower age, gender and country counts, turned
  into shares. The collector has no age split by gender and no cities, so those
  are left out, never worked out. The entry is gated like a typed one.

Where a collected value exists, the typed value for the same field is ignored and
the build says so, naming the typed field, so the owner can drop it from the
config. Typed fields stay in the model for now.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from reach_around.config import SiteConfig
from reach_around.config.kit import (
    AnalyticsStat,
    Demographic,
    KitConfig,
    PlatformAnalytics,
)
from reach_around.counts.history import (
    INSTAGRAM_INSIGHTS_PROVIDER,
    History,
    HistoryError,
    Record,
    Series,
    history_stat,
    parse_as_of,
    read_history,
)
from reach_around.funnel.floor import FLOOR


@dataclass(frozen=True)
class Figure:
    """One stored metric the kit may read, and how it is labeled."""

    metric: str
    base: str  # what is counted; a typed tile with this name is replaced
    window: str  # the stated window, as the stored metric name has it


# The only insight figures the kit reads, by platform slug. Each window is the one
# its stored name and its note state. Not read: ``views_vendor_window`` and
# Threads ``engagement_7d`` (the vendor defines their window, so no label would
# be true).
KIT_FIGURES: Mapping[str, tuple[Figure, ...]] = {
    "instagram": (
        Figure("reach_7d", "Reach", "last 7 days"),
        Figure("views_7d", "Views", "last 7 days"),
        Figure("interactions_7d", "Interactions", "last 7 days"),
        Figure("engaged_7d", "Accounts engaged", "last 7 days"),
        Figure("link_taps_7d", "Profile link taps", "last 7 days"),
    ),
    "tiktok": (
        Figure("videos_28d", "Videos posted", "last 28 days"),
        Figure("video_views_28d", "Views of videos posted", "last 28 days"),
        Figure(
            "video_engagement_28d",
            "Likes, comments and shares on videos posted",
            "last 28 days",
        ),
    ),
    "threads": (Figure("views_7d", "Views", "last 7 days"),),
}
# The platforms whose typed 30-day percent is replaced once a history is read.
COLLECTED_PLATFORMS = frozenset(KIT_FIGURES)

MAX_AGE_DAYS = 30  # an older figure is not used (its window would be stale)
CHANGE_SPAN = range(28, 33)  # days between the two follower points
MAX_COUNTRIES = 10
_MAX_STATS = 20  # the model's cap on tiles per row
_PERCENT_RANGE = (-100.0, 1_000_000.0)  # the model's range for the change

_AGE_NAMES = {
    "13_17": "13-17",
    "18_24": "18-24",
    "25_34": "25-34",
    "35_44": "35-44",
    "45_54": "45-54",
    "55_64": "55-64",
    "65_up": "65+",
    "other": "Other",
}


@dataclass(frozen=True)
class Collected:
    """What the history holds for the kit, already turned into kit values."""

    stats: Mapping[str, tuple[AnalyticsStat, ...]] = field(default_factory=dict)
    change: Mapping[str, float] = field(default_factory=dict)
    # the newest collected follower count and its day, per platform that has a
    # change: shown beside the change, so the two always agree
    followers: Mapping[str, tuple[int, date]] = field(default_factory=dict)
    demographics: Mapping[str, Demographic] = field(default_factory=dict)
    notes: tuple[str, ...] = ()


def _days_between(first: str, last: str) -> int:
    return (parse_as_of(last).date() - parse_as_of(first).date()).days


def _api_series(
    history: History, platform: str, metric: str, provider: str | None
) -> Series:
    """The points of one stored metric that a collector wrote (``source`` api,
    with the provider tag the collector sets): a hand-entered or imported record
    of the same name is never read."""
    return Series(
        [
            r
            for r in history.records
            if r.platform == platform
            and r.metric == metric
            and r.source == "api"
            and r.api_provider == provider
        ]
    )


def _provider(platform: str) -> str | None:
    return INSTAGRAM_INSIGHTS_PROVIDER if platform == "instagram" else None


def _stats(
    history: History, platform: str, today: date, notes: list[str]
) -> tuple[AnalyticsStat, ...]:
    out: list[AnalyticsStat] = []
    for spec in KIT_FIGURES[platform]:
        points = _api_series(history, platform, spec.metric, _provider(platform))
        latest = points.points()[-1:] or None
        if latest is None:
            continue
        day = parse_as_of(latest[0].as_of_utc).date()
        age = (today - day).days
        if age < 0 or age > MAX_AGE_DAYS:
            notes.append(
                f"collected {platform} {spec.base.lower()} is dated {day.isoformat()} "
                "and is not used (out of date or in the future)"
            )
            continue
        tile = AnalyticsStat.model_validate(
            {
                "label": f"{spec.base}, {spec.window}",
                "value": latest[0].value,
                "as_of": day,
            }
        )
        tile._collected = True  # noqa: SLF001 (the model's own private flag)
        out.append(tile)
    return tuple(out)


def _change(
    history: History, platform: str, today: date
) -> tuple[float, int, date] | None:
    """The follower change over about 30 days, in percent, from two stored
    points, with the newest count and its day (the row shows that count beside
    the change); ``None`` when there is no such pair or either point is under
    the privacy floor (the change could pin a small count)."""
    points = Series(
        [
            r
            for r in history.records
            # only what the follower collector wrote: source api, no provider tag
            if r.platform == platform
            and r.metric == "followers"
            and r.source == "api"
            and r.api_provider is None
        ]
    ).points()
    if not points:
        return None
    last = points[-1]
    if not 0 <= (today - parse_as_of(last.as_of_utc).date()).days <= 7:
        return None
    pairs = [
        (abs(_days_between(p.as_of_utc, last.as_of_utc) - 30), p)
        for p in points
        if _days_between(p.as_of_utc, last.as_of_utc) in CHANGE_SPAN
    ]
    if not pairs:
        return None
    earlier = min(pairs, key=lambda pair: (pair[0], pair[1].as_of_utc))[1]
    if earlier.value < FLOOR or last.value < FLOOR:
        return None
    percent = round((last.value - earlier.value) * 100 / earlier.value, 1)
    return percent, last.value, parse_as_of(last.as_of_utc).date()


def _shares(counts: Sequence[int]) -> list[int]:
    """Whole-percent shares of the total that add up to exactly 100 (largest
    remainder)."""
    total = sum(counts)
    if total <= 0:
        return [0] * len(counts)
    base = [c * 100 // total for c in counts]
    order = sorted(range(len(counts)), key=lambda i: (-(counts[i] * 100 % total), i))
    for i in order[: 100 - sum(base)]:
        base[i] += 1
    return base


def _demographic(history: History, platform: str, today: date) -> Demographic | None:
    by_metric: dict[str, list[Record]] = {}
    for r in history.records:
        if (
            r.platform == platform
            and r.api_provider == INSTAGRAM_INSIGHTS_PROVIDER
            and r.source == "api"
            and r.metric.startswith("fdemo_")
        ):
            by_metric.setdefault(r.metric, []).append(r)
    # Corrections apply: each cell is the last point of its corrected series.
    latest: dict[str, tuple[str, int]] = {}
    for metric, records in by_metric.items():
        points = Series(records).points()
        if points:
            latest[metric] = (points[-1].as_of_utc, points[-1].value)
    if not latest:
        return None
    day = max(parse_as_of(stamp).date() for stamp, _ in latest.values())
    if not 0 <= (today - day).days <= MAX_AGE_DAYS:
        return None
    same = {
        m: v for m, (stamp, v) in latest.items() if parse_as_of(stamp).date() == day
    }

    def group(dim: str) -> dict[str, int]:
        """The cells of one breakdown. A cell under the privacy floor is summed
        into ``other`` here too, whatever the collector did: the collector folds
        them, but the reader never trusts a stored file to have done it."""
        lead = f"fdemo_{dim}_"
        cells = {m[len(lead) :]: v for m, v in same.items() if m.startswith(lead)}
        small = [k for k, v in cells.items() if k != "other" and v < FLOOR]
        folded = sum(cells.pop(k) for k in small)
        if folded or "other" in cells:
            cells["other"] = cells.get("other", 0) + folded
        return {k: v for k, v in cells.items() if v > 0}

    gender: dict[str, int] | None = None
    sexes = group("gender")
    if sexes.get("f", 0) >= FLOOR and sexes.get("m", 0) >= FLOOR:
        male, female = _shares([sexes["m"], sexes["f"]])
        gender = {"male": male, "female": female}
    ages_raw = group("age")
    ages: list[dict[str, object]] = []
    # "Other" is printed too: if it stands for fewer than 5 stored people, the
    # share would show a small cell, so the whole breakdown is withheld.
    if ages_raw and ages_raw.get("other", FLOOR) >= FLOOR:
        names = [k for k in _AGE_NAMES if k in ages_raw]
        shares = _shares([ages_raw[k] for k in names])
        ages = [
            # male and female are left out: the collector has no age split by gender
            {"range": _AGE_NAMES[k], "all": s}
            for k, s in zip(names, shares, strict=True)
        ]
    places = group("country")
    # The remainder of the named shares is recoverable: if "other" stands for 1 to
    # 4 people, the whole country breakdown is withheld.
    if 0 < places.get("other", 0) < FLOOR:
        places = {}
    countries: list[dict[str, object]] = []
    if places:
        total = sum(places.values())
        named = sorted(
            ((k, v) for k, v in places.items() if k != "other"),
            key=lambda item: (-item[1], item[0]),
        )[:MAX_COUNTRIES]
        for code, count in named:
            percent = (2 * count * 100 + total) // (2 * total)
            if percent > 0:
                countries.append({"name": code.upper(), "percentage": percent})
    if gender is None and not ages and not countries:
        return None
    # Validated like a typed entry (types, ranges, platform), except that the
    # groups the collector does not have may be empty: the context says so, and a
    # config file can never pass it.
    demo = Demographic.model_validate(
        {
            "platform": platform,
            "as_of": day,
            "gender": gender,
            "ages": ages,
            "countries": countries,
        },
        context={"collected": True},
    )
    demo._collected = True  # noqa: SLF001 (the model's own private flag)
    return demo


def read_collected(history: History, today: date) -> Collected:
    """The kit values the history holds as of ``today`` (a UTC day). Reads only the
    figures named in ``KIT_FIGURES``, the follower series and the Instagram
    demographic counts."""
    stats: dict[str, tuple[AnalyticsStat, ...]] = {}
    change: dict[str, float] = {}
    followers: dict[str, tuple[int, date]] = {}
    demographics: dict[str, Demographic] = {}
    notes: list[str] = []
    for platform in KIT_FIGURES:
        found = _stats(history, platform, today, notes)
        if found:
            stats[platform] = found
        moved = _change(history, platform, today)
        if moved is not None:
            change[platform] = moved[0]
            followers[platform] = (moved[1], moved[2])
    demo = _demographic(history, "instagram", today)
    if demo is not None:
        demographics["instagram"] = demo
    return Collected(stats, change, followers, demographics, tuple(notes))


def _key(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().strip()


def apply_to_kit(kit: KitConfig, collected: Collected) -> tuple[KitConfig, list[str]]:
    """The kit with the collected values in place of typed ones, and one warning
    per typed value that is now ignored (naming the field so the owner can drop
    it) or that a collected figure could not replace."""
    warnings = [f"kit: {note}" for note in collected.notes]
    rows = list(kit.analytics)
    for index, row in enumerate(rows):
        platform = row.platform
        if platform not in COLLECTED_PLATFORMS:
            continue
        where = f"kit.analytics[{index}] ({platform})"
        new_stats = collected.stats.get(platform, ())
        taken = {
            _key(spec.base)
            for spec in KIT_FIGURES[platform]
            if any(s.label.startswith(spec.base + ",") for s in new_stats)
        }
        kept = []
        for stat in row.stats:
            if _key(stat.label.split(",")[0]) in taken:
                warnings.append(
                    f"{where}.stats: the typed tile {stat.label!r} is ignored; a "
                    "collected value is used. Drop it from the config"
                )
            else:
                kept.append(stat)
        percent = collected.change.get(platform)
        count = collected.followers.get(platform)
        if (
            percent is not None
            and not _PERCENT_RANGE[0] <= percent <= _PERCENT_RANGE[1]
        ):
            warnings.append(
                f"{where}: the computed 30-day change is out of range and is left out"
            )
            percent, count = None, None
        if row.followers_30_day_percent is not None:
            warnings.append(
                f"{where}.followers_30_day_percent is ignored; "
                + (
                    "the change is computed from the stored follower history"
                    if percent is not None
                    else "the stored follower history has no two points about 30 "
                    "days apart (or the change is out of range), so the change is "
                    "left out"
                )
                + ". Drop it from the config"
            )
        fields: dict[str, object] = {
            "platform": platform,
            "synced_with": row.synced_with,
            "as_of": row.as_of,
            "followers": row.followers,
            "followers_30_day_percent": percent,
        }
        if percent is not None and count is not None:
            # The change and the count it was worked out from go in together: the
            # typed count is never shown beside a computed change.
            warnings.append(
                f"{where}.followers is ignored; the newest collected follower "
                "count is shown beside the computed change. Drop it from the config"
            )
            fields["followers"], fields["as_of"] = count
        # Collected tiles replace typed ones of the same measure first; what does
        # not fit the model's cap is left out (typed tiles keep their room).
        room = max(_MAX_STATS - len(kept), 0)
        fitted = list(new_stats[:room])
        if len(fitted) < len(new_stats):
            warnings.append(
                f"{where}.stats: {len(new_stats) - len(fitted)} collected tile(s) "
                f"left out; the row holds at most {_MAX_STATS}"
            )
        fields["stats"] = [*kept, *fitted]
        try:
            updated = PlatformAnalytics.model_validate(fields)
        except ValueError:
            warnings.append(f"{where}: the collected values could not be applied")
            continue
        updated._change_collected = percent is not None  # noqa: SLF001 (the model's own flag)
        rows[index] = updated
    demos = list(kit.demographics)
    for name, demo in collected.demographics.items():
        for index, typed in enumerate(demos):
            if typed.platform == name:
                warnings.append(
                    f"kit.demographics[{index}] ({name}) is ignored; collected "
                    "follower demographics are used. Drop it from the config"
                )
        demos = [d for d in demos if d.platform != name]
        demos.append(demo)
    have_row = {r.platform for r in kit.analytics}
    for name in collected.stats:
        if name not in have_row:
            warnings.append(
                f"kit.analytics has no {name} row, so its collected figures "
                "are not shown; add a row for it"
            )
    return kit.model_copy(update={"analytics": rows, "demographics": demos}), warnings


def apply_collected(
    config: SiteConfig, history: History, today: date
) -> tuple[SiteConfig, list[str]]:
    """``apply_to_kit`` on a loaded config; the config is returned unchanged when
    it has no kit."""
    if config.kit is None:
        return config, []
    kit, warnings = apply_to_kit(config.kit, read_collected(history, today))
    return config.model_copy(update={"kit": kit}), warnings


def feed_collected(
    config: SiteConfig,
    config_path: Path,
    today: date,
    *,
    published: Path | None = None,
) -> tuple[SiteConfig, list[str]]:
    """``apply_collected`` with the history file the config names
    (``numbers.history_file``). No file yet is not a problem; a file that cannot
    be read leaves the typed values in place and says so. A file inside the
    published folder is never read. ``today`` is a UTC day."""
    from reach_around.commands.counts import history_path

    if (
        config.kit is None
        or config.numbers is None
        or config.numbers.history_file is None
    ):
        return config, []
    try:
        # The root is fixed before the check, and opened without following a
        # link at read time: a swap in between is refused, not followed.
        root = config_path.resolve(strict=True).parent
        path = history_path(config, config_path)
    except (ValueError, OSError):
        return config, [
            "kit: numbers.history_file could not be used; typed analytics are kept"
        ]
    if path is None:
        return config, []
    try:
        if history_stat(path, within=root) is None:
            return config, []
    except HistoryError:
        return config, [
            "kit: the history file could not be read; typed analytics are kept"
        ]
    if published is not None:
        try:
            out = published.resolve()
            resolved = path.resolve()
        except OSError:
            return config, [
                "kit: numbers.history_file could not be used; typed analytics are kept"
            ]
        if resolved == out or out in resolved.parents:
            return config, []
    try:
        # The read is bound to the config's folder: a folder swapped for a
        # symlink after the check above is refused at the open.
        history = read_history(path, within=root)
    except HistoryError:
        return config, [
            "kit: the history file could not be read; typed analytics are kept"
        ]
    return apply_collected(config, history, today)


__all__ = [
    "KIT_FIGURES",
    "Collected",
    "apply_collected",
    "apply_to_kit",
    "feed_collected",
    "read_collected",
]
