# SPDX-License-Identifier: Apache-2.0
"""YouTube public statistics as the kit shows them (issue 1258).

Owner decision 2026-12-16: the vendor kit shows YouTube public numbers like the
Beacons kit does (subscribers, total channel views, video count, and the views,
likes and comments of recent videos), all read from the YouTube Data API public
statistics. YouTube Analytics data (watch time, Shorts and live splits,
demographics, anything from ``counts/youtube_analytics.py`` or a YouTube Studio
export) stays private (owner decision 2026-11-19). This model has no field for
any of it, and it is built only from records tagged ``youtube_data_api``
(``reach_around.counts.youtube_public``).

Nothing here imports the history store: the site side of the code may not reach
it. The reader that builds this value lives in ``counts``.
"""

from __future__ import annotations

import re
from datetime import date

from pydantic import (
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
)

from reach_around.config.sanitized import SanitizedModel

# Public statistics may be shown for no more than 30 days without a refresh
# (YouTube Developer Policies III.E.4.b, docs/research/platform-terms-retention.md).
STALE_DAYS = 30
MAX_VIDEOS = 10
MAX_COUNT = 10**12
MAX_TITLE = 120

CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}", re.ASCII)
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}", re.ASCII)

Count = Field(ge=0, le=MAX_COUNT)


class YoutubeVideo(SanitizedModel):
    """One recent upload with its public statistics. A like or comment count the
    channel hides is None, never zero."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    video_id: StrictStr
    title: StrictStr = Field(min_length=1, max_length=MAX_TITLE)
    published: date
    views: StrictInt = Count
    likes: StrictInt | None = Field(default=None, ge=0, le=MAX_COUNT)
    comments: StrictInt | None = Field(default=None, ge=0, le=MAX_COUNT)

    @field_validator("video_id")
    @classmethod
    def _video_id(cls, value: str) -> str:
        if not VIDEO_ID.fullmatch(value):
            raise ValueError("not a YouTube video id")
        return value

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


class YoutubePublic(SanitizedModel):
    """The channel's public statistics and its recent uploads, each dated."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    channel_id: StrictStr
    as_of: date
    subscribers: StrictInt | None = Field(default=None, ge=0, le=MAX_COUNT)
    views: StrictInt | None = Field(default=None, ge=0, le=MAX_COUNT)
    videos: StrictInt | None = Field(default=None, ge=0, le=MAX_COUNT)
    recent_as_of: date | None = None
    recent: tuple[YoutubeVideo, ...] = Field(default=(), max_length=MAX_VIDEOS)

    @field_validator("channel_id")
    @classmethod
    def _channel_id(cls, value: str) -> str:
        if not CHANNEL_ID.fullmatch(value):
            raise ValueError("not a YouTube channel id")
        return value

    @property
    def channel_url(self) -> str:
        return f"https://www.youtube.com/channel/{self.channel_id}"
