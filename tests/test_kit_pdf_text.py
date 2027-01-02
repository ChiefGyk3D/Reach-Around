# SPDX-License-Identifier: Apache-2.0
"""The text extractor the PDF leak check relies on (no dependency, no browser)."""

from __future__ import annotations

import zlib

import pytest

from kitpdfharness import make_pdf
from reach_around.kit.pdftext import PdfTextError, extract_pages


def test_extracts_each_page_in_order_with_tj_tjs_digits_and_ligatures() -> None:
    pdf = make_pdf(
        [["Hello Partner 2027", "Rates: Ask me!", "Third line here"], ["Page two"]]
    )
    pages = extract_pages(pdf)
    assert len(pages) == 2
    joined = [" ".join(p.split()) for p in pages]
    assert "Hello Partner 2027" in joined[0]
    assert "Rates: Ask me!" in joined[0].replace("\n", " ")
    assert "Third line here" in joined[0]
    assert "fi" in joined[0]  # a ligature glyph maps to two characters
    assert joined[1].startswith("Page two")


def test_text_is_found_even_when_a_run_is_split_by_kerning() -> None:
    # the second line of make_pdf is written with a TJ array and a kern number
    pages = extract_pages(make_pdf([["aaaa", "BreakMeIntoTwoParts"]]))
    assert "BreakMeIntoTwoParts" in pages[0].replace("\n", "")


def test_a_pdf_with_no_pages_is_an_error() -> None:
    with pytest.raises(PdfTextError):
        extract_pages(make_pdf([]))


def test_garbage_is_an_error_not_an_empty_result() -> None:
    with pytest.raises(PdfTextError):
        extract_pages(b"not a pdf at all")


def test_a_form_xobject_is_refused_because_its_text_would_be_missed() -> None:
    with pytest.raises(PdfTextError, match="form"):
        extract_pages(make_pdf([["x y z"]], form_xobject=True))


def test_a_decompression_bomb_is_refused() -> None:
    pdf = make_pdf([["x y z"]])
    bomb = zlib.compress(b"\x00" * (40 * 1024 * 1024))
    marker = b"stream\n"
    start = pdf.index(marker) + len(marker)
    # replace the first stream (the CMap) with the bomb and fix its /Length
    end = pdf.index(b"\nendstream", start)
    head = pdf[:start]
    head = head[: head.rindex(b"/Length")] + f"/Length {len(bomb)}>> ".encode()
    head += b"stream\n"
    bad = head + bomb + pdf[end:]
    with pytest.raises(PdfTextError):
        extract_pages(bad)


def test_trailing_objects_and_root_after_eof_are_refused() -> None:
    pdf = make_pdf([["Legitimate visible text"]])
    trailing = (
        b"99 0 obj\n<</Type /Catalog /Pages 2 0 R>>\nendobj\n"
        b"trailer\n<</Root 99 0 R>>\n"
    )
    with pytest.raises(PdfTextError):
        extract_pages(pdf + trailing)


def test_incremental_update_revision_is_refused() -> None:
    first = make_pdf([["Legitimate visible text"]])
    second = make_pdf([["Replaced visible text"]])
    with pytest.raises(PdfTextError):
        extract_pages(first + second[len(b"%PDF-1.4\n") :])


def test_xrefstm_hybrid_trailer_is_refused() -> None:
    pdf = make_pdf([["Legitimate visible text"]])
    hybrid = pdf.replace(b"/Info 1 0 R>>", b"/Info 1 0 R\n/XRefStm 100>>", 1)
    with pytest.raises(PdfTextError, match="incremental"):
        extract_pages(hybrid)


def test_trailing_bytes_between_stream_length_and_endstream_are_refused() -> None:
    pdf = make_pdf([["Legitimate visible text"]])
    bad = pdf.replace(b"\nendstream", b"EXTRA\nendstream", 1)
    # Repair xref offsets after inserting 5 bytes before the first endstream.
    insert_at = pdf.index(b"\nendstream")
    xref_pos = bad.index(b"xref\n")
    head, tail = bad[:xref_pos], bad[xref_pos:]
    fixed_rows = []
    for line in tail.splitlines(keepends=True):
        if len(line) == 20 and line.endswith(b" n \n"):
            off = int(line[:10])
            if off > insert_at:
                line = f"{off + 5:010d}".encode() + line[10:]
        fixed_rows.append(line)
    rebuilt = head + b"".join(fixed_rows)
    old_xref = pdf.index(b"xref\n")
    old_startxref = f"startxref\n{old_xref}\n".encode()
    new_startxref = f"startxref\n{xref_pos}\n".encode()
    rebuilt = rebuilt.replace(old_startxref, new_startxref, 1)
    with pytest.raises(PdfTextError, match="endstream"):
        extract_pages(rebuilt)


def test_parse_objects_scales_linearly_for_many_objects() -> None:
    import time

    from reach_around.kit.pdftext import _parse_objects, _parse_xref

    count = 3000
    body = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for n in range(1, count + 1):
        offsets.append(len(body))
        body += f"{n} 0 obj\n<</K {n}>>\nendobj\n".encode()
    # Final stream object after 3,000 non-stream objects proves bounded per-object scan.
    stream_payload = b"A" * 65536
    offsets.append(len(body))
    body += (
        f"{count + 1} 0 obj\n<</Length {len(stream_payload)}>> stream\n".encode()
        + stream_payload
        + b"\nendstream\nendobj\n"
    )
    total = count + 1
    xref_pos = len(body)
    body += f"xref\n0 {total + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        body += f"{off:010d} 00000 n \n".encode()
    body += (
        f"trailer\n<</Size {total + 1} /Root 1 0 R>>\nstartxref\n{xref_pos}\n%%EOF\n"
    ).encode()
    data = bytes(body)

    start = time.monotonic()
    parsed_offsets, parsed_xref, _ = _parse_xref(data)
    objects = _parse_objects(data, parsed_offsets, parsed_xref)
    elapsed = time.monotonic() - start
    assert len(objects) == total
    assert objects[total].stream == stream_payload
    assert elapsed < 1.0, f"_parse_objects took {elapsed:.2f}s for {total} objects"


def test_nested_parentheses_in_literal_string_are_preserved() -> None:
    from reach_around.kit.pdftext import _CMap, _page_text

    cmap_text = (
        "1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        "4 beginbfchar\n"
        "<28> <0028>\n"
        "<41> <0041>\n"
        "<42> <0042>\n"
        "<29> <0029>\n"
        "endbfchar\n"
    )
    cmap = _CMap(cmap_text)
    extracted = _page_text(b"BT /F1 12 Tf ((AB)) Tj ET", {b"F1": cmap})
    assert extracted.strip() == "(AB)"


def test_repeated_large_bfrange_entries_fail_fast_at_mapping_limit() -> None:
    import time

    from reach_around.kit.pdftext import _CMap

    bomb_cmap = (
        "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
        "2 beginbfrange\n"
        "<0000> <FFFF> <0020>\n"
        "<0000> <FFFF> <0020>\n"
        "endbfrange\n"
    )
    start = time.monotonic()
    with pytest.raises(PdfTextError, match="mapping limit"):
        _CMap(bomb_cmap)
    assert time.monotonic() - start < 0.1


def test_octal_and_non_special_backslash_escapes_decode_accurately() -> None:
    from reach_around.kit.pdftext import _CMap, _page_text

    cmap_text = (
        "1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        "9 beginbfchar\n"
        "<53> <0053>\n"
        "<45> <0045>\n"
        "<43> <0043>\n"
        "<52> <0052>\n"
        "<54> <0054>\n"
        "<33> <0033>\n"
        "<38> <0038>\n"
        "<39> <0039>\n"
        "<41> <0041>\n"
        "endbfchar\n"
    )
    cmap = _CMap(cmap_text)
    assert (
        _page_text(b"BT /F1 12 Tf (\\123ECRET) Tj ET", {b"F1": cmap}).strip()
        == "SECRET"
    )
    assert _page_text(b"BT /F1 12 Tf (\\8\\9) Tj ET", {b"F1": cmap}).strip() == "89"
    assert _page_text(b"BT /F1 12 Tf (A\\\r\nA) Tj ET", {b"F1": cmap}).strip() == "AA"


def test_literal_many_octal_escapes_scales_linearly() -> None:
    import time

    from reach_around.kit.pdftext import _literal

    raw = b"(" + b"\\101" * 50_000 + b")"
    start = time.monotonic()
    decoded = _literal(raw)
    elapsed = time.monotonic() - start
    assert decoded == b"A" * 50_000
    assert elapsed < 0.2, f"_literal took {elapsed:.2f}s for 50k octal escapes"


def test_streaming_content_tokenizer_rejects_repeated_open_brackets_immediately() -> (
    None
):
    import time

    from reach_around.kit.pdftext import _page_text

    flood = b"[" * 2_000_000
    start = time.monotonic()
    with pytest.raises(PdfTextError, match="nested arrays"):
        _page_text(flood, {})
    assert time.monotonic() - start < 0.1


@pytest.mark.parametrize(
    "stream",
    [
        b"BT /F1 12 Tf [(AB)",
        b"BT /F1 12 Tf [(AB) Tj ET",
    ],
)
def test_unterminated_array_in_content_stream_is_refused(stream: bytes) -> None:
    from reach_around.kit.pdftext import _CMap, _page_text

    cmap_text = (
        "1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        "2 beginbfchar\n<41> <0041>\n<42> <0042>\nendbfchar\n"
    )
    cmap = _CMap(cmap_text)
    with pytest.raises(PdfTextError, match="unterminated array"):
        _page_text(stream, {b"F1": cmap})


def test_unmatched_closing_bracket_in_content_stream_is_refused() -> None:
    from reach_around.kit.pdftext import _CMap, _page_text

    cmap_text = (
        "1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        "2 beginbfchar\n<41> <0041>\n<42> <0042>\nendbfchar\n"
    )
    cmap = _CMap(cmap_text)
    with pytest.raises(PdfTextError, match="unmatched closing bracket"):
        _page_text(b"BT /F1 12 Tf (AB) ] Tj ET", {b"F1": cmap})


@pytest.mark.parametrize(
    "prefix",
    [
        b"% /Root 99 0 R\n",
        b"/Note (/Root 99 0 R)\n",
    ],
)
def test_trailer_comment_or_literal_root_does_not_shadow_real_root(
    prefix: bytes,
) -> None:
    pdf = make_pdf([["Visible text line"]])
    mutated = pdf.replace(b"trailer\n<<", b"trailer\n<<" + prefix, 1)
    pages = extract_pages(mutated)
    assert "Visible text line" in " ".join(pages[0].split())


@pytest.mark.parametrize("row_ending", [b"\r\n", b" \r\n"])
def test_crlf_xref_rows_are_parsed_cleanly(row_ending: bytes) -> None:
    pdf = make_pdf([["Visible text line"]])
    xref_pos = pdf.index(b"xref\n")
    head, tail = pdf[:xref_pos], pdf[xref_pos:]
    out_lines: list[bytes] = []
    for line in tail.splitlines(keepends=True):
        if len(line) == 20 and (line.endswith(b" n \n") or line.endswith(b" f \n")):
            out_lines.append(line[:-2] + row_ending)
        elif line.endswith(b"\n"):
            out_lines.append(line[:-1] + b"\r\n")
        else:
            out_lines.append(line)
    crlf_pdf = head + b"".join(out_lines)
    pages = extract_pages(crlf_pdf)
    assert "Visible text line" in " ".join(pages[0].split())


def test_oversized_xref_row_is_refused() -> None:
    pdf = make_pdf([["Visible text line"]])
    bad = pdf.replace(b"0000000000 65535 f \n", b"0000000000 65535 f  \n", 1)
    with pytest.raises(PdfTextError, match="cross-reference table"):
        extract_pages(bad)
