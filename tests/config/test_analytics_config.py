# SPDX-License-Identifier: Apache-2.0
from typing import Any

import pytest
from pydantic import ValidationError

from reach_around.checkvocab import VOCAB
from reach_around.config import SiteConfig
from reach_around.config.analytics import Analytics


def make(*, disable_click: bool = False, **analytics: Any) -> SiteConfig:
    data: dict[str, Any] = {
        "version": 1,
        "creator": {"name": "Example Creator"},
        "tabs": [
            {
                "id": "start",
                "title": "Start",
                "blocks": [
                    {"id": "one", "title": "One", "url": "https://example.com/1"}
                ],
            }
        ],
    }
    if analytics:
        data["analytics"] = analytics
    if disable_click:
        data["features"] = {"click_tracking": False}
    return SiteConfig.model_validate(data)


def test_off_by_default_with_the_standard_route() -> None:
    config = make()
    assert config.analytics.page_views is False
    assert config.analytics.route == "/e/v/"


def test_page_views_must_be_a_real_boolean() -> None:
    assert make(page_views=True).analytics.page_views is True
    for bad in ("yes", 1, "true", None):
        with pytest.raises(ValidationError):
            make(page_views=bad)


@pytest.mark.parametrize("route", ["/e/v/", "/v/", "/stats/pv/", "/a.b/c_d~e/"])
def test_same_origin_paths_are_accepted(route: str) -> None:
    assert make(route=route).analytics.route == route


@pytest.mark.parametrize(
    "route",
    [
        "",
        "/",
        "e/v/",
        "/e/v",
        "//evil.test/",
        "https://evil.test/e/v/",
        "http://x/e/v/",
        "/e/v/?a=1",
        "/e/v/#f",
        "/../v/",
        "/./v/",
        "/e//v/",
        "/e/v/ ",
        "/e/v/\n",
        "/e\\v/",
        "/e/%2e%2e/",
        "/" + "a/" * 40,
        "javascript:alert(1)/",
    ],
)
def test_anything_but_a_plain_same_origin_path_is_refused(route: str) -> None:
    with pytest.raises(ValidationError):
        make(route=route)


def test_unknown_keys_are_refused() -> None:
    for key in ("unique_visitors", "geo", "host", "url", "bots"):
        with pytest.raises(ValidationError):
            make(**{key: True})


def test_the_section_has_exactly_these_fields() -> None:
    # A new field is a new fact for the privacy text: see
    # tests/site/test_privacy_sites.py. `beacon_token` and the two turnstile fields
    # (#610) are off by default and their privacy wording is still to be written
    # (docs/config.md and docs/deploy.md say to keep them off on a live site until
    # then; the turnstile fields wait for the storage check,
    # docs/turnstile-storage-check.md). `hop_label` (#593) only names this site in
    # a link address; the hop the click ping reads is already in the privacy text.
    assert set(Analytics.model_fields) == {
        "page_views",
        "count_opted_out",
        "beacon_token",
        "route",
        "raw_keep_days",
        "geo_level",
        "other_sites",
        "hop_label",
        "bot_check",
        "turnstile_beacon",
        "turnstile_site_key",
    }


@pytest.mark.parametrize("mode", ["turnstile", "pow", "both", "alias"])
@pytest.mark.parametrize("token", [False, None])
def test_bot_check_requires_beacon_token(mode: str, token: bool | None) -> None:
    data: dict[str, object] = (
        {"turnstile_beacon": True} if mode == "alias" else {"bot_check": mode}
    )
    if mode in ("turnstile", "both", "alias"):
        data["turnstile_site_key"] = "1x00000000000000000000AA"
    if token is not None:
        data["beacon_token"] = token
    with pytest.raises(
        ValidationError, match="bot_check requires analytics.beacon_token: true"
    ):
        Analytics.model_validate(data)


@pytest.mark.parametrize("mode", ["none", "pow"])
def test_bot_check_without_turnstile_rejects_a_key(mode: str) -> None:
    assert (
        Analytics.model_validate({"bot_check": mode, "beacon_token": True}).bot_check
        == mode
    )
    with pytest.raises(ValidationError, match="type=turnstile_key_without_beacon"):
        Analytics.model_validate(
            {
                "bot_check": mode,
                "beacon_token": True,
                "turnstile_site_key": "1x00000000000000000000AA",
            }
        )


@pytest.mark.parametrize("mode", ["turnstile", "both"])
def test_bot_check_with_turnstile_requires_a_key(mode: str) -> None:
    with pytest.raises(ValidationError, match="type=turnstile_key_form"):
        Analytics.model_validate({"bot_check": mode, "beacon_token": True})
    config = Analytics.model_validate(
        {
            "bot_check": mode,
            "beacon_token": True,
            "turnstile_site_key": "1x00000000000000000000AA",
        }
    )
    assert config.bot_check == mode
    assert config.turnstile_beacon is True


@pytest.mark.parametrize("mode", ["none", "turnstile", "pow", "both"])
@pytest.mark.parametrize(
    ("page_views", "click_tracking"),
    [(False, False), (True, False), (False, True), (True, True)],
)
def test_bot_check_needs_something_to_protect(
    mode: str, page_views: bool, click_tracking: bool
) -> None:
    analytics: dict[str, Any] = {
        "bot_check": mode,
        "beacon_token": True,
        "page_views": page_views,
    }
    if mode in {"turnstile", "both"}:
        analytics["turnstile_site_key"] = "1x00000000000000000000AA"
    if mode != "none" and not (page_views or click_tracking):
        with pytest.raises(ValidationError, match="type=turnstile_needs_protection"):
            make(disable_click=True, **analytics)
    else:
        assert (
            make(disable_click=not click_tracking, **analytics).analytics.bot_check
            == mode
        )


def test_bot_check_error_messages_use_the_selector() -> None:
    for kind in ("turnstile_key_without_beacon", "turnstile_needs_protection"):
        assert "bot_check" in VOCAB[kind][0]
        assert "turnstile_beacon" not in " ".join(VOCAB[kind])


def test_bot_check_default_and_legacy_alias() -> None:
    assert Analytics().bot_check == "none"
    config = Analytics.model_validate(
        {
            "turnstile_beacon": True,
            "beacon_token": True,
            "turnstile_site_key": "1x00000000000000000000AA",
        }
    )
    assert config.bot_check == "turnstile"
    assert (
        Analytics.model_validate(
            {
                "beacon_token": True,
                "bot_check": "turnstile",
                "turnstile_beacon": True,
                "turnstile_site_key": "1x00000000000000000000AA",
            }
        ).bot_check
        == "turnstile"
    )
    for mode in ("none", "pow", "both"):
        with pytest.raises(ValidationError):
            Analytics.model_validate(
                {
                    "bot_check": mode,
                    "turnstile_beacon": True,
                    "turnstile_site_key": "1x00000000000000000000AA",
                }
            )
    with pytest.raises(ValidationError):
        Analytics.model_validate({"bot_check": "unknown"})


def test_bot_check_does_not_hide_invalid_legacy_flag() -> None:
    with pytest.raises(ValidationError):
        Analytics.model_validate(
            {
                "beacon_token": True,
                "bot_check": "turnstile",
                "turnstile_beacon": "yes",
                "turnstile_site_key": "1x00000000000000000000AA",
            }
        )


# Part of #1085. Anonymous counting is explicit and requires measurement.
def test_count_opted_out_requires_a_strict_boolean_and_measurement() -> None:
    assert make().analytics.count_opted_out is False
    assert make(count_opted_out=True).analytics.count_opted_out is True
    assert make(
        disable_click=True, page_views=True, count_opted_out=True
    ).analytics.count_opted_out
    for bad in ("yes", 1, "true", None):
        with pytest.raises(ValidationError):
            make(count_opted_out=bad)
    with pytest.raises(
        ValidationError,
        match="count_opted_out_needs_measurement",
    ):
        make(disable_click=True, count_opted_out=True)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("page_views", [False, True])
@pytest.mark.parametrize("click_tracking", [False, True])
def test_count_opted_out_measurement_combinations(
    enabled: bool, page_views: bool, click_tracking: bool
) -> None:
    args = dict(count_opted_out=enabled, page_views=page_views)
    if enabled and not (page_views or click_tracking):
        with pytest.raises(ValidationError, match="count_opted_out_needs_measurement"):
            make(disable_click=not click_tracking, **args)
    else:
        assert (
            make(disable_click=not click_tracking, **args).analytics.count_opted_out
            is enabled
        )
