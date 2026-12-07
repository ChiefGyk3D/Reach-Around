import socket
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from kitpdfharness import CANARY, fake_renderer, make_config
from reach_around.kit.pdf import PdfLeakError
from reach_around.kit.pdftext import extract_pages
from reach_around.sponsor.formulas import MixedCurrencyError, flat
from reach_around.sponsor.quote import Quote, QuoteLine, build_quote_pdf, render_quote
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
