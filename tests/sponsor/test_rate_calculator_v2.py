# SPDX-License-Identifier: Apache-2.0
import json
from argparse import Namespace
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from reach_around.cli import main
from reach_around.commands.rates import run
from reach_around.sponsor.calculator import RateCardV2, calculate
from reach_around.sponsor.formulas import MixedCurrencyError


@pytest.fixture
def config() -> dict[str, Any]:
    return {
        "as_of": "2026-05-03",
        "anchor_multiplier": "1.25",
        "min_booking": "10",
        "platforms": {
            "custom-network": {
                "currency": "USD",
                "followers": 9000,
                "views": 2000,
                "engagement_rate": "0.05",
                "engagement_weight": "2",
                "audience": "Local readers",
                "audience_multiplier": "1.5",
                "trust": "typed",
                "as_of": "2026-05-01",
                "reference": "Owner survey",
            }
        },
        "lines": [
            {
                "id": "video",
                "platform": "custom-network",
                "format": "short",
                "unit": "cpm",
                "metric": {"key": "median_views", "window": "30d"},
                "rate": {"low": "20", "high": "40"},
            }
        ],
    }


def test_json_notice(config: dict[str, Any]) -> None:
    sheet = calculate(RateCardV2.model_validate(config))
    notice = json.loads(sheet.render_json())["notice"]
    assert "Non-binding estimate" in notice
    assert "no quote commitment or performance promise" in notice


def test_private_sheet(config: dict[str, Any]) -> None:
    sheet = calculate(RateCardV2.model_validate(config))
    assert (sheet.target.low, sheet.target.high) == (D("66"), D("132"))
    assert (sheet.walk_away_floor, sheet.anchor_high) == (D(10), D(165))
    line = sheet.lines[0]
    assert line.platform == "custom-network"
    assert line.audience == "Local readers"
    assert "median_views" in line.amount.formula and "30d" in line.amount.formula
    for amount in (line.amount, sheet.target, sheet.negotiation):
        assert amount.source == "Invented"
        assert amount.formula and "Owner survey" in amount.references
        assert amount.as_of == date(2026, 5, 1)
        assert all(i.trust and i.as_of for i in amount.inputs.values())
    assert line.amount.inputs["followers"].value == 9000
    assert line.amount.inputs["engagement_rate"].trust == "typed"
    assert line.amount.inputs["engagement_weight"].as_of == date(2026, 5, 3)
    assert sheet.negotiation.inputs["anchor_multiplier"].value == D("1.25")
    assert sheet.target.inputs["line_0_audience_multiplier"].value == D("1.5")
    config["platforms"]["custom-network"]["followers"] = 0
    assert calculate(RateCardV2.model_validate(config)).target.low == 66


@pytest.mark.parametrize(("rate", "low"), [("0", "60"), ("1", "180")])
def test_engagement(config: dict[str, Any], rate: str, low: str) -> None:
    config["platforms"]["custom-network"]["engagement_rate"] = rate
    assert calculate(RateCardV2.model_validate(config)).target.low == D(low)


def test_bundle_and_floor(config: dict[str, Any]) -> None:
    config["platforms"]["other"] = dict(
        config["platforms"]["custom-network"], as_of="2026-04-01", reference="Export"
    )
    config["lines"].append(
        dict(
            id="post",
            platform="other",
            format="post",
            unit="flat",
            price={"low": "100", "high": "200"},
        )
    )
    config["bundle_discount"] = {"low": "0.2", "high": "0.25"}
    sheet = calculate(RateCardV2.model_validate(config))
    metered, flat = (line.amount for line in sheet.lines)
    assert (metered.low, metered.high) == (D(66), D(132))
    assert (flat.low, flat.high) == (D(100), D(200))
    assert set(flat.inputs) == {"price_low", "price_high", "min_booking"}
    assert "min_booking" in flat.formula
    assert "engagement" not in flat.formula and "audience" not in flat.formula
    assert sheet.target.low == (66 + 100) * D("0.75")
    assert sheet.target.high == (132 + 200) * D("0.8")
    assert sheet.target.as_of == date(2026, 4, 1)
    assert "Export" in sheet.target.references
    assert "no market benchmark" in sheet.lines[1].amount.formula.lower()
    config["min_booking"] = "500"
    sheet = calculate(RateCardV2.model_validate(config))
    assert sheet.lines[1].amount.low == sheet.lines[1].amount.high == 500
    assert sheet.walk_away_floor == sheet.target.low == sheet.target.high == 1000
    config["platforms"]["other"]["currency"] = "EUR"
    with pytest.raises(MixedCurrencyError):
        calculate(RateCardV2.model_validate(config))


def test_same_platform_live(config: dict[str, Any]) -> None:
    config["lines"].append(
        dict(
            id="live",
            platform="custom-network",
            format="stream",
            unit="ccv_hour",
            metric={"key": "avg_ccv", "window": "30d"},
            hours={"default": 2, "max": 4},
            rate={"low": 1, "high": 2},
        )
    )
    with pytest.raises(ValueError):
        calculate(RateCardV2.model_validate(config))
    config["platforms"]["custom-network"]["average_ccv"] = "10"
    sheet = calculate(RateCardV2.model_validate(config))
    assert (sheet.lines[1].amount.low, sheet.lines[1].amount.high) == (D(33), D(66))
    assert sheet.target.low == 99 and sheet.target.high == 198


@pytest.mark.parametrize("minimum", ["10", "100.005"])
def test_round_before_blending(config: dict[str, Any], minimum: str) -> None:
    config["min_booking"] = minimum
    config["lines"] = [
        dict(
            id=name,
            platform="custom-network",
            format="post",
            unit="flat",
            price={"low": "100.005", "high": "100.005"},
        )
        for name in ("first", "second")
    ]
    sheet = calculate(RateCardV2.model_validate(config))
    data = json.loads(sheet.render_json())
    for bound in ("low", "high"):
        amounts = [line["amount"][bound] for line in data["lines"]]
        assert amounts == ["100.00", "100.00"]
        assert data["target"][bound] == "200.00"
        assert sum(map(D, amounts)) == D(data["target"][bound])
    assert data["anchor_high"] == "250.00"


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("engagement_rate", "-0.1"),
        ("engagement_rate", "1.00001"),
        ("engagement_rate", "NaN"),
        ("engagement_weight", "Infinity"),
        ("audience_multiplier", "-1"),
        ("views", -1),
        ("followers", True),
        ("followers", "1.2"),
        ("trust", " "),
        ("audience", ""),
        ("reference", " "),
        ("unknown", "private-value"),
    ],
)
def test_invalid(config: dict[str, Any], field: str, bad: object) -> None:
    config["platforms"]["custom-network"][field] = bad
    with pytest.raises(ValidationError) as error:
        RateCardV2.model_validate(config)
    assert "private-value" not in error.value.json()


@pytest.mark.parametrize("field", ["engagement_weight", "audience_multiplier", "views"])
def test_missing(config: dict[str, Any], field: str) -> None:
    del config["platforms"]["custom-network"][field]
    with pytest.raises(ValidationError):
        RateCardV2.model_validate(config)


def test_card_validation(config: dict[str, Any]) -> None:
    updates: list[dict[str, object]] = [
        {"lines": []},
        {"platforms": {}},
        {"anchor_multiplier": ".99"},
    ]
    for update in updates:
        with pytest.raises(ValidationError):
            RateCardV2.model_validate(config | update)


def test_cli(
    config: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config["platforms"]["custom-network"].update(
        engagement_weight="0", audience_multiplier="1"
    )
    config["lines"][0]["rate"] = {"low": "10.0025", "high": "10.0075"}
    path = tmp_path / "card.json"
    path.write_text(json.dumps(config))
    args = ["rates", "draft", "--card", str(path)]
    assert main(args) == 0
    output = capsys.readouterr().out
    assert chr(8212) not in output
    data = json.loads(output)
    assert data["target"]["low"] == "20.00"
    assert data["target"]["high"] == "20.02"
    assert data["walk_away_floor"] == "10.00"
    assert data["anchor_high"] == "25.02"
    assert data["negotiation"]["inputs"]["target_high"]["value"] == "20.02"
    assert data["lines"][0]["amount"]["inputs"]["followers"]["trust"] == "typed"
    path.write_text('{"private-value":')
    assert main(args) == 1
    captured = capsys.readouterr()
    assert not captured.out and captured.err and "private-value" not in captured.err


def test_reject_symlink_card(config: dict[str, Any], tmp_path: Path) -> None:
    card = tmp_path / "card.json"
    card.write_text(json.dumps(config))
    link = tmp_path / "link.json"
    link.symlink_to(card)
    assert run(Namespace(card=link)) == 1


def test_reject_oversized_card(config: dict[str, Any], tmp_path: Path) -> None:
    card = tmp_path / "card.json"
    card.write_bytes(json.dumps(config).encode().ljust(1024 * 1024 + 1))
    assert run(Namespace(card=card)) == 1


def test_reject_duplicate_card_key(config: dict[str, Any], tmp_path: Path) -> None:
    card = tmp_path / "card.json"
    data = json.dumps(config).replace('"views":', '"views": 100, "views":', 1)
    card.write_text(data)
    assert run(Namespace(card=card)) == 1
