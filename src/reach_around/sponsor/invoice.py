# SPDX-License-Identifier: Apache-2.0
"""Local invoice issuance and offline rendering. No payments are processed."""

import errno
import os
import tempfile
from collections import Counter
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


class _InvoiceDb(SqliteDb):
    """Apply the invoice ledger's stricter existing file-mode policy."""

    @staticmethod
    def _check_file(info: os.stat_result) -> None:
        SqliteDb._check_file(info)
        if info.st_mode & 0o022:
            raise PermissionError("the invoice ledger is writable by others")

    @classmethod
    def _prepare_file(cls, path: Path) -> tuple[int, int]:
        try:
            return super()._prepare_file(path)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise PermissionError("the invoice ledger is a symlink") from exc
            raise


def _read_head(path: Path) -> int:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return 0
    try:
        info = os.fstat(fd)
        _InvoiceDb._check_file(info)
        if info.st_mode & 0o077:
            raise PermissionError("the invoice head is not private")
        data = os.read(fd, 32)
        if len(data) >= 32 or not data.endswith(b"\n") or not data[:-1].isdigit():
            raise ValueError("invalid invoice head")
        return int(data[:-1])
    finally:
        os.close(fd)


def _write_head(path: Path, number: int) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(f"{number}\n".encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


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
        db = _InvoiceDb(ledger)
        try:
            with db.transaction(immediate=True):
                db.execute(
                    "CREATE TABLE IF NOT EXISTS invoices "
                    "(number INTEGER PRIMARY KEY AUTOINCREMENT)"
                )
                head = ledger.with_name(ledger.name + ".head")
                highest = int(
                    db.query("SELECT COALESCE(MAX(number), 0) FROM invoices")[0][0]
                )  # type: ignore[call-overload]
                if highest < _read_head(head):
                    raise ValueError(
                        "invoice ledger is older than its head; "
                        "reconcile issued invoices"
                    )
                db.execute("INSERT INTO invoices DEFAULT VALUES")
                rows = db.query("SELECT last_insert_rowid()")
                number = int(rows[0][0])  # type: ignore[call-overload]
                _write_head(head, number)
        finally:
            db.close()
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
            f"Invoice Invoice number: {invoice.number}",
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
        expected_counts = Counter(_flat(value) for value in required)
        for value in expected_counts:
            count = sum(
                phrase.count(value) * occurrences
                for phrase, occurrences in expected_counts.items()
            )
            if flat.count(value) != count:
                raise PdfError("invoice text is missing or duplicated in the PDF")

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
