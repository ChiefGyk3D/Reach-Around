# SPDX-License-Identifier: Apache-2.0
"""A model-level rule names itself in the error and in ``check`` (#1037).

The rules that live in a model's own validator (a channel entry, the numbers
block, an Instagram source) used to surface as a bare ``value_error``, so a user
could not tell which rule fired. Each now has a fixed reason code. The code is a
literal string in the source; no value or key from the file reaches the output.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from reach_around.checkvocab import VOCAB
from reach_around.cli import main
from reach_around.config import SiteConfig
from reach_around.config.models import VALUE_CLASSES, classify_value
from reach_around.config.sanitized import SanitizedValidationError

CANARY = "canary-secret"
URL = f"https://{CANARY}.example.com/page"


def site(**top: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "version": 1,
        "creator": {"name": "C"},
        "tabs": [
            {
                "id": "a",
                "title": "A",
                "blocks": [{"id": "one", "title": "One", "url": "https://e.example/"}],
            }
        ],
    }
    data.update(top)
    return data


def kit(*channels: dict[str, Any]) -> dict[str, Any]:
    return {"kit": {"title": "T", "about": "a", "channels": list(channels)}}


def numbers(**fields: Any) -> dict[str, Any]:
    return {"numbers": fields}


def insta(**kw: Any) -> dict[str, Any]:
    return {"kind": "instagram", "platform": "instagram", **kw}


def youtube(**kw: Any) -> dict[str, Any]:
    return {
        "kind": "youtube",
        "platform": "youtube",
        "channel_id": "UC" + "a" * 22,
        **kw,
    }


DAY = "2027-03-01"
CASES: dict[str, tuple[dict[str, Any], str]] = {
    "channel-field-not-taken": (
        site(
            **kit(
                {
                    "platform": "peertube",
                    "as_of": DAY,
                    "url": URL,
                    "subscribers": 1,
                    "downloads": 2,
                }
            )
        ),
        "channel_field_not_taken",
    ),
    "channel-no-figure": (
        site(**kit({"platform": "podcast", "as_of": DAY, "url": URL})),
        "channel_no_figure",
    ),
    "channel-url-missing": (
        site(**kit({"platform": "lemmy", "as_of": DAY, "subscribers": 3})),
        "channel_url_missing",
    ),
    "numbers-analytics-twice": (
        site(
            creator={"name": CANARY},
            **numbers(
                sources=[
                    youtube(analytics=True),
                    youtube(analytics=True, channel_id="UC" + "b" * 22),
                ]
            ),
        ),
        "numbers_analytics_twice",
    ),
    "numbers-fediverse-empty": (
        site(creator={"name": CANARY}, **numbers(fediverse=[])),
        "numbers_fediverse_empty",
    ),
    "instagram-analytics-user-id": (
        site(creator={"name": CANARY}, **numbers(sources=[insta(analytics=True)])),
        "instagram_analytics_user_id",
    ),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_the_rule_has_its_own_code_in_errors(name: str) -> None:
    data, code = CASES[name]
    with pytest.raises(SanitizedValidationError) as caught:
        SiteConfig.model_validate(data)
    types = [err["type"] for err in caught.value.errors()]
    assert types == [code], types
    assert CANARY not in repr(caught.value) + caught.value.json()
    assert code in {c for _, c in VALUE_CLASSES}
    assert code in VOCAB


@pytest.mark.parametrize("name", sorted(CASES))
def test_check_names_the_rule_and_prints_no_input(
    name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data, code = CASES[name]
    path = tmp_path / "site.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    outputs = {}
    for fmt in ("plain", "json"):
        status = main(["check", "--config", str(path), "--format", fmt])
        captured = capsys.readouterr()
        assert status == 2, (name, fmt)
        outputs[fmt] = captured.out + captured.err
    report = json.loads(outputs["json"])
    assert [err["kind"] for err in report["errors"]] == [code]
    assert VOCAB[code][0] in outputs["plain"]
    for text in outputs.values():
        assert CANARY not in text
        assert "not allowed; run reach-around check" not in text


def test_the_classes_do_not_swallow_other_messages() -> None:
    # The guard bites: a message from another rule keeps its own answer.
    assert (
        classify_value("sources must list at least one source, or be left out") is None
    )
    assert classify_value("hop_label must not be empty") == "hop_label_empty"
    assert classify_value("podcast does not take views; it takes downloads") == (
        "channel_field_not_taken"
    )


KIT_RULES: dict[str, str] = {
    "reposts and quotes are only available for Threads": "kit_recent_post_threads_only",
    "period_end must not be before period_start": "kit_period_order",
    "the period may be at most 366 days": "kit_period_too_long",
    "Male age percentages must total 100": "kit_age_total",
    "the live row for 'kick' is listed more than once": "kit_live_twice",
    "peak_ccv must not be below avg_ccv": "kit_peak_below_average",
    "a metric label is listed more than once for a platform": "kit_metric_label_twice",
    "a platform has more than one counts metric; use one": "kit_counts_metric_twice",
}


@pytest.mark.parametrize("message", sorted(KIT_RULES))
def test_a_kit_rule_has_its_own_code(message: str) -> None:
    code = KIT_RULES[message]
    assert classify_value(message) == code
    assert code in VOCAB
    # The guard bites: a near miss falls through to another answer.
    assert classify_value("not " + message) != code
