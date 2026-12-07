# SPDX-License-Identifier: Apache-2.0
"""Owner-only quote documents, rendered through the sealed kit PDF pipeline."""

import re
import secrets
import unicodedata
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import astuple, dataclass, is_dataclass
from datetime import date, timedelta
from html import escape
from pathlib import Path

from reach_around.config.kit import pdf_excluded_values
from reach_around.config.models import SiteConfig
from reach_around.config.numbers import Numbers
from reach_around.kit.output import check_name, confine_out_dir
from reach_around.kit.pdf import (
    GATE_PHRASES,
    PdfError,
    PdfLeakError,
    PdfResult,
    Renderer,
    _contains_exact,
    _flat,
    _print,
    _short_gated_strings,
    private_measure_strings,
    private_workdir,
)
from reach_around.kit.stage import stage_page
from reach_around.site.kit import GUARD_MIN_LENGTH, _gated_strings
from reach_around.sponsor.formulas import MixedCurrencyError, Range, blend
from reach_around.sponsor.ratecard import RateCard

_RESERVED = (
    "Quote reference, not an invoice number:",
    "From:",
    "To:",
    "Issued",
    "valid until",
    "Formula:",
    "Total range",
)


def _leak_flat(value: str) -> str:
    # Removing separators can collide distinct values; false positives fail closed.
    return "".join(
        char
        for char in _flat(value)
        if unicodedata.category(char) not in {"Pd", "Cf"} and char != "\u2212"
    )


def _validate_owner_fields(value: object) -> None:
    if isinstance(value, str):
        if (
            any(_flat(label) in _flat(value) for label in _RESERVED)
            or re.search(r"formula\d+:", _flat(value))
            or "formulaend:" in _flat(value)
        ):
            raise ValueError("owner field contains a reserved quote label")
    elif is_dataclass(value) and not isinstance(value, type):
        for item in astuple(value):
            _validate_owner_fields(item)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _validate_owner_fields(key)
            _validate_owner_fields(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            _validate_owner_fields(item)


@dataclass(frozen=True)
class QuoteLine:
    label: str
    currency: str
    amount: Range


@dataclass(frozen=True)
class Quote:
    reference: str
    issued: date
    valid_until: date
    sender: str
    recipient: str
    currency: str
    lines: tuple[QuoteLine, ...]
    modifiers: tuple[QuoteLine, ...]
    total: Range
    deposit: str = "As agreed"
    payment_terms: str = "net 30"
    disclosure: str = (
        "Both parties agree to clear sponsored-content disclosure in the content "
        "and the platform's paid-partnership setting where available."
    )
    revisions: str = "As agreed"
    kill_fee: str = "As agreed"

    def __post_init__(self) -> None:
        _validate_owner_fields(self)

    @classmethod
    def create(
        cls,
        card: RateCard,
        *,
        issued: date,
        sender: str,
        recipient: str,
        lines: Sequence[QuoteLine],
        modifiers: Sequence[QuoteLine] = (),
        total: Range | None = None,
        deposit: str = "As agreed",
        payment_terms: str = "net 30",
        disclosure: str = (
            "Both parties agree to clear sponsored-content disclosure in the content "
            "and the platform's paid-partnership setting where available."
        ),
        revisions: str = "As agreed",
        kill_fee: str = "As agreed",
        reference: str | None = None,
    ) -> "Quote":
        if not lines:
            raise ValueError("at least one line is required")
        if any(line.currency != card.currency for line in (*lines, *modifiers)):
            raise MixedCurrencyError("mixed currencies")
        if modifiers and total is None:
            raise ValueError("a total is required with modifier lines")
        if total is None:
            # Same platform avoids an implicit package discount.
            total = blend([("quote", line.currency, line.amount) for line in lines])
        return cls(
            reference if reference is not None else secrets.token_hex(8).upper(),
            issued,
            issued + timedelta(days=card.valid_days),
            sender,
            recipient,
            card.currency,
            tuple(lines),
            tuple(modifiers),
            total,
            deposit,
            payment_terms,
            disclosure,
            revisions,
            kill_fee,
        )


def _input_phrases(amount: Range) -> list[str]:
    return [
        f"{key}: {value.value} ({value.trust}, as of {value.as_of})"
        for key, value in amount.inputs.items()
    ]


def _line(line: QuoteLine, *, index: int | None = None) -> str:
    amount = line.amount.rounded()
    inputs = "; ".join(_input_phrases(line.amount))
    sources = "; ".join(amount.references)
    formula_label = "Total range formula:" if index is None else f"Formula {index}:"
    return (
        f"<section><h2>{escape(line.label)}</h2><p>{escape(line.currency)} "
        f"{amount.low} to {amount.high}</p><p>{formula_label} "
        f"{escape(amount.formula)} Formula end:</p>"
        f"<p>{escape(inputs)}</p><p>Source: {escape(amount.source)}; "
        f"as of {amount.as_of}; {escape(sources)}</p></section>"
    )


def render_quote(quote: Quote) -> str:
    """Return the sealed HTML, using exactly the kit staging rules."""
    body = (
        "<h1>Quote</h1><p>Quote reference, not an invoice number: "
        f"{escape(quote.reference)}</p>"
        f"<p>Issued {quote.issued}; valid until {quote.valid_until}</p>"
        f"<p>From: {escape(quote.sender)}; To: {escape(quote.recipient)}</p>"
        + "".join(
            _line(line, index=index)
            for index, line in enumerate((*quote.lines, *quote.modifiers), 1)
        )
        + _line(QuoteLine("Total range", quote.currency, quote.total))
        + f"<p>Deposit: {escape(quote.deposit)}; "
        f"payment terms: {escape(quote.payment_terms)}</p>"
        f"<p>Disclosure: {escape(quote.disclosure)}</p>"
        f"<p>Revisions: {escape(quote.revisions)}; "
        f"kill fee: {escape(quote.kill_fee)}</p>"
        "<p>Tax, if any, is added on the invoice. "
        "forms are exchanged outside this page.</p>"
        "<p>Ranges, not offers. The owner confirms a final price in writing.</p>"
    )
    with private_workdir() as work:
        (work / "kit.html").write_text(
            '<html><head><link rel="stylesheet" href="/static/quote.css"></head><body>'
            + body
            + "</body></html>",
            encoding="utf-8",
        )
        (work / "static").mkdir()
        (work / "static" / "quote.css").write_text(
            "@media print { body { color: black; background: white; hyphens: none; } "
            "section { break-inside: avoid; } }",
            encoding="utf-8",
        )
        return stage_page(work, work).html


def build_quote_pdf(
    quote: Quote,
    config: SiteConfig,
    *,
    out_dir: Path,
    name: str,
    renderer: Renderer,
    overwrite: bool = False,
    protect: Sequence[Path] = (),
    numbers: Numbers | None = None,
    allowed_gated_fields: frozenset[str] = frozenset(),
    _document_html: str | None = None,
    _document_check: Callable[[str], None] | None = None,
    _created: date | None = None,
) -> PdfResult:
    """Print a quote and reject unrelated configured private or gated text."""
    kit = config.kit
    if kit is None:
        raise PdfError("a kit config is required for the leak check")
    check_name(name)
    if any(
        not value.strip() for value in (quote.reference, quote.sender, quote.recipient)
    ):
        raise PdfError("required quote field is empty")
    html = render_quote(quote) if _document_html is None else _document_html
    target = confine_out_dir(out_dir, protect)
    private = [
        (field, value)
        for field, value in pdf_excluded_values(kit).items()
        if len(value) >= GUARD_MIN_LENGTH
    ] + list(private_measure_strings(kit, numbers).items())
    gated = _gated_strings(kit)
    short_gated = _short_gated_strings(kit)

    def check(text: str) -> None:
        flat = _flat(text)
        leak_flat = _leak_flat(text)
        for field, value in private:
            if value and _leak_flat(value) and _leak_flat(value) in leak_flat:
                raise PdfLeakError(f"private field {field} appears in the PDF")
        for field, value in gated:
            if (
                value
                and field not in allowed_gated_fields
                and _leak_flat(value)
                and _leak_flat(value) in leak_flat
            ):
                raise PdfLeakError(f"gated field {field} appears in the PDF")
        for field, value in short_gated:
            if (
                value
                and field not in allowed_gated_fields
                and _contains_exact(text, value)
            ):
                raise PdfLeakError(f"gated field {field} appears in the PDF")
        for phrase in GATE_PHRASES:
            if phrase in flat:
                raise PdfLeakError("gate text appears in the PDF")
        if _document_check is not None:
            _document_check(text)
            return
        singletons = (
            f"Quote reference, not an invoice number: {quote.reference}",
            f"From: {quote.sender}; To: {quote.recipient}",
            f"Issued {quote.issued}; valid until {quote.valid_until}",
            f"Total range formula: {quote.total.formula} Formula end:",
        )
        required = [
            f"Quote Quote reference, not an invoice number: {quote.reference}",
            f"Deposit: {quote.deposit}; payment terms: {quote.payment_terms}",
            f"Disclosure: {quote.disclosure}",
            f"Revisions: {quote.revisions}; kill fee: {quote.kill_fee}",
            "Tax, if any, is added on the invoice. "
            "forms are exchanged outside this page.",
            "Ranges, not offers. The owner confirms a final price in writing.",
        ]
        for line in (
            *quote.lines,
            *quote.modifiers,
            QuoteLine("Total range", quote.currency, quote.total),
        ):
            amount = line.amount.rounded()
            required.append(
                f"{line.label} {line.currency} {amount.low} to {amount.high}"
            )
            required.extend(_input_phrases(line.amount))
            required.append(
                f"Source: {amount.source}; as of {amount.as_of}; "
                + "; ".join(amount.references)
            )
        expected_counts = Counter(_flat(value) for value in required)
        for value in expected_counts:
            count = sum(
                phrase.count(value) * occurrences
                for phrase, occurrences in expected_counts.items()
            )
            if flat.count(value) != count:
                raise PdfError("quote text is missing or duplicated in the PDF")
        for value in singletons:
            if flat.count(_flat(value)) != 1:
                raise PdfError("quote text is missing or duplicated in the PDF")
        for index, line in enumerate((*quote.lines, *quote.modifiers), 1):
            expected = _flat(f"Formula {index}: {line.amount.formula} Formula end:")
            if flat.count(expected) != 1:
                raise PdfError("quote text is missing or duplicated in the PDF")

    return _print(
        config,
        kit,
        html,
        target_dir=target,
        name=name,
        created=_created or quote.issued,
        renderer=renderer,
        overwrite=overwrite,
        numbers=numbers,
        imported=None,
        public=False,
        forbidden=protect,
        text_check=check,
    )
