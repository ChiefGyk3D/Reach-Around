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


def issue_at(quote: Quote, ledger: Path) -> Invoice:
    return Invoice.issue(
        quote, ledger=ledger, issued=date(2026, 11, 21), payment_instructions="Agreed"
    )


@pytest.mark.parametrize(
    "kind",
    [
        "parent_symlink",
        "parent_file",
        "parent_group",
        "parent_world",
        "parent_owner",
        "ledger_symlink",
        "ledger_group",
        "ledger_world",
        "wal",
        "shm",
        "journal",
    ],
)
def test_untrusted_ledger_refused(
    kind: str, accepted_quote: Quote, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    ledger = parent / "ledger.db"
    if kind == "parent_symlink":
        parent.rename(tmp_path / "actual")
        parent.symlink_to(tmp_path / "actual", target_is_directory=True)
    elif kind == "parent_file":
        parent.rmdir()
        parent.touch()
    elif kind in {"parent_group", "parent_world"}:
        parent.chmod(0o720 if kind == "parent_group" else 0o702)
    elif kind == "parent_owner":
        monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    elif kind == "ledger_symlink":
        ledger.symlink_to(parent / "missing")
    elif kind in {"ledger_group", "ledger_world"}:
        ledger.touch(mode=0o600)
        ledger.chmod(0o620 if kind == "ledger_group" else 0o602)
    else:
        (parent / f"ledger.db-{kind}").symlink_to(parent / "missing")
    with pytest.raises((PermissionError, NotADirectoryError)):
        issue_at(accepted_quote, ledger)


def test_private_creation_and_pdf_mode(accepted_quote: Quote, tmp_path: Path) -> None:
    import os
    import stat

    parent = tmp_path / "new"
    old = os.umask(0)
    try:
        invoice = issue_at(accepted_quote, parent / "ledger.db")
    finally:
        os.umask(old)
    assert stat.S_IMODE(parent.stat().st_mode) == 0o700
    assert stat.S_IMODE((parent / "ledger.db").stat().st_mode) == 0o600
    old = os.umask(0)
    try:
        result = build_invoice_pdf(
            invoice,
            make_config(),
            out_dir=tmp_path / "out",
            name="invoice.pdf",
            renderer=fake_renderer,
        )
    finally:
        os.umask(old)
    assert stat.S_IMODE(result.path.stat().st_mode) == 0o600


def test_group_writable_grandparent_refused(
    accepted_quote: Quote, tmp_path: Path
) -> None:
    ancestor = tmp_path / "loose"
    parent = ancestor / "private"
    parent.mkdir(parents=True, mode=0o700)
    ancestor.chmod(0o720)
    with pytest.raises(PermissionError, match="writable by others"):
        issue_at(accepted_quote, parent / "ledger.db")
    assert not (parent / "ledger.db").exists()


def test_ledger_swap_before_connect_refused(
    accepted_quote: Quote, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.store.sqlite import SqliteDb

    ledger = tmp_path / "ledger.db"
    target = tmp_path / "target.db"
    target.touch(mode=0o600)
    original = SqliteDb._same_file

    def swap(db: SqliteDb) -> None:
        ledger.unlink()
        ledger.symlink_to(target)
        original(db)

    monkeypatch.setattr(SqliteDb, "_same_file", swap)
    with pytest.raises(PermissionError):
        issue_at(accepted_quote, ledger)
    assert target.read_bytes() == b""


def test_head_first_run_and_sequence(accepted_quote: Quote, tmp_path: Path) -> None:
    import stat

    ledger = tmp_path / "ledger.db"
    head = tmp_path / "ledger.db.head"
    assert not head.exists()
    assert issue_at(accepted_quote, ledger).number == 1
    assert head.read_text() == "1\n"
    assert stat.S_IMODE(head.stat().st_mode) == 0o600
    assert issue_at(accepted_quote, ledger).number == 2
    assert head.read_text() == "2\n"


def test_older_ledger_restore_refused(accepted_quote: Quote, tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.db"
    assert issue_at(accepted_quote, ledger).number == 1
    backup = ledger.read_bytes()
    assert issue_at(accepted_quote, ledger).number == 2
    ledger.write_bytes(backup)
    with pytest.raises(ValueError, match="older than its head"):
        issue_at(accepted_quote, ledger)


def test_duplicate_line_missing_from_pdf_refused(
    accepted_quote: Quote, tmp_path: Path
) -> None:
    from dataclasses import replace

    from reach_around.kit.pdf import PdfError

    quote = replace(accepted_quote, lines=accepted_quote.lines * 2)
    invoice = issue_at(quote, tmp_path / "ledger.db")

    def drop_line(html: str, work: Path) -> bytes:
        from reach_around.sponsor.quote import _line

        return fake_renderer(html.replace(_line(quote.lines[1], index=2), ""), work)

    with pytest.raises(PdfError, match="invoice text"):
        build_invoice_pdf(
            invoice,
            make_config(),
            out_dir=tmp_path / "out",
            name="a.pdf",
            renderer=drop_line,
        )


def test_missing_invoice_heading_refused(accepted_quote: Quote, tmp_path: Path) -> None:
    from reach_around.kit.pdf import PdfError

    invoice = issue_at(accepted_quote, tmp_path / "ledger.db")

    def drop_heading(html: str, work: Path) -> bytes:
        return fake_renderer(html.replace("<h1>Invoice</h1>", ""), work)

    with pytest.raises(PdfError, match="invoice text"):
        build_invoice_pdf(
            invoice,
            make_config(),
            out_dir=tmp_path / "out",
            name="a.pdf",
            renderer=drop_heading,
        )
