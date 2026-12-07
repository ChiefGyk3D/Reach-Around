import socket
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from kitpdfharness import fake_renderer, make_config
from reach_around.kit.pdftext import extract_pages
from reach_around.sponsor.formulas import flat
from reach_around.sponsor.invoice import Invoice, build_invoice_pdf
from reach_around.sponsor.quote import Quote, QuoteLine
from reach_around.sponsor.ratecard import RateCard


@pytest.fixture
def accepted_quote() -> Quote:
    return Quote.create(
        RateCard(),
        issued=date(2026, 11, 20),
        sender="Creator",
        recipient="Brand",
        lines=[
            QuoteLine(
                "Video", "USD", flat(Decimal(100), Decimal(100), date(2026, 11, 1))
            )
        ],
        reference="TESTREF",
    )


def test_offline_invoice_and_shared_lines(
    accepted_quote: Quote, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("network access")

    monkeypatch.setattr(socket, "socket", fail)
    invoice = Invoice.issue(
        accepted_quote,
        ledger=tmp_path / "ledger.db",
        issued=date(2026, 11, 21),
        payment_instructions="Pay by bank transfer as agreed",
    )
    assert invoice.quote.lines == accepted_quote.lines
    result = build_invoice_pdf(
        invoice,
        make_config(),
        out_dir=tmp_path / "out",
        name="invoice.pdf",
        renderer=fake_renderer,
    )
    text = " ".join(extract_pages(result.path.read_bytes()))
    assert "Invoice" in text and "Video" in text and "100.00" in text
    assert "Pay by bank transfer as agreed" in text


def test_numbers_persist_and_are_not_reused(
    accepted_quote: Quote, tmp_path: Path
) -> None:
    ledger = tmp_path / "ledger.db"

    def issue() -> Invoice:
        return Invoice.issue(
            accepted_quote,
            ledger=ledger,
            issued=date(2026, 11, 21),
            payment_instructions="By arrangement",
        )

    assert issue().number == 1
    discarded = issue()
    del discarded
    assert issue().number == 3


def test_unsettled_quote_rejected(accepted_quote: Quote, tmp_path: Path) -> None:
    from dataclasses import replace

    line = accepted_quote.lines[0]
    amount = replace(line.amount, high=Decimal(200))
    quote = replace(accepted_quote, lines=(replace(line, amount=amount),))
    with pytest.raises(ValueError, match="fixed"):
        Invoice.issue(
            quote,
            ledger=tmp_path / "ledger.db",
            issued=date(2026, 11, 21),
            payment_instructions="By arrangement",
        )
    assert not (tmp_path / "ledger.db").exists()
