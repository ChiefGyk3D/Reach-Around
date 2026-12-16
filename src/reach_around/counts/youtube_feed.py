# SPDX-License-Identifier: Apache-2.0
"""Feed the kit's YouTube tab from the collected public statistics (#1258).

The site build does not read the history file (it holds private analytics and
the site side of the code cannot import it). This is the one exception, and it
is narrow: only when ``kit.youtube_stats`` is on, only the records tagged
``youtube_data_api`` with an allow-listed metric name are picked
(``select`` in ``youtube_public``), and the result is the typed
value ``YoutubePublic``, which has no Analytics field. A missing, unreadable or
empty history leaves the kit without the tab and with a build warning; it never
fails the build and never falls back to a typed number.
"""

from __future__ import annotations

from pathlib import Path

from reach_around.commands.counts import history_path
from reach_around.config.models import SiteConfig
from reach_around.config.numbers_sources import YoutubeSource
from reach_around.counts.history import HistoryError, read_history
from reach_around.counts.youtube_public import select


def public_source(config: SiteConfig) -> YoutubeSource | None:
    """The one ``youtube`` source with ``public_stats: true``, if any."""
    if config.numbers is None:
        return None
    for source in config.numbers.sources:
        if isinstance(source, YoutubeSource) and source.public_stats is True:
            return source
    return None


def feed_youtube(
    config: SiteConfig, config_path: Path, *, published: Path | None = None
) -> SiteConfig:
    """``config`` with the collected statistics attached to ``kit``.

    The history file is not opened unless the tab is switched on. A history file
    inside the published folder is never read."""
    kit = config.kit
    if kit is None or kit.youtube_stats is not True:
        return config
    source = public_source(config)
    if source is None:
        return config
    try:
        # The root is fixed before the check, and opened without following a
        # link at read time: a swap in between is refused, not followed.
        root = config_path.resolve(strict=True).parent
        path = history_path(config, config_path)
        if path is None:
            return config
        if published is not None:
            out = published.resolve()
            resolved = path.resolve()
            if resolved == out or out in resolved.parents:
                return config
        # The read is bound to the config's folder: a folder swapped for a
        # symlink after the check above is refused at the open.
        data = select(
            read_history(path, within=root), source.platform, source.channel_id or ""
        )
    except (HistoryError, OSError, ValueError):
        return config
    if data is None:
        return config
    fed = kit.model_copy()
    fed.attach_collected_youtube(data)
    return config.model_copy(update={"kit": fed})
