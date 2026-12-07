import socket
import sys
import unicodedata
from collections import Counter
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from kitpdfharness import CANARY, fake_renderer, kit_doc, make_config
from reach_around.kit.pdf import PdfLeakError
from reach_around.kit.pdftext import extract_pages
from reach_around.sponsor.formulas import MixedCurrencyError, flat
from reach_around.sponsor.quote import (
    Quote,
    QuoteLine,
    _input_phrases,
    build_quote_pdf,
    render_quote,
)
from reach_around.sponsor.ratecard import RateCard


@pytest.fixture
def quote() -> Quote:
    return Quote.create(
        RateCard(),
        issued=date(2026, 11, 20),
        sender="Creator",
        recipient="Brand",
        lines=[
            QuoteLine(
                "Video", "USD", flat(Decimal(100), Decimal(200), date(2026, 11, 1))
            )
        ],
        reference="TESTREF",
    )


def test_offline_html_and_pdf(
    quote: Quote, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("network access")

    monkeypatch.setattr(socket, "socket", fail)
    assert "Content-Security-Policy" in render_quote(quote)
    result = build_quote_pdf(
        quote,
        make_config(),
        out_dir=tmp_path / "out",
        name="quote.pdf",
        renderer=fake_renderer,
    )
    assert "Video" in " ".join(extract_pages(result.path.read_bytes()))


def test_rendered_input_phrase_multiset(quote: Quote) -> None:
    class Text(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.parts: list[str] = []

        def handle_data(self, data: str) -> None:
            self.parts.extend(data.split("; "))

    parser = Text()
    parser.feed(render_quote(quote))
    lines = (
        *quote.lines,
        *quote.modifiers,
        QuoteLine("Total range", quote.currency, quote.total),
    )
    phrases = [phrase for line in lines for phrase in _input_phrases(line.amount)]
    assert Counter(part for part in parser.parts if part in phrases) == Counter(phrases)


def test_validity_end_date(quote: Quote) -> None:
    assert quote.valid_until == date(2026, 12, 20)
    assert "2026-12-20" in render_quote(quote)


def test_each_line_formula(quote: Quote) -> None:
    assert quote.lines[0].amount.formula in render_quote(quote)


def test_gated_value_absent_and_leak_rejected(quote: Quote, tmp_path: Path) -> None:
    config = make_config()
    result = build_quote_pdf(
        quote,
        config,
        out_dir=tmp_path / "out",
        name="quote.pdf",
        renderer=fake_renderer,
    )
    assert CANARY not in " ".join(extract_pages(result.path.read_bytes()))

    def leaking(html: str, work: Path) -> bytes:
        return fake_renderer(
            html.replace("</body>", f"<p>Acme Fake Co {CANARY}</p></body>"), work
        )

    with pytest.raises(PdfLeakError):
        build_quote_pdf(
            quote, config, out_dir=tmp_path / "out", name="leak.pdf", renderer=leaking
        )


def test_gated_value_at_end_of_line_is_rejected(quote: Quote, tmp_path: Path) -> None:
    from dataclasses import replace

    modified = replace(quote, recipient=f"Acme Fake Co {CANARY}")
    with pytest.raises(PdfLeakError):
        build_quote_pdf(
            modified,
            make_config(),
            out_dir=tmp_path / "out",
            name="line-end.pdf",
            renderer=fake_renderer,
        )


def test_short_gated_value_inside_word_is_allowed(quote: Quote, tmp_path: Path) -> None:
    from dataclasses import replace

    kit = kit_doc()
    kit["partners"] = [{"name": "xyz"}]
    build_quote_pdf(
        replace(quote, recipient="xyzzy"),
        make_config(kit),
        out_dir=tmp_path / "out",
        name="short.pdf",
        renderer=fake_renderer,
    )


def test_deterministic(quote: Quote, tmp_path: Path) -> None:
    a = build_quote_pdf(
        quote,
        make_config(),
        out_dir=tmp_path / "out",
        name="a.pdf",
        renderer=fake_renderer,
    )
    b = build_quote_pdf(
        quote,
        make_config(),
        out_dir=tmp_path / "out",
        name="b.pdf",
        renderer=fake_renderer,
    )
    assert a.path.read_bytes() == b.path.read_bytes()


def test_mixed_currency(quote: Quote) -> None:
    with pytest.raises(MixedCurrencyError):
        Quote.create(
            RateCard(),
            issued=quote.issued,
            sender="Creator",
            recipient="Brand",
            lines=[quote.lines[0], QuoteLine("Other", "EUR", quote.lines[0].amount)],
        )


@pytest.mark.parametrize(
    "field",
    [
        "reference",
        "sender",
        "recipient",
        "currency",
        "deposit",
        "payment_terms",
        "disclosure",
        "revisions",
        "kill_fee",
        "line_label",
        "line_currency",
        "modifier_label",
        "modifier_currency",
        "formula",
        "source",
        "references",
        "input_key",
        "input_trust",
        "total_formula",
        "total_source",
        "total_references",
        "total_input_key",
        "total_input_trust",
    ],
)
def test_owner_fields_cannot_authorize_gated_value(
    quote: Quote, tmp_path: Path, field: str
) -> None:
    from dataclasses import replace as typed_replace

    replace: Any = typed_replace
    from reach_around.sponsor.formulas import Input

    canary = f"Acme Fake Co {CANARY}"
    amount = quote.lines[0].amount
    line = quote.lines[0]
    if field in {
        "reference",
        "sender",
        "recipient",
        "currency",
        "deposit",
        "payment_terms",
        "disclosure",
        "revisions",
        "kill_fee",
    }:
        quote = replace(quote, **{field: canary})
    elif field in {
        "line_label",
        "line_currency",
        "modifier_label",
        "modifier_currency",
    }:
        line = replace(line, **{field.split("_")[1]: canary})
        quote = replace(
            quote, **{"modifiers" if field.startswith("modifier") else "lines": (line,)}
        )
    else:
        total = field.startswith("total_")
        key = field.removeprefix("total_")
        if key == "input_key":
            amount = replace(
                amount, inputs={canary: next(iter(amount.inputs.values()))}
            )
        elif key == "input_trust":
            amount = replace(
                amount, inputs={"metric": Input(Decimal(1), canary, quote.issued)}
            )
        elif key == "references":
            amount = replace(amount, references=(canary,))
        else:
            amount = replace(amount, **{key: canary})
        quote = (
            replace(quote, total=amount)
            if total
            else replace(quote, lines=(replace(line, amount=amount),))
        )
    with pytest.raises(PdfLeakError):
        build_quote_pdf(
            quote,
            make_config(),
            out_dir=tmp_path / "out",
            name="quote.pdf",
            renderer=fake_renderer,
        )


def test_gated_allowlist_and_unicode(quote: Quote, tmp_path: Path) -> None:
    from dataclasses import replace as typed_replace

    replace: Any = typed_replace

    value = f"Acme Fake Co {CANARY}"
    modified = replace(quote, sender=value)
    with pytest.raises(PdfLeakError):
        build_quote_pdf(
            modified,
            make_config(),
            out_dir=tmp_path / "out",
            name="a.pdf",
            renderer=fake_renderer,
        )
    build_quote_pdf(
        modified,
        make_config(),
        out_dir=tmp_path / "out",
        name="b.pdf",
        renderer=fake_renderer,
        allowed_gated_fields=frozenset({"kit.partners[0].name"}),
    )
    variant = value.lower().replace(" ", "\u00a0").replace("canary", "ca\u00adnary")
    with pytest.raises(PdfLeakError):
        build_quote_pdf(
            replace(quote, sender=variant),
            make_config(),
            out_dir=tmp_path / "out",
            name="c.pdf",
            renderer=fake_renderer,
        )


def test_missing_label_cannot_be_satisfied_elsewhere(
    quote: Quote, tmp_path: Path
) -> None:
    from dataclasses import replace as typed_replace

    replace: Any = typed_replace
    from reach_around.kit.pdf import PdfError

    modified = replace(quote, sender="USD")

    def drop_from(html: str, work: Path) -> bytes:
        return fake_renderer(html.replace("From: USD; ", ""), work)

    with pytest.raises(PdfError, match="missing"):
        build_quote_pdf(
            modified,
            make_config(),
            out_dir=tmp_path / "out",
            name="a.pdf",
            renderer=drop_from,
        )
    equal = replace(quote, sender="Same", recipient="Same")
    build_quote_pdf(
        equal,
        make_config(),
        out_dir=tmp_path / "out",
        name="b.pdf",
        renderer=fake_renderer,
    )

    def drop_reference(html: str, work: Path) -> bytes:
        return fake_renderer(
            html.replace(
                "Quote reference, not an invoice number: TESTREF",
                "Quote reference, not an invoice number: missing",
            ),
            work,
        )

    repeated = replace(quote, lines=(replace(quote.lines[0], label="TESTREF"),))
    with pytest.raises(PdfError, match="missing"):
        build_quote_pdf(
            repeated,
            make_config(),
            out_dir=tmp_path / "out",
            name="c.pdf",
            renderer=drop_reference,
        )


def test_empty_required_field_rejected_before_render(
    quote: Quote, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace as typed_replace

    replace: Any = typed_replace
    from reach_around.kit.pdf import PdfError

    def fail(*args: object, **kwargs: object) -> str:
        raise AssertionError("rendered")

    monkeypatch.setattr("reach_around.sponsor.quote.render_quote", fail)
    for field in ("sender", "recipient", "reference"):
        with pytest.raises(PdfError, match="empty"):
            build_quote_pdf(
                replace(quote, **{field: "  "}),
                make_config(),
                out_dir=tmp_path / "out",
                name="a.pdf",
                renderer=fake_renderer,
            )


def test_callback_pipeline_guards(quote: Quote, tmp_path: Path) -> None:
    from kitpdfharness import make_pdf
    from reach_around.kit.output import OutputError
    from reach_around.kit.pdf import MAX_PAGES, MAX_PDF_BYTES, PdfError

    def build(name: str, renderer: Any = fake_renderer, **kwargs: Any) -> object:
        return build_quote_pdf(
            quote,
            make_config(),
            out_dir=tmp_path / "out",
            name=name,
            renderer=renderer,
            **kwargs,
        )

    def oversized(html: str, work: Path) -> bytes:
        return fake_renderer(html, work) + b"x" * MAX_PDF_BYTES

    def pages(html: str, work: Path) -> bytes:
        return make_pdf([["text"]] * (MAX_PAGES + 1))

    with pytest.raises(PdfError, match="larger"):
        build("size.pdf", oversized)
    with pytest.raises(PdfError, match="pages"):
        build("pages.pdf", pages)
    with pytest.raises(OutputError):
        build("forbidden.pdf", protect=(tmp_path / "out",))
    build("existing.pdf")
    with pytest.raises(OutputError):
        build("existing.pdf")


@pytest.mark.parametrize(
    "label",
    [
        "From:",
        "To:",
        "Issued",
        "valid until",
        "Formula:",
        "Ｆｏｒｍｕｌａ １: base",
        "Total range formula:",
        "Quote reference, not an invoice number:",
    ],
)
def test_reserved_labels_rejected_at_creation(quote: Quote, label: str) -> None:
    with pytest.raises(ValueError, match="reserved"):
        Quote.create(
            RateCard(),
            issued=quote.issued,
            sender=quote.sender,
            recipient=quote.recipient,
            lines=quote.lines,
            disclosure=f"{label} TESTREF",
        )


def test_reserved_reference_rejected_in_direct_model(quote: Quote) -> None:
    from dataclasses import replace

    with pytest.raises(ValueError, match="reserved"):
        replace(quote, disclosure="Quote reference, not an invoice number: TESTREF")


def test_reserved_label_in_nested_formula_rejected_at_creation(quote: Quote) -> None:
    from dataclasses import replace

    line = quote.lines[0]
    amount = replace(line.amount, formula="Issued")
    with pytest.raises(ValueError, match="reserved"):
        Quote.create(
            RateCard(),
            issued=quote.issued,
            sender=quote.sender,
            recipient=quote.recipient,
            lines=[replace(line, amount=amount)],
        )


@pytest.mark.parametrize(
    "dash",
    [
        "-",
        "\u2010",
        "\u2011",
        "\u2012",
        "\u2013",
        "\u2014",
        "\u2015",
        "\u2212",
        "\u00ad",
        "\ufe58",
        "\ufe63",
        "\uff0d",
    ],
)
@pytest.mark.parametrize("kind", ["private", "gated"])
def test_split_leak_comparison(
    quote: Quote, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dash: str, kind: str
) -> None:
    from reach_around.sponsor import quote as quote_module

    monkeypatch.setattr(
        quote_module,
        "pdf_excluded_values",
        lambda kit, kind=kind: (
            {"test": "ConfidentialSponsor123"} if kind == "private" else {}
        ),
    )
    monkeypatch.setattr(
        quote_module, "private_measure_strings", lambda kit, numbers: {}
    )
    monkeypatch.setattr(
        quote_module,
        "_gated_strings",
        lambda kit, kind=kind: (
            [("test", "ConfidentialSponsor123")] if kind == "gated" else []
        ),
    )
    monkeypatch.setattr(quote_module, "_short_gated_strings", lambda kit: [])

    def check_only(*args: Any, **kwargs: Any) -> Any:
        kwargs["text_check"](f"ConfidentialSpon{dash}\nsor123")
        raise AssertionError("leak was missed")

    monkeypatch.setattr(quote_module, "_print", check_only)
    with pytest.raises(PdfLeakError):
        build_quote_pdf(
            quote,
            make_config(),
            out_dir=tmp_path / "out",
            name="test.pdf",
            renderer=fake_renderer,
        )


def test_duplicate_line_formula_missing_and_total_formula_missing(
    quote: Quote, tmp_path: Path
) -> None:
    from dataclasses import replace

    from reach_around.kit.pdf import PdfError

    repeated = replace(quote, lines=(quote.lines[0], quote.lines[0]))
    formula = f"<p>Formula 1: {quote.lines[0].amount.formula} Formula end:</p>"

    def drop_line(html: str, work: Path) -> bytes:
        return fake_renderer(html.replace(formula, "", 1), work)

    def drop_total(html: str, work: Path) -> bytes:
        return fake_renderer(
            html.replace("Total range formula:", "Total range omitted:"), work
        )

    for modified, renderer in ((repeated, drop_line), (quote, drop_total)):
        with pytest.raises(PdfError, match="missing"):
            build_quote_pdf(
                modified,
                make_config(),
                out_dir=tmp_path / "out",
                name="missing.pdf",
                renderer=renderer,
            )


def test_every_dash_and_selected_format_characters_rejected(
    quote: Quote, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.sponsor import quote as quote_module

    monkeypatch.setattr(
        quote_module, "private_measure_strings", lambda kit, numbers: {}
    )
    monkeypatch.setattr(quote_module, "_short_gated_strings", lambda kit: [])
    separators = [
        chr(i)
        for i in range(sys.maxunicode + 1)
        if unicodedata.category(chr(i)) == "Pd"
    ]
    separators += ["\u00ad", "\u200b", "\u200d", "\ufeff", "\u2212"]
    assert separators
    for kind in ("private", "gated"):
        monkeypatch.setattr(
            quote_module,
            "pdf_excluded_values",
            lambda kit, kind=kind: (
                {"test": "ConfidentialSponsor123"} if kind == "private" else {}
            ),
        )
        monkeypatch.setattr(
            quote_module,
            "_gated_strings",
            lambda kit, kind=kind: (
                [("test", "ConfidentialSponsor123")] if kind == "gated" else []
            ),
        )
        for separator in separators:
            for line_break in ("", "\n"):

                def check_only(
                    *args: Any,
                    separator: str = separator,
                    line_break: str = line_break,
                    **kwargs: Any,
                ) -> Any:
                    kwargs["text_check"](
                        f"ConfidentialSpon{separator}{line_break}sor123"
                    )
                    raise AssertionError("leak was missed")

                monkeypatch.setattr(quote_module, "_print", check_only)
                with pytest.raises(PdfLeakError):
                    build_quote_pdf(
                        quote,
                        make_config(),
                        out_dir=tmp_path / "out",
                        name="test.pdf",
                        renderer=fake_renderer,
                    )


def test_extracted_split_leak_rejected(
    quote: Quote, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kitpdfharness import make_pdf
    from reach_around.sponsor import quote as quote_module

    monkeypatch.setattr(
        quote_module,
        "pdf_excluded_values",
        lambda kit: {"test": "ConfidentialSponsor123"},
    )
    monkeypatch.setattr(
        quote_module, "private_measure_strings", lambda kit, numbers: {}
    )

    def renderer(html: str, work: Path) -> bytes:
        return make_pdf([["ConfidentialSpon-", "sor123"]])

    with pytest.raises(PdfLeakError):
        build_quote_pdf(
            quote,
            make_config(),
            out_dir=tmp_path / "out",
            name="split.pdf",
            renderer=renderer,
        )


def test_formula_prefix_and_double_digit_labels(quote: Quote, tmp_path: Path) -> None:
    from dataclasses import replace

    from reach_around.kit.pdf import PdfError

    base = replace(
        quote.lines[0], amount=replace(quote.lines[0].amount, formula="base")
    )
    extended = replace(base, amount=replace(base.amount, formula="base + adjustment"))
    modified = replace(quote, lines=(base, extended, *(extended for _ in range(9))))

    def drop_first(html: str, work: Path) -> bytes:
        return fake_renderer(html.replace("Formula 1: base Formula end:", "", 1), work)

    build_quote_pdf(
        modified,
        make_config(),
        out_dir=tmp_path / "out",
        name="valid.pdf",
        renderer=fake_renderer,
    )
    with pytest.raises(PdfError, match="missing"):
        build_quote_pdf(
            modified,
            make_config(),
            out_dir=tmp_path / "out",
            name="missing.pdf",
            renderer=drop_first,
        )


def test_short_excluded_value_allowed_but_long_value_rejected(
    quote: Quote, tmp_path: Path
) -> None:
    kit = kit_doc()
    kit["turnstile_site_key"] = "A"
    config = make_config(kit)
    build_quote_pdf(
        quote,
        config,
        out_dir=tmp_path / "out",
        name="short-key.pdf",
        renderer=fake_renderer,
    )
    kit["turnstile_site_key"] = "PrivateSiteKey987654"

    def leaking(html: str, work: Path) -> bytes:
        return fake_renderer(
            html.replace("</body>", "<p>PrivateSiteKey987654</p></body>"), work
        )

    with pytest.raises(PdfLeakError):
        build_quote_pdf(
            quote,
            make_config(kit),
            out_dir=tmp_path / "out",
            name="long-key.pdf",
            renderer=leaking,
        )


@pytest.mark.parametrize(
    "field",
    [
        "heading",
        "reference_label",
        "line_label",
        "line_price",
        "line_input",
        "line_source",
        "modifier_label",
        "modifier_price",
        "modifier_input",
        "modifier_source",
        "total_label",
        "total_price",
        "total_input",
        "total_source",
        "deposit",
        "payment_terms",
        "disclosure",
        "revisions",
        "kill_fee",
        "forms",
        "ranges",
    ],
)
def test_missing_displayed_field_rejected(
    quote: Quote, tmp_path: Path, field: str
) -> None:
    from dataclasses import replace

    from reach_around.kit.pdf import PdfError
    from reach_around.sponsor.formulas import Input

    amount = replace(
        quote.lines[0].amount,
        inputs={"audience": Input(Decimal(42), "estimated", date(2026, 11, 2))},
        source="Owner estimate",
        references=("Reference ABC",),
    )
    line = replace(quote.lines[0], amount=amount)
    modifier = replace(
        line,
        label="Modifier",
        amount=replace(amount, low=Decimal(10), high=Decimal(20)),
    )
    total = replace(amount, low=Decimal(110), high=Decimal(220))
    modified = replace(quote, lines=(line,), modifiers=(modifier,), total=total)
    targets = {
        "heading": "<h1>Quote</h1>",
        "reference_label": "not an invoice number:",
        "line_label": "<h2>Video</h2>",
        "line_price": "USD 100.00 to 200.00",
        "modifier_label": "<h2>Modifier</h2>",
        "modifier_price": "USD 10.00 to 20.00",
        "total_label": "<h2>Total range</h2>",
        "total_price": "USD 110.00 to 220.00",
        "deposit": "Deposit: As agreed",
        "payment_terms": "payment terms: net 30",
        "disclosure": f"Disclosure: {quote.disclosure}",
        "revisions": "Revisions: As agreed",
        "kill_fee": "kill fee: As agreed",
        "forms": "forms are exchanged outside this page.",
        "ranges": "Ranges, not offers. The owner confirms a final price in writing.",
    }
    section_index = {"line": 0, "modifier": 1, "total": 2}

    def dropping(html: str, work: Path) -> bytes:
        if field.endswith(("_input", "_source")):
            kind, part = field.split("_")
            sections = html.split("</section>")
            index = section_index[kind]
            target = (
                "audience: 42 (estimated, as of 2026-11-02)"
                if part == "input"
                else "Source: Owner estimate; as of 2026-11-01; Reference ABC"
            )
            assert target in sections[index]
            sections[index] = sections[index].replace(target, "", 1)
            html = "</section>".join(sections)
        else:
            target = targets[field]
            assert target in html
            html = html.replace(target, "", 1)
        return fake_renderer(html, work)

    with pytest.raises(PdfError, match="missing"):
        build_quote_pdf(
            modified,
            make_config(),
            out_dir=tmp_path / "out",
            name="missing.pdf",
            renderer=dropping,
        )
