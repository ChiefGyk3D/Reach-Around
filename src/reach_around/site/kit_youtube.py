# SPDX-License-Identifier: Apache-2.0
"""The YouTube tab of the kit (issue 1258): what the page prints.

Owner decision 2026-12-16: the kit shows YouTube public numbers (subscribers,
total channel views, video count, and the views, likes and comments of recent
videos) from the YouTube Data API public statistics. The input is a
``YoutubePublic`` value (``reach_around.config.youtube_public``) that has no
field for YouTube Analytics data, which stays private (decision 2026-11-19).
The tab prints on the gated page and the owner PDF only.

Every count goes through the privacy floor: 1 to 4 print "Under 5". The tab
names YouTube as the source, links the channel and each video, prints the as-of
date and marks statistics older than ``STALE_DAYS`` (30) as out of date
(Developer Policies III.E.4.b and III.F.2.a, see
docs/research/platform-terms-retention.md).
"""

from __future__ import annotations

from datetime import date
from typing import Any

from reach_around.config.youtube_public import STALE_DAYS, YoutubePublic
from reach_around.funnel.floor import shown_count

HEADING = "YouTube public statistics"
ATTRIBUTION = (
    "Source: YouTube. These are public statistics from the YouTube Data API, "
    "not YouTube Analytics."
)
CHANNEL_LINK = "View the channel on YouTube"
NOT_PUBLIC = "Not public"
STALE_TEXT = "(out of date)"

# What the tab dict may hold. A test fails when a key outside this set appears,
# so no Analytics field can be added without a decision.
TAB_KEYS = frozenset(
    {
        "heading",
        "attribution",
        "channel_url",
        "channel_link",
        "as_of",
        "stale",
        "tiles",
        "recent",
    }
)
RECENT_KEYS = frozenset({"as_of", "stale", "rows"})
ROW_KEYS = frozenset({"title", "url", "published", "views", "likes", "comments"})
TILE_LABELS = ("Subscribers", "Total views", "Videos")


def is_stale(as_of: date, today: date) -> bool:
    return (today - as_of).days > STALE_DAYS


def youtube_tab(data: YoutubePublic, today: date) -> dict[str, Any]:
    """The tab as the template prints it."""
    tiles = [
        {"label": label, "value": shown_count(value)}
        for label, value in zip(
            TILE_LABELS, (data.subscribers, data.views, data.videos), strict=True
        )
        if value is not None
    ]
    recent: dict[str, Any] | None = None
    if data.recent and data.recent_as_of is not None:
        recent = {
            "as_of": data.recent_as_of.isoformat(),
            "stale": is_stale(data.recent_as_of, today),
            "rows": [
                {
                    "title": video.title,
                    "url": video.url,
                    "published": video.published.isoformat(),
                    "views": shown_count(video.views),
                    "likes": NOT_PUBLIC
                    if video.likes is None
                    else shown_count(video.likes),
                    "comments": NOT_PUBLIC
                    if video.comments is None
                    else shown_count(video.comments),
                }
                for video in data.recent
            ],
        }
    return {
        "heading": HEADING,
        "attribution": ATTRIBUTION,
        "channel_url": data.channel_url,
        "channel_link": CHANNEL_LINK,
        "as_of": data.as_of.isoformat(),
        "stale": is_stale(data.as_of, today),
        "tiles": tiles,
        "recent": recent,
    }
