# SPDX-License-Identifier: Apache-2.0
"""Local invoice issuance and offline rendering. No payments are processed."""

import os
import sqlite3
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from html import escape
from pathlib import Path

from reach_around.config.models import SiteConfig
from reach_around.config.numbers import Numbers
from reach_around.kit.pdf import PdfError, PdfResult, Renderer, _flat
from reach_around.sponsor.quote import (
    Quote,
    QuoteLine,
    _line,
    build_quote_pdf,
    render_quote,
)
from reach_around.store.sqlite import SqliteDb


@dataclass(frozen=True)
class Invoice:
    number: int
    quote: Quote
    issued: date
    payment_instructions: str

    @classmethod
    def issue(
        cls, quote: Quote, *, ledger: Path, issued: date, payment_instructions: str
    ) -> "Invoice":
        """Reserve a number; acceptance is recorded outside the tool.

        Never replace live numbering state from a backup without reconciling it
        against issued PDFs, or invoice numbers may be reissued.
        """
        if not payment_instructions.strip():
            raise ValueError("payment instructions are required")
        if (
            any(
                line.amount.low != line.amount.high
                for line in (*quote.lines, *quote.modifiers)
            )
            or quote.total.low != quote.total.high
        ):
            raise ValueError("invoice amounts must be fixed")
        parent = ledger.parent
        try:
            parent.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            pass
        else:
            parent.chmod(0o700)
        info = parent.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o022
        ):
            raise PermissionError("the invoice ledger directory is not trusted")
        SqliteDb._check_sidecars(ledger)
        try:
            fd = os.open(ledger, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            if ledger.is_symlink():
                raise PermissionError("the invoice ledger is a symlink") from exc
            raise
        try:
            info = os.fstat(fd)
            SqliteDb._check_file(info)
            if info.st_mode & 0o022:
                raise PermissionError("the invoice ledger is writable by others")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with sqlite3.connect(ledger) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS invoices "
                "(number INTEGER PRIMARY KEY AUTOINCREMENT)"
            )
            cursor = db.execute("INSERT INTO invoices DEFAULT VALUES")
            number = cursor.lastrowid
            if number is None:
                raise sqlite3.DatabaseError("invoice number was not assigned")
        return cls(number, quote, issued, payment_instructions)


def render_invoice(invoice: Invoice) -> str:
    quote = invoice.quote
    # Reuse the quote staging and stylesheet, replacing only its document body.
    html = render_quote(quote)
    start = html.index("<body>") + len("<body>")
    end = html.index("</body>", start)
    body = (
        f"<h1>Invoice</h1><p>Invoice number: {invoice.number}</p>"
        f"<p>Quote reference: {escape(quote.reference)}</p>"
        f"<p>Issued {invoice.issued}</p>"
        f"<p>From: {escape(quote.sender)}; To: {escape(quote.recipient)}</p>"
        + "".join(
            _line(line, index=index)
            for index, line in enumerate((*quote.lines, *quote.modifiers), 1)
        )
        + _line(QuoteLine("Total range", quote.currency, quote.total))
        + f"<p>Payment terms: {escape(quote.payment_terms)}</p>"
        + f"<p>Payment instructions: {escape(invoice.payment_instructions)}</p>"
    )
    return html[:start] + body + html[end:]


def build_invoice_pdf(
    invoice: Invoice,
    config: SiteConfig,
    *,
    out_dir: Path,
    name: str,
    renderer: Renderer,
    overwrite: bool = False,
    protect: Sequence[Path] = (),
    numbers: Numbers | None = None,
    allowed_gated_fields: frozenset[str] = frozenset(),
) -> PdfResult:
    quote = invoice.quote

    def check(text: str) -> None:
        flat = _flat(text)
        required = [
            f"Invoice number: {invoice.number}",
            f"Quote reference: {quote.reference}",
            f"Issued {invoice.issued}",
            f"From: {quote.sender}; To: {quote.recipient}",
            f"Payment instructions: {invoice.payment_instructions}",
            f"Payment terms: {quote.payment_terms}",
        ]
        for line in (*quote.lines, *quote.modifiers):
            amount = line.amount.rounded()
            required.append(
                f"{line.label} {line.currency} {amount.low} to {amount.high}"
            )
        amount = quote.total.rounded()
        required.append(f"Total range {quote.currency} {amount.low} to {amount.high}")
        if any(_flat(value) not in flat for value in required):
            raise PdfError("invoice text is missing in the PDF")

    return build_quote_pdf(
        quote,
        config,
        out_dir=out_dir,
        name=name,
        renderer=renderer,
        overwrite=overwrite,
        protect=protect,
        numbers=numbers,
        allowed_gated_fields=allowed_gated_fields,
        _document_html=render_invoice(invoice),
        _document_check=check,
        _created=invoice.issued,
    )
