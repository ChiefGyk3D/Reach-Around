# SPDX-License-Identifier: Apache-2.0
"""Build-time precomputed sponsor price table and gated section view (#641).

Formulas run owner-side at build time over public/gated kit measures and the
owner's rate card, emitting a precomputed price table with per-deliverable and
per-modifier ranges, formulas, trust labels and as-of dates.

Internal floors (``min_booking``) and raw creator rate bounds are applied during
build computation and are never written into the emitted table or gated HTML.
Private measures are refused fail-closed.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from reach_around.config.blocks import platform_name
from reach_around.config.measures import Measure
from reach_around.config.trust import LABEL_TEXT as TRUST_LABEL_TEXT
from reach_around.kit.binding import AnchoredReadError, measure_row, read_anchored
from reach_around.kit.output import JSON_NAME, confine_out_dir, write_private
from reach_around.sponsor.formulas import (
    DEFAULTS,
    MODIFIER_DEFAULTS,
    Input,
    cpm,
    flat,
    live,
)
from reach_around.sponsor.ratecard import (
    MAX_RATE_AMOUNT,
    MAX_TABLE_AGE_DAYS,
    MAX_VALID_DAYS,
    Line,
    Modifier,
    RateCard,
)

if TYPE_CHECKING:
    from reach_around.config.imported_history import ImportedHistory
    from reach_around.config.kit import KitConfig
    from reach_around.config.models import SiteConfig
    from reach_around.config.numbers import Numbers

PRICE_TABLE_FILE = Path("sponsor-price-table.json")
SCHEMA_VERSION = 1
KIND = "reach-around-sponsor-price-table"
NOTICE = "gated: sponsor price table, never publish to the public site"
DEFAULT_MAX_TABLE_AGE_DAYS = 45
DEFAULT_MAX_QUANTITY = Decimal("10")
MAX_TABLE_BYTES = 1024 * 1024
GUARD_MIN_LENGTH = 6
_PRIVACY_FLOOR = 5  # matches reach_around.funnel.floor.FLOOR

MODIFIER_LABELS: Mapping[str, str] = {
    "usage": "Usage rights",
    "clip_rights": "Clip rights",
    "whitelisting": "Whitelisting or paid amplification",
    "exclusivity": "Category exclusivity",
    "agency": "Agency or manager fee",
    "rush": "Rush turnaround (under 7 days)",
    "story": "Story or ephemeral format",
}

UNIT_LABELS: Mapping[str, str] = {
    "ccv_hour": "per sponsored live hour",
    "cpm": "per placement",
    "flat": "flat fee (creator-set, no market benchmark)",
}

_TRUST_RANK = {"api": 0, "hand-kept": 1, "estimate": 2}
_CENTS = Decimal("0.01")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PLAIN_DECIMAL_RE = re.compile(r"^\d+(?:\.\d+)?$")
_MAX_DECIMAL_CHARS = 32
_VALID_TRUST_LABELS = frozenset({"api", "hand-kept", "estimate"})
_VALID_MODIFIER_SOURCES = frozenset({"Convention", "Invented"})
_LINE_KEYS = frozenset(
    {
        "as_of",
        "default_quantity",
        "format",
        "formula",
        "high",
        "id",
        "low",
        "max_quantity",
        "metric",
        "platform",
        "references",
        "source",
        "unit",
    }
)
_METRIC_KEYS = frozenset(
    {
        "as_of",
        "key",
        "label",
        "trust_label",
        "trust_method",
        "unit",
        "value",
        "window",
    }
)
_MODIFIER_KEYS = frozenset(
    {
        "id",
        "label",
        "multiplier_high",
        "multiplier_low",
        "reference",
        "source",
    }
)


class PriceTableError(ValueError):
    """The sponsor price table cannot be built or loaded safely."""


@dataclass(frozen=True)
class MetricProvenance:
    key: str
    label: str
    value: Decimal
    unit: str
    window: str
    as_of: date
    trust_label: str
    trust_method: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "key": self.key,
            "label": self.label,
            "trust_label": self.trust_label,
            "trust_method": self.trust_method,
            "unit": self.unit,
            "value": format(self.value, "f"),
            "window": self.window,
        }


@dataclass(frozen=True)
class PriceLine:
    id: str
    platform: str
    format: str
    unit: Literal["ccv_hour", "cpm", "flat"]
    default_quantity: Decimal
    max_quantity: Decimal
    low: Decimal
    high: Decimal
    formula: str
    source: str
    as_of: date
    references: tuple[str, ...] = ()
    metric: MetricProvenance | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "default_quantity": format(self.default_quantity, "f"),
            "format": self.format,
            "formula": self.formula,
            "high": format(self.high, "f"),
            "id": self.id,
            "low": format(self.low, "f"),
            "max_quantity": format(self.max_quantity, "f"),
            "metric": None if self.metric is None else self.metric.to_dict(),
            "platform": self.platform,
            "references": list(self.references),
            "source": self.source,
            "unit": self.unit,
        }


@dataclass(frozen=True)
class PriceModifier:
    id: str
    label: str
    multiplier_low: Decimal
    multiplier_high: Decimal
    source: str
    reference: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "multiplier_high": str(self.multiplier_high),
            "multiplier_low": str(self.multiplier_low),
            "reference": self.reference,
            "source": self.source,
        }


@dataclass(frozen=True)
class PriceTable:
    schema_version: int
    kind: str
    notice: str
    currency: str
    generated: date
    as_of: date
    valid_days: int
    valid_until: date
    max_table_age_days: int
    bundle_discount_low: Decimal
    bundle_discount_high: Decimal
    bundle_discount_source: str
    lines: tuple[PriceLine, ...]
    modifiers: tuple[PriceModifier, ...]
    missing_lines: tuple[str, ...] = ()

    def _effective_as_of(self) -> date:
        dates = [self.as_of]
        for line in self.lines:
            dates.append(line.as_of)
            if line.metric is not None:
                dates.append(line.metric.as_of)
        return min(dates)

    def age_days(self, today: date) -> int:
        return (today - self._effective_as_of()).days

    def is_stale(self, today: date) -> bool:
        age = self.age_days(today)
        return (
            age < 0
            or today < self.generated
            or age > self.max_table_age_days
            or today > self.valid_until
            or any(
                line.as_of > today
                or (line.metric is not None and line.metric.as_of > today)
                for line in self.lines
            )
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "bundle_discount": {
                "high": format(self.bundle_discount_high, "f"),
                "low": format(self.bundle_discount_low, "f"),
                "source": self.bundle_discount_source,
            },
            "currency": self.currency,
            "generated": self.generated.isoformat(),
            "kind": self.kind,
            "lines": [line.to_dict() for line in self.lines],
            "max_table_age_days": self.max_table_age_days,
            "missing_lines": list(self.missing_lines),
            "modifiers": [mod.to_dict() for mod in self.modifiers],
            "notice": self.notice,
            "schema_version": self.schema_version,
            "valid_days": self.valid_days,
            "valid_until": self.valid_until.isoformat(),
        }

    def to_json(self) -> str:
        return (
            json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=True)
            + "\n"
        )


def _bounded_amount(value: Decimal, label: str) -> Decimal:
    """Fail closed before quantizing a computed amount outside the allowed range."""
    if not value.is_finite():
        raise PriceTableError(f"{label} is not a valid decimal")
    if value < 0 or value > MAX_RATE_AMOUNT:
        raise PriceTableError(f"{label} exceeds allowed maximum")
    return value


def _round(value: Decimal) -> Decimal:
    _bounded_amount(value, "computed amount")
    try:
        rounded = value.quantize(_CENTS, rounding=ROUND_HALF_EVEN)
    except InvalidOperation as exc:
        raise PriceTableError("computed amount is not a valid decimal") from exc
    if rounded > MAX_RATE_AMOUNT:
        raise PriceTableError("computed amount exceeds allowed maximum")
    return rounded


def _normalize_row(item: Measure | Mapping[str, Any]) -> dict[str, Any]:
    row = measure_row(item) if isinstance(item, Measure) else dict(item)
    if row.get("visibility") == "private":
        raise PriceTableError("private measures cannot enter the sponsor price table")
    if row.get("visibility") not in ("public", "gated"):
        raise PriceTableError("measure row has an invalid visibility")
    return row


def _row_day(row: Mapping[str, Any]) -> date | None:
    raw = row.get("as_of")
    if raw is None:
        return None
    if type(raw) is date:
        return raw
    if isinstance(raw, str):
        return _parse_date(raw, "measure row as_of")
    raise PriceTableError("measure row has an invalid as_of date")


def _prefer_row(candidate: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    cand_day = _row_day(candidate) or date.min
    curr_day = _row_day(current) or date.min
    if cand_day != curr_day:
        return cand_day > curr_day
    cand_trust = candidate.get("trust")
    curr_trust = current.get("trust")
    cand_label = (
        str(cand_trust.get("label") or "") if isinstance(cand_trust, Mapping) else ""
    )
    curr_label = (
        str(curr_trust.get("label") or "") if isinstance(curr_trust, Mapping) else ""
    )
    return _TRUST_RANK.get(cand_label, 3) < _TRUST_RANK.get(curr_label, 3)


def _find_measure(
    rows: Sequence[Mapping[str, Any]], platform: str, key: str
) -> Mapping[str, Any] | None:
    want = platform.lower()
    best: Mapping[str, Any] | None = None
    for row in rows:
        if (
            str(row.get("platform", "")).lower() == want
            and row.get("key") == key
            and row.get("value") is not None
            and _row_day(row) is not None
        ):
            if best is None or _prefer_row(row, best):
                best = row
    return best


def _metric_from_row(
    row: Mapping[str, Any], window: str
) -> tuple[Input, MetricProvenance]:
    raw_val = row["value"]
    if isinstance(raw_val, bool) or not isinstance(raw_val, (int, Decimal)):
        raise PriceTableError("measure row value is not numeric")
    value = Decimal(raw_val)
    if row.get("unit") == "percent":
        value = value / Decimal(10)
    as_of = _row_day(row)
    if as_of is None:
        raise PriceTableError("measure row is missing an as_of date")
    trust = row.get("trust")
    if isinstance(trust, Mapping) and isinstance(trust.get("label"), str):
        trust_label = trust["label"]
        trust_method = str(trust.get("method", ""))
    else:
        trust_label = "hand-kept"
        trust_method = ""
    provenance = MetricProvenance(
        key=str(row["key"]),
        label=str(row.get("label") or row["key"]),
        value=value,
        unit=str(row.get("unit") or ""),
        window=window,
        as_of=as_of,
        trust_label=trust_label,
        trust_method=trust_method,
    )
    return Input(value, trust_label, as_of), provenance


def _reference_for_line(line: Line) -> str:
    if line.format in DEFAULTS:
        return DEFAULTS[line.format].reference
    if line.unit == "ccv_hour":
        return DEFAULTS["live"].reference
    return ""


def _compute_line(
    card: RateCard,
    line: Line,
    rows: Sequence[Mapping[str, Any]],
    generated: date,
) -> PriceLine | None:
    if line.unit == "flat":
        if line.price is None:
            raise PriceTableError(f"flat line {line.id!r} requires a price")
        computed = flat(line.price.low, line.price.high, generated)
        low = _round(
            _bounded_amount(max(card.min_booking, computed.low), "flat price low")
        )
        high = _round(
            _bounded_amount(max(card.min_booking, computed.high), "flat price high")
        )
        return PriceLine(
            id=line.id,
            platform=line.platform,
            format=line.format,
            unit=line.unit,
            default_quantity=Decimal("1"),
            max_quantity=DEFAULT_MAX_QUANTITY,
            low=low,
            high=high,
            formula=computed.formula,
            source=computed.source,
            as_of=generated,
            references=computed.references,
            metric=None,
        )

    if line.metric is None or line.rate is None:
        raise PriceTableError(f"metered line {line.id!r} requires metric and rate")
    row = _find_measure(rows, line.platform, line.metric.key)
    if row is None:
        return None
    metric_input, provenance = _metric_from_row(row, line.metric.window)
    if provenance.unit != "percent" and (
        Decimal(0) < provenance.value < Decimal(_PRIVACY_FLOOR)
    ):
        return None
    reference = _reference_for_line(line)

    if line.unit == "ccv_hour":
        if line.hours is None:
            raise PriceTableError(f"live line {line.id!r} requires hours")
        default_range = live(
            metric_input,
            line.hours.default,
            line.rate.low,
            line.rate.high,
            reference=reference,
        )
        default_qty = line.hours.default
        max_qty = line.hours.max
    else:
        default_range = cpm(
            metric_input,
            line.rate.low,
            line.rate.high,
            Decimal("1"),
            reference=reference,
        )
        default_qty = Decimal("1")
        max_qty = DEFAULT_MAX_QUANTITY

    low = _round(
        _bounded_amount(
            max(card.min_booking, default_range.low), f"line {line.id!r} low"
        )
    )
    high = _round(
        _bounded_amount(
            max(card.min_booking, default_range.high), f"line {line.id!r} high"
        )
    )
    return PriceLine(
        id=line.id,
        platform=line.platform,
        format=line.format,
        unit=line.unit,
        default_quantity=default_qty,
        max_quantity=max_qty,
        low=low,
        high=high,
        formula=default_range.formula,
        source=default_range.source,
        as_of=provenance.as_of,
        references=default_range.references,
        metric=provenance,
    )


def _compute_modifier(modifier: Modifier) -> PriceModifier:
    reference = modifier.reference or MODIFIER_DEFAULTS[modifier.id].reference
    return PriceModifier(
        id=modifier.id,
        label=MODIFIER_LABELS.get(modifier.id, modifier.id.replace("_", " ").title()),
        multiplier_low=_round(modifier.multiplier.low),
        multiplier_high=_round(modifier.multiplier.high),
        source=modifier.source,
        reference=reference,
    )


def build_price_table(
    card: RateCard,
    measures: Sequence[Measure | Mapping[str, Any]],
    *,
    generated: date,
) -> PriceTable:
    """Precompute deliverable and modifier price ranges from measures and rate card."""
    rows = [_normalize_row(item) for item in measures]
    lines: list[PriceLine] = []
    missing: list[str] = []
    for line in card.lines:
        computed = _compute_line(card, line, rows, generated)
        if computed is None:
            missing.append(line.id)
        else:
            lines.append(computed)
    for item in lines:
        if item.as_of > generated or (
            item.metric is not None and item.metric.as_of > generated
        ):
            raise PriceTableError("measure row as_of cannot be in the future")
    if card.valid_days > MAX_VALID_DAYS:
        raise PriceTableError("rate card valid_days exceeds allowed maximum")
    if card.max_table_age_days > MAX_TABLE_AGE_DAYS:
        raise PriceTableError("rate card max_table_age_days exceeds allowed maximum")
    try:
        valid_until = generated + timedelta(days=card.valid_days)
    except OverflowError as exc:
        raise PriceTableError("rate card valid_days overflows date range") from exc
    modifiers = tuple(_compute_modifier(mod) for mod in card.modifiers)
    as_of = min((generated, *(line.as_of for line in lines)))
    return PriceTable(
        schema_version=SCHEMA_VERSION,
        kind=KIND,
        notice=NOTICE,
        currency=card.currency,
        generated=generated,
        as_of=as_of,
        valid_days=card.valid_days,
        valid_until=valid_until,
        max_table_age_days=card.max_table_age_days,
        bundle_discount_low=card.bundle_discount.low,
        bundle_discount_high=card.bundle_discount.high,
        bundle_discount_source=DEFAULTS["bundle_discount"].source,
        lines=tuple(lines),
        modifiers=modifiers,
        missing_lines=tuple(missing),
    )


def build_price_table_from_measures_file(
    measures_path: Path,
    gated_dir: Path,
    card: RateCard,
    *,
    generated: date | None = None,
    expected_measures_digest: str | None = None,
    expected_policy: str | None = None,
) -> PriceTable:
    """Build a price table from a verified ``kit-measures.json`` and rate card.

    ``expected_measures_digest`` and ``expected_policy`` pin the file to the
    current build, so a file made before a config or number change is refused.
    """
    from reach_around.kit.measures_file import load_measures_for_build

    doc = load_measures_for_build(measures_path, gated_dir)
    if expected_policy is not None and doc.get("policy") != expected_policy:
        raise PriceTableError(
            "measures file display policy does not match the current build"
        )
    if expected_measures_digest is not None:
        binding = doc.get("binding")
        if (
            not isinstance(binding, Mapping)
            or binding.get("measures") != expected_measures_digest
        ):
            raise PriceTableError(
                "measures file does not match the current build measures"
            )
    table_day = (
        generated if generated is not None else date.fromisoformat(doc["generated"])
    )
    return build_price_table(card, doc["measures"], generated=table_day)


def build_price_table_for_build(
    config: SiteConfig,
    *,
    numbers: Numbers | None,
    imported: ImportedHistory | None,
    generated: date,
) -> PriceTable:
    """Build a price table for a site build through a verified ``kit-measures.json``.

    When the kit has visible measures, emits an owner-only ``kit-measures.json``
    and matching ``kit-binding.json`` in a private temporary directory, enforces
    private-value leak checks, and reads them back through
    ``build_price_table_from_measures_file`` (anchored read, ``lock_fd``, schema
    validation, and build-binding verification). Flat-only rate cards with no
    visible measures compute directly from an empty measure list.
    """
    from reach_around.config.kit import (
        enforce_display_policy,
        gated_projection,
        policy_fingerprint,
    )
    from reach_around.config.numbers import source_platforms
    from reach_around.kit.binding import (
        BINDING_FILE,
        binding_text,
        make_binding,
        rows_digest,
    )
    from reach_around.kit.measures_file import (
        FILE_NAME,
        check_no_private_values,
        measures_document,
        private_scalars,
    )

    kit = config.kit
    if kit is None or kit.rate_card is None:
        raise PriceTableError("kit.rate_card is required to build a price table")
    enforce_display_policy(kit)
    shown = gated_projection(kit, numbers, imported, source_platforms(config))[
        "measures"
    ]
    if not shown:
        return build_price_table(kit.rate_card, [], generated=generated)

    expected_policy = policy_fingerprint()
    expected_measures_digest = rows_digest(shown)
    binding = make_binding(expected_policy, expected_measures_digest, None, "")
    document = measures_document(config, numbers, imported, generated, binding=binding)
    check_no_private_values(
        document, private_scalars(kit, numbers, source_platforms(config), imported)
    )
    text = json.dumps(document, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    with tempfile.TemporaryDirectory(prefix="reach-around-measures-") as raw_tmp:
        tmp_root = Path(os.path.realpath(raw_tmp))
        os.chmod(tmp_root, 0o700)
        gated_tmp = tmp_root / "gated"
        measures_tmp = tmp_root / "measures"
        gated_tmp.mkdir(mode=0o700)
        measures_tmp.mkdir(mode=0o700)
        write_private(
            gated_tmp,
            BINDING_FILE.name,
            binding_text(binding).encode("utf-8"),
            overwrite=False,
            pattern=JSON_NAME,
            forbidden=[measures_tmp],
        )
        measures_path = write_private(
            measures_tmp,
            FILE_NAME,
            text.encode("utf-8"),
            overwrite=False,
            pattern=JSON_NAME,
            forbidden=[gated_tmp],
        )
        return build_price_table_from_measures_file(
            measures_path,
            gated_tmp,
            kit.rate_card,
            generated=generated,
            expected_measures_digest=expected_measures_digest,
            expected_policy=expected_policy,
        )


def write_price_table(
    table: PriceTable,
    out_dir: Path,
    *,
    overwrite: bool = False,
    protect: Sequence[Path] = (),
) -> Path:
    """Write ``sponsor-price-table.json`` owner-only into a confined directory."""
    forbidden = list(protect)
    confine_out_dir(out_dir, forbidden)
    return write_private(
        out_dir,
        PRICE_TABLE_FILE.name,
        table.to_json().encode("utf-8"),
        overwrite=overwrite,
        pattern=JSON_NAME,
        forbidden=forbidden,
    )


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise PriceTableError("the price table has a duplicate key")
        out[key] = value
    return out


def _no_constant(name: str) -> Any:
    raise PriceTableError(f"the price table contains {name}, which is not a number")


def _parse_decimal(raw: Any, label: str) -> Decimal:
    if (
        not isinstance(raw, str)
        or len(raw) > _MAX_DECIMAL_CHARS
        or not _PLAIN_DECIMAL_RE.fullmatch(raw)
    ):
        raise PriceTableError(
            f"price table {label} must be a non-negative plain decimal string"
        )
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise PriceTableError(f"price table {label} is not a valid decimal") from exc
    if not value.is_finite() or value < 0 or value.is_signed():
        raise PriceTableError(
            f"price table {label} must be a non-negative finite number"
        )
    if value > MAX_RATE_AMOUNT:
        raise PriceTableError(f"price table {label} exceeds allowed maximum")
    return value


def _parse_date(raw: Any, label: str) -> date:
    if not isinstance(raw, str) or not _DATE_RE.fullmatch(raw):
        raise PriceTableError(f"price table {label} is not a YYYY-MM-DD date")
    try:
        parsed = date.fromisoformat(raw)
    except ValueError as exc:
        raise PriceTableError(f"price table {label} is not a YYYY-MM-DD date") from exc
    if parsed.isoformat() != raw:
        raise PriceTableError(f"price table {label} is not a YYYY-MM-DD date")
    return parsed


def _parse_str(raw: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(raw, str) or (not allow_empty and not raw):
        raise PriceTableError(f"price table {label} is not valid text")
    return raw


def _parse_int(raw: Any, label: str, *, maximum: int | None = None) -> int:
    if type(raw) is not int or raw < 1:
        raise PriceTableError(f"price table {label} must be a positive integer")
    if maximum is not None and raw > maximum:
        raise PriceTableError(f"price table {label} exceeds allowed maximum")
    return raw


def load_price_table(path: Path, *, lock_fd: int | None = None) -> PriceTable:
    """Read and strictly validate a ``sponsor-price-table.json`` file."""
    try:
        raw = read_anchored(path, MAX_TABLE_BYTES, lock_fd)
    except AnchoredReadError as exc:
        raise PriceTableError(f"the price table cannot be read ({exc})") from exc
    try:
        doc = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicates,
            parse_constant=_no_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise PriceTableError("the price table is not valid JSON") from exc
    if not isinstance(doc, dict):
        raise PriceTableError("the price table top level must be an object")
    expected_keys = {
        "as_of",
        "bundle_discount",
        "currency",
        "generated",
        "kind",
        "lines",
        "max_table_age_days",
        "missing_lines",
        "modifiers",
        "notice",
        "schema_version",
        "valid_days",
        "valid_until",
    }
    if set(doc) != expected_keys:
        raise PriceTableError("the price table has unexpected or missing keys")
    if (
        type(doc["schema_version"]) is not int
        or doc["schema_version"] != SCHEMA_VERSION
    ):
        raise PriceTableError("the price table schema_version is unsupported")
    if doc["kind"] != KIND or doc["notice"] != NOTICE:
        raise PriceTableError("the file is not a sponsor price table")
    bundle = doc["bundle_discount"]
    if not isinstance(bundle, dict) or set(bundle) != {"low", "high", "source"}:
        raise PriceTableError("the price table bundle_discount is malformed")
    if not isinstance(doc["lines"], list) or not isinstance(doc["modifiers"], list):
        raise PriceTableError("the price table lines and modifiers must be lists")
    if not isinstance(doc["missing_lines"], list) or not all(
        isinstance(item, str) and item for item in doc["missing_lines"]
    ):
        raise PriceTableError("the price table missing_lines is malformed")

    currency = _parse_str(doc.get("currency"), "currency")
    if not _CURRENCY_RE.fullmatch(currency):
        raise PriceTableError(
            "price table currency must be a 3-letter uppercase ISO code"
        )
    generated = _parse_date(doc.get("generated"), "generated")
    as_of = _parse_date(doc.get("as_of"), "as_of")
    valid_days = _parse_int(doc.get("valid_days"), "valid_days", maximum=MAX_VALID_DAYS)
    valid_until = _parse_date(doc.get("valid_until"), "valid_until")
    if as_of > generated:
        raise PriceTableError("price table date cannot be after generated")
    try:
        expected_valid_until = generated + timedelta(days=valid_days)
    except OverflowError as exc:
        raise PriceTableError("price table valid_days overflows date range") from exc
    if valid_until != expected_valid_until:
        raise PriceTableError("price table valid_until does not match valid_days")
    max_table_age_days = _parse_int(
        doc.get("max_table_age_days"),
        "max_table_age_days",
        maximum=MAX_TABLE_AGE_DAYS,
    )
    bundle_discount_low = _parse_decimal(bundle.get("low"), "bundle_discount.low")
    bundle_discount_high = _parse_decimal(bundle.get("high"), "bundle_discount.high")
    if bundle_discount_low > bundle_discount_high or bundle_discount_high > Decimal(
        "1"
    ):
        raise PriceTableError("price table bundle_discount bounds are invalid")
    bundle_discount_source = _parse_str(bundle.get("source"), "bundle_discount.source")

    parsed_lines: list[PriceLine] = []
    seen_line_ids: set[str] = set()
    for item in doc["lines"]:
        if not isinstance(item, dict) or set(item) != _LINE_KEYS:
            raise PriceTableError("price table line has unexpected or missing keys")
        unit = item["unit"]
        if unit not in ("ccv_hour", "cpm", "flat"):
            raise PriceTableError("price table line unit is invalid")
        raw_metric = item["metric"]
        if unit == "flat" and raw_metric is not None:
            raise PriceTableError("flat price table line cannot carry a metric")
        if unit != "flat" and raw_metric is None:
            raise PriceTableError("metered price table line requires a metric")
        metric: MetricProvenance | None = None
        if raw_metric is not None:
            if not isinstance(raw_metric, dict) or set(raw_metric) != _METRIC_KEYS:
                raise PriceTableError(
                    "price table line metric has unexpected or missing keys"
                )
            trust_label = _parse_str(raw_metric["trust_label"], "metric.trust_label")
            if trust_label not in _VALID_TRUST_LABELS:
                raise PriceTableError("price table metric.trust_label is invalid")
            metric = MetricProvenance(
                key=_parse_str(raw_metric["key"], "metric.key"),
                label=_parse_str(raw_metric["label"], "metric.label"),
                value=_parse_decimal(raw_metric["value"], "metric.value"),
                unit=_parse_str(raw_metric["unit"], "metric.unit", allow_empty=True),
                window=_parse_str(raw_metric["window"], "metric.window"),
                as_of=_parse_date(raw_metric["as_of"], "metric.as_of"),
                trust_label=trust_label,
                trust_method=_parse_str(
                    raw_metric["trust_method"],
                    "metric.trust_method",
                    allow_empty=True,
                ),
            )
            if metric.unit != "percent" and (
                Decimal(0) < metric.value < Decimal(_PRIVACY_FLOOR)
            ):
                raise PriceTableError(
                    "price table metric value is below the privacy floor"
                )
            if metric.as_of > generated:
                raise PriceTableError("price table date cannot be after generated")
        refs = item["references"]
        if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
            raise PriceTableError("price table line references must be strings")
        line_id = _parse_str(item["id"], "line.id")
        if line_id in seen_line_ids:
            raise PriceTableError("price table line ids must be unique")
        seen_line_ids.add(line_id)
        default_qty = _parse_decimal(item["default_quantity"], "line.default_quantity")
        max_qty = _parse_decimal(item["max_quantity"], "line.max_quantity")
        if default_qty > max_qty:
            raise PriceTableError(
                "price table line default_quantity cannot exceed max_quantity"
            )
        low = _parse_decimal(item["low"], "line.low")
        high = _parse_decimal(item["high"], "line.high")
        if low > high:
            raise PriceTableError("price table line low cannot exceed high")
        line_as_of = _parse_date(item["as_of"], "line.as_of")
        if line_as_of > generated:
            raise PriceTableError("price table date cannot be after generated")
        if metric is not None and line_as_of != metric.as_of:
            raise PriceTableError("price table line as_of must match metric.as_of")
        parsed_lines.append(
            PriceLine(
                id=line_id,
                platform=_parse_str(item["platform"], "line.platform"),
                format=_parse_str(item["format"], "line.format"),
                unit=unit,
                default_quantity=default_qty,
                max_quantity=max_qty,
                low=low,
                high=high,
                formula=_parse_str(item["formula"], "line.formula"),
                source=_parse_str(item["source"], "line.source"),
                as_of=line_as_of,
                references=tuple(refs),
                metric=metric,
            )
        )

    parsed_modifiers: list[PriceModifier] = []
    seen_mod_ids: set[str] = set()
    for mod in doc["modifiers"]:
        if not isinstance(mod, dict) or set(mod) != _MODIFIER_KEYS:
            raise PriceTableError("price table modifier has unexpected or missing keys")
        mod_id = _parse_str(mod["id"], "modifier.id")
        if mod_id in seen_mod_ids:
            raise PriceTableError("price table modifier ids must be unique")
        seen_mod_ids.add(mod_id)
        mult_low = _parse_decimal(mod["multiplier_low"], "modifier.multiplier_low")
        mult_high = _parse_decimal(mod["multiplier_high"], "modifier.multiplier_high")
        if mult_low > mult_high:
            raise PriceTableError(
                "price table modifier multiplier_low cannot exceed multiplier_high"
            )
        mod_source = _parse_str(mod["source"], "modifier.source")
        if mod_source not in _VALID_MODIFIER_SOURCES:
            raise PriceTableError("price table modifier.source is invalid")
        parsed_modifiers.append(
            PriceModifier(
                id=mod_id,
                label=_parse_str(mod["label"], "modifier.label"),
                multiplier_low=mult_low,
                multiplier_high=mult_high,
                source=mod_source,
                reference=_parse_str(
                    mod["reference"], "modifier.reference", allow_empty=True
                ),
            )
        )

    expected_as_of = min((generated, *(line.as_of for line in parsed_lines)))
    if as_of != expected_as_of:
        raise PriceTableError("price table as_of must match the oldest line date")

    return PriceTable(
        schema_version=SCHEMA_VERSION,
        kind=KIND,
        notice=NOTICE,
        currency=currency,
        generated=generated,
        as_of=as_of,
        valid_days=valid_days,
        valid_until=valid_until,
        max_table_age_days=max_table_age_days,
        bundle_discount_low=bundle_discount_low,
        bundle_discount_high=bundle_discount_high,
        bundle_discount_source=bundle_discount_source,
        lines=tuple(parsed_lines),
        modifiers=tuple(parsed_modifiers),
        missing_lines=tuple(doc["missing_lines"]),
    )


def _format_label(raw: str) -> str:
    return raw.replace("_", " ").strip().capitalize()


def _format_decimal_int(value: Decimal) -> str:
    if value == value.to_integral_value():
        return f"{int(value):,}"
    return f"{value:,}"


def _format_percent(fraction: Decimal) -> str:
    pct = (fraction * Decimal(100)).normalize()
    text = format(pct, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text}%"


def _modifier_effect(low: Decimal, high: Decimal) -> str:
    if low >= Decimal("1") and high >= Decimal("1"):
        low_add = _format_percent(low - Decimal("1"))
        high_add = _format_percent(high - Decimal("1"))
        return f"+{low_add}" if low_add == high_add else f"+{low_add} to +{high_add}"
    if low == high:
        return f"x{low}"
    return f"x{low} to x{high}"


def _quantity_text(line: PriceLine) -> str:
    if line.unit == "ccv_hour":
        default_text = _format_decimal_int(line.default_quantity)
        max_text = _format_decimal_int(line.max_quantity)
        unit = "hour" if line.default_quantity == Decimal("1") else "hours"
        return f"{default_text} {unit} default, up to {max_text}"
    return "1 placement"


def format_range(currency: str, low: Decimal, high: Decimal) -> str:
    return f"{currency} {_round(low)} to {_round(high)}"


def sponsor_section_view(
    table: PriceTable,
    *,
    today: date,
    contact: str | None = None,
    has_inquiry: bool = False,
) -> dict[str, Any]:
    """Template context for the gated sponsor section, with clock staleness fallback."""
    stale = table.is_stale(today)
    age_days = table.age_days(today)
    clock_skew = (
        age_days < 0
        or today < table.generated
        or any(
            line.as_of > today
            or (line.metric is not None and line.metric.as_of > today)
            for line in table.lines
        )
    )
    base: dict[str, Any] = {
        "stale": stale,
        "clock_skew": clock_skew,
        "expired": (
            today > table.valid_until
            and not clock_skew
            and age_days <= table.max_table_age_days
        ),
        "empty": not stale and not table.lines,
        "as_of": table.as_of.isoformat(),
        "generated": table.generated.isoformat(),
        "age_days": age_days,
        "max_table_age_days": table.max_table_age_days,
        "currency": table.currency,
        "valid_days": table.valid_days,
        "valid_until": table.valid_until.isoformat(),
        "contact": contact,
        "has_inquiry": has_inquiry,
        "lines": [],
        "modifiers": [],
        "bundle_discount": None,
    }
    if stale or not table.lines:
        return base

    view_lines: list[dict[str, Any]] = []
    for line in table.lines:
        metric_view: dict[str, Any] | None = None
        if line.metric is not None:
            trust_text = TRUST_LABEL_TEXT.get(
                line.metric.trust_label, line.metric.trust_label.capitalize()
            )
            metric_view = {
                "key": line.metric.key,
                "label": line.metric.label,
                "value": _format_decimal_int(line.metric.value),
                "unit": line.metric.unit,
                "window": line.metric.window,
                "as_of": line.metric.as_of.isoformat(),
                "trust": {
                    "label": line.metric.trust_label,
                    "text": trust_text,
                    "method": line.metric.trust_method,
                },
            }
        view_lines.append(
            {
                "id": line.id,
                "platform": line.platform,
                "platform_name": platform_name(line.platform),
                "format": line.format,
                "format_label": _format_label(line.format),
                "unit": line.unit,
                "unit_label": UNIT_LABELS[line.unit],
                "quantity_text": _quantity_text(line),
                "range_text": format_range(table.currency, line.low, line.high),
                "formula": line.formula,
                "source": line.source,
                "references": list(line.references),
                "as_of": line.as_of.isoformat(),
                "metric": metric_view,
            }
        )

    view_modifiers = [
        {
            "id": mod.id,
            "label": mod.label,
            "effect_text": _modifier_effect(mod.multiplier_low, mod.multiplier_high),
            "source": mod.source,
            "reference": mod.reference,
        }
        for mod in table.modifiers
    ]

    bundle: dict[str, str] | None = None
    distinct_platforms = {line.platform.lower() for line in table.lines}
    if len(distinct_platforms) >= 2:
        low_pct = _format_percent(table.bundle_discount_low)
        high_pct = _format_percent(table.bundle_discount_high)
        bundle = {
            "low": low_pct,
            "high": high_pct,
            "source": table.bundle_discount_source,
            "text": (
                f"Packages across two or more platforms take a {low_pct} to "
                f"{high_pct} discount ({high_pct} off the low end, {low_pct} off "
                f"the high end; {table.bundle_discount_source}, creator-editable)."
            ),
        }

    base["lines"] = view_lines
    base["modifiers"] = view_modifiers
    base["bundle_discount"] = bundle
    return base


def price_table_leak_strings(
    kit: KitConfig, price_table: PriceTable | None = None
) -> list[tuple[str, str]]:
    """Leak-guard canaries for ``kit.rate_card`` and precomputed sponsor ranges."""
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(where: str, text: str) -> None:
        if (where, text) not in seen:
            seen.add((where, text))
            found.append((where, text))

    def add_range(prefix: str, currency: str, low: Decimal, high: Decimal) -> None:
        r_low = _round(low)
        r_high = _round(high)
        add(f"{prefix}.range", format_range(currency, r_low, r_high))
        add(f"{prefix}.low", f"{currency} {r_low}")
        add(f"{prefix}.high", f"{currency} {r_high}")

    card = kit.rate_card
    if card is not None:
        add("kit.rate_card.min_booking", f"{card.currency} {_round(card.min_booking)}")
        for index, line in enumerate(card.lines):
            if len(line.id) >= GUARD_MIN_LENGTH:
                add(f"kit.rate_card.lines[{index}].id", line.id)
            if len(line.format) >= GUARD_MIN_LENGTH:
                add(f"kit.rate_card.lines[{index}].format", line.format)
            label = _format_label(line.format)
            if len(label) >= GUARD_MIN_LENGTH and label != line.format:
                add(f"kit.rate_card.lines[{index}].format_label", label)
            if line.unit == "flat" and line.price is not None:
                add_range(
                    f"kit.rate_card.lines[{index}].raw",
                    card.currency,
                    line.price.low,
                    line.price.high,
                )
                low = _round(max(card.min_booking, line.price.low))
                high = _round(max(card.min_booking, line.price.high))
                add_range(f"kit.rate_card.lines[{index}]", card.currency, low, high)
            elif line.rate is not None:
                add_range(
                    f"kit.rate_card.lines[{index}].rate",
                    card.currency,
                    line.rate.low,
                    line.rate.high,
                )
        for index, mod in enumerate(card.modifiers):
            if mod.reference and len(mod.reference) >= GUARD_MIN_LENGTH:
                add(f"kit.rate_card.modifiers[{index}].reference", mod.reference)
            effect = _modifier_effect(
                _round(mod.multiplier.low), _round(mod.multiplier.high)
            )
            if len(effect) >= GUARD_MIN_LENGTH:
                add(f"kit.rate_card.modifiers[{index}].effect", effect)
    if price_table is not None:
        for index, computed in enumerate(price_table.lines):
            if len(computed.id) >= GUARD_MIN_LENGTH:
                add(f"kit.price_table.lines[{index}].id", computed.id)
            if len(computed.format) >= GUARD_MIN_LENGTH:
                add(f"kit.price_table.lines[{index}].format", computed.format)
            label = _format_label(computed.format)
            if len(label) >= GUARD_MIN_LENGTH and label != computed.format:
                add(f"kit.price_table.lines[{index}].format_label", label)
            if len(computed.formula) >= GUARD_MIN_LENGTH:
                add(f"kit.price_table.lines[{index}].formula", computed.formula)
            for ref_idx, ref in enumerate(computed.references):
                if len(ref) >= GUARD_MIN_LENGTH:
                    add(f"kit.price_table.lines[{index}].references[{ref_idx}]", ref)
            if computed.metric is not None:
                if len(computed.metric.label) >= GUARD_MIN_LENGTH:
                    add(
                        f"kit.price_table.lines[{index}].metric.label",
                        computed.metric.label,
                    )
                val_text = _format_decimal_int(computed.metric.value)
                metric_rendered = (
                    f"{computed.metric.label}: {val_text} {computed.metric.unit}"
                ).strip()
                if len(metric_rendered) >= GUARD_MIN_LENGTH:
                    add(
                        f"kit.price_table.lines[{index}].metric.rendered",
                        metric_rendered,
                    )
            add_range(
                f"kit.rate_card.lines[{index}]",
                price_table.currency,
                computed.low,
                computed.high,
            )
        for index, price_mod in enumerate(price_table.modifiers):
            if price_mod.reference and len(price_mod.reference) >= GUARD_MIN_LENGTH:
                add(
                    f"kit.price_table.modifiers[{index}].reference",
                    price_mod.reference,
                )
            effect = _modifier_effect(
                price_mod.multiplier_low, price_mod.multiplier_high
            )
            if len(effect) >= GUARD_MIN_LENGTH:
                add(f"kit.price_table.modifiers[{index}].effect", effect)
    return found
