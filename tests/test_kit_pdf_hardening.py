# SPDX-License-Identifier: Apache-2.0
"""Fail-closed gaps in the kit PDF code found in review (PR #339)."""

from __future__ import annotations

import os
import re
import shutil
import zlib
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from conftest import fake_browser_path
from kitpdfharness import (
    build_instance,
    fake_renderer,
    kit_doc,
    make_config,
)
from reach_around.config import SiteConfig
from reach_around.config.numbers import Numbers, NumbersEntry
from reach_around.kit.pdf import PdfError, build_kit_pdf
from reach_around.kit.pdftext import PdfTextError, _Budget, _CMap, _show
from reach_around.kit.stage import StageError, stage_page

CREATED = date(2027, 3, 10)
CMAP = (
    "begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
    "1 beginbfchar\n<0003> <0041>\nendbfchar\n"
)


# --- 1: Flate streams must be complete ---


def test_a_truncated_flate_stream_is_refused() -> None:
    packed = zlib.compress(b"x" * 2000)
    with pytest.raises(PdfTextError, match="complete|truncated"):
        _Budget().inflate(packed[:-6], b"<</Filter /FlateDecode>>")


def test_trailing_bytes_after_a_flate_stream_are_refused() -> None:
    packed = zlib.compress(b"x" * 20)
    with pytest.raises(PdfTextError, match="trailing"):
        _Budget().inflate(packed + b"junk", b"<</Filter /FlateDecode>>")
    assert _Budget().inflate(packed, b"<</Filter /FlateDecode>>") == b"x" * 20


# --- 2 and 3: every code must map; a font needs a map ---


def test_an_unmapped_code_is_an_error_not_an_empty_string() -> None:
    cmap = _CMap(CMAP)
    assert cmap.decode(b"\x00\x03") == "A"
    with pytest.raises(PdfTextError, match="unmapped"):
        cmap.decode(b"\x00\x03\x00\x99")


def test_an_incomplete_code_is_an_error() -> None:
    with pytest.raises(PdfTextError, match="incomplete"):
        _CMap(CMAP).decode(b"\x00\x03\x00")


def test_a_font_with_no_unicode_map_is_refused_not_read_as_latin_1() -> None:
    with pytest.raises(PdfTextError, match="ToUnicode|map"):
        _show(("hex", b"0041"), None)


# --- 4: JPEG data after the end marker is dropped ---


def _jpeg_with_tail(tail: bytes, end: bool = True) -> bytes:
    sos = b"\xff\xda" + (4).to_bytes(2, "big") + b"\x00\x00"
    return (
        b"\xff\xd8"
        + sos
        + b"\x01\x02\xff\x00\x03"
        + (b"\xff\xd9" if end else b"")
        + tail
    )


def _embed_jpeg(tmp_path: Path, data: bytes) -> bytes:
    import base64
    import re

    _, site, gated = build_instance(tmp_path)
    (site / "static" / "p.jpg").write_bytes(data)
    page = (gated / "kit.html").read_text(encoding="utf-8")
    marker = '<div class="header-text">'
    img = '<img src="/static/p.jpg" alt="p">'
    (gated / "kit.html").write_text(page.replace(marker, img + marker, 1), "utf-8")
    html = stage_page(gated, site).html
    found = re.search(r"data:image/jpeg;base64,([^\"]+)", html)
    assert found is not None
    return base64.b64decode(found.group(1))


def test_bytes_after_the_jpeg_end_marker_do_not_survive(tmp_path: Path) -> None:
    tail = b"\xff\xe1\x00\x10Exif\x00\x00SECRET-TAIL-CANARY"
    out = _embed_jpeg(tmp_path, _jpeg_with_tail(tail))
    assert b"SECRET-TAIL-CANARY" not in out
    assert out.endswith(b"\xff\xd9") and out.count(b"\xff\xd9") == 1


def test_a_jpeg_with_no_end_marker_is_refused(tmp_path: Path) -> None:
    with pytest.raises(StageError, match="end"):
        _embed_jpeg(tmp_path, _jpeg_with_tail(b"", end=False))


# --- 5: hidden content stays hidden through malformed nesting ---


@pytest.mark.parametrize(
    "fragment",
    [
        "<div hidden><span>secret</span></bogus><p>LEAK</p></div>",
        "<div hidden><p>one</p></p></p><p>LEAK</p></div>",
        "<div hidden></span></em></b><p>LEAK</p></div>",
    ],
)
def test_malformed_end_tags_do_not_unhide_hidden_content(
    tmp_path: Path, fragment: str
) -> None:
    _, site, gated = build_instance(tmp_path)
    page = (gated / "kit.html").read_text(encoding="utf-8")
    marker = '<section class="kit"'
    (gated / "kit.html").write_text(page.replace(marker, fragment + marker, 1), "utf-8")
    html = stage_page(gated, site).html
    assert "LEAK" not in html and "secret" not in html
    assert "Example Creator media kit" in html  # the content after it is back


# --- 6: the site root and static dir are never canonicalized away ---


def test_a_symlinked_site_root_is_refused(tmp_path: Path) -> None:
    _, site, gated = build_instance(tmp_path)
    alias = tmp_path / "alias"
    os.symlink(site, alias)
    with pytest.raises(StageError, match="symbolic link"):
        stage_page(gated, alias)


def test_a_symlinked_static_dir_is_refused(tmp_path: Path) -> None:
    _, site, gated = build_instance(tmp_path)
    real = tmp_path / "elsewhere"
    shutil.move(str(site / "static"), real)
    os.symlink(real, site / "static")
    with pytest.raises(StageError, match="symbolic link"):
        stage_page(gated, site)


# --- 7: cleanup failures are visible ---


def _failing_rmtree(path: object, *args: object, **kwargs: object) -> None:
    raise OSError("cannot remove")


def test_a_cleanup_failure_after_success_fails_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, site, gated = build_instance(tmp_path)
    monkeypatch.setattr(shutil, "rmtree", _failing_rmtree)
    with pytest.raises(PdfError, match="work directory"):
        build_kit_pdf(
            config,
            gated_dir=gated,
            site_dir=site,
            out_dir=tmp_path / "private",
            name="kit.pdf",
            created=CREATED,
            chromium=fake_browser_path(fake_renderer),
        )
    assert not (tmp_path / "private" / "kit.pdf").exists()


def test_a_cleanup_failure_keeps_the_original_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, site, gated = build_instance(tmp_path)
    monkeypatch.setattr(shutil, "rmtree", _failing_rmtree)

    def boom(html: str, work: Path) -> bytes:
        raise PdfError("render failed")

    with pytest.raises(PdfError, match="render failed") as caught:
        build_kit_pdf(
            config,
            gated_dir=gated,
            site_dir=site,
            out_dir=tmp_path / "private",
            name="kit.pdf",
            created=CREATED,
            chromium=fake_browser_path(boom),
        )
    assert any("work directory" in note for note in caught.value.__notes__)


# --- 8: the rendered metric rows match the resolved values ---


def _run_with_html_edit(tmp_path: Path, old: str, new: str) -> None:
    config, site, gated = build_instance(tmp_path)

    def renderer(html: str, work: Path) -> bytes:
        assert old in html
        return fake_renderer(html.replace(old, new), work)

    build_kit_pdf(
        config,
        gated_dir=gated,
        site_dir=site,
        out_dir=tmp_path / "private",
        name="kit.pdf",
        created=CREATED,
        chromium=fake_browser_path(renderer),
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (">1,200<", ">9,999<"),  # a changed number
        ("2027-03-05", "2027-03-06"),  # a changed date
        ("to 4,600<", "to 4,601<"),  # a changed total
        (">YouTube<", ">Twitch<"),  # a changed platform on that row
    ],
)
def test_a_metric_row_that_differs_from_the_resolved_values_fails(
    tmp_path: Path, old: str, new: str
) -> None:
    with pytest.raises(PdfError, match="metric|total"):
        _run_with_html_edit(tmp_path, old, new)


def test_a_changed_range_line_fails_the_guard(tmp_path: Path) -> None:
    with pytest.raises(PdfError, match="audience range"):
        _run_with_html_edit(
            tmp_path,
            "between 3,400 and 4,600, depending",
            "between 3,400 and 4,601, depending",
        )


def test_a_page_missing_the_range_line_fails_the_guard(tmp_path: Path) -> None:
    config, site, gated = build_instance(tmp_path)

    def renderer(html: str, work: Path) -> bytes:
        line = re.search(r'<p class="kit-range">.*?</p>', html, re.S)
        assert line
        return fake_renderer(html.replace(line.group(0), ""), work)

    with pytest.raises(PdfError, match="audience range"):
        build_kit_pdf(
            config,
            gated_dir=gated,
            site_dir=site,
            out_dir=tmp_path / "private",
            name="kit.pdf",
            created=CREATED,
            chromium=fake_browser_path(renderer),
        )


def test_the_range_sentence_cannot_stand_in_for_the_total_cell(
    tmp_path: Path,
) -> None:
    # the total is printed in the range sentence too; changing only the cell
    # beside its date line must still fail
    with pytest.raises(PdfError, match="total"):
        _run_with_html_edit(tmp_path, "to 4,600</strong>", "to 4,601</strong>")


def test_counts_metrics_are_checked_against_the_numbers_file(tmp_path: Path) -> None:
    doc = kit_doc()
    doc["metrics"] = [{"platform": "twitch", "label": "Followers", "source": "counts"}]
    config = make_config(doc)
    stamp = datetime(2027, 3, 9, 12, 0, tzinfo=UTC)
    numbers = Numbers(entries={"twitch": NumbersEntry(count=777, as_of=stamp)})
    _, site, gated = build_instance(tmp_path, config, numbers)

    def run(renderer_edit: tuple[str, str] | None, out: str) -> None:
        def renderer(html: str, work: Path) -> bytes:
            if renderer_edit:
                html = html.replace(*renderer_edit)
            return fake_renderer(html, work)

        build_kit_pdf(
            config,
            gated_dir=gated,
            site_dir=site,
            out_dir=tmp_path / out,
            name="kit.pdf",
            created=CREATED,
            chromium=fake_browser_path(renderer),
            numbers=numbers,
        )

    run(None, "ok")
    with pytest.raises(PdfError, match="metric|total"):
        run((">777<", ">778<"), "bad")


@pytest.mark.parametrize(
    ("gone", "name"),
    [
        (
            "People who follow on more than one platform are counted more than once.",
            "overlap sentence",
        ),
        ("Largest single audience: 3,400 (YouTube).", "largest single audience"),
        ("Unique people are somewhere between 3,400 and 4,600.", "summary bounds"),
        ("inactive and automated accounts", "summary caveat"),
    ],
)
def test_a_pdf_page_that_lost_an_audience_summary_sentence_fails(
    tmp_path: Path, gone: str, name: str
) -> None:
    with pytest.raises(PdfError, match=name):
        _run_with_html_edit(tmp_path, gone, "")


def _summary_config() -> SiteConfig:
    doc = kit_doc()
    doc["metrics"] = [
        *doc["metrics"],
        {
            "platform": "discord",
            "label": "Members",
            "value": 800,
            "as_of": "2027-03-02",
        },
    ]
    doc["audience_summary"] = {
        "show_estimate": True,
        "poll": {"respondents": 200, "as_of": "2027-03-01", "avg_other_platforms": 0.1},
    }
    return make_config(doc)


def _run_summary_edit(tmp_path: Path, old: str, new: str) -> None:
    config, site, gated = build_instance(tmp_path, _summary_config())

    def renderer(html: str, work: Path) -> bytes:
        assert old in html
        return fake_renderer(html.replace(old, new), work)

    build_kit_pdf(
        config,
        gated_dir=gated,
        site_dir=site,
        out_dir=tmp_path / "private",
        name="kit.pdf",
        created=CREATED,
        chromium=fake_browser_path(renderer),
    )


def test_the_summary_fixture_passes_unedited(tmp_path: Path) -> None:
    _run_summary_edit(tmp_path, "Community members:", "Community members:")


@pytest.mark.parametrize(
    ("gone", "name"),
    [
        ("Chat members, not followers", "community"),
        ("Estimate: the sum of follows divided by one plus", "estimate"),
    ],
)
def test_a_pdf_page_that_lost_the_community_note_or_estimate_method_fails(
    tmp_path: Path, gone: str, name: str
) -> None:
    with pytest.raises(PdfError, match=name):
        _run_summary_edit(tmp_path, gone, "")


def test_scrub_pdf_normalizes_trailer_id_and_preserves_xref() -> None:
    from kitpdfharness import make_pdf
    from reach_around.kit.pdf import _xref_offsets, scrub_pdf
    from reach_around.kit.pdftext import extract_pages

    base = make_pdf([["Visible text line"]])
    id_a = b"A1B2C3D4E5F60718293A4B5C6D7E8F90"
    id_b = b"1029384756AABBCCDDEEFF0011223344"
    with_id_1 = base.replace(
        b"/Info 1 0 R>>",
        b"/Info 1 0 R\n/ID [<" + id_a + b"><" + id_b + b">]>>",
        1,
    )
    with_id_2 = base.replace(
        b"/Info 1 0 R>>",
        b"/Info 1 0 R\n/ID [<" + id_b + b"><" + id_a + b">]>>",
        1,
    )
    assert with_id_1 != with_id_2

    scrubbed_1 = scrub_pdf(with_id_1, title="Kit", created=CREATED)
    scrubbed_2 = scrub_pdf(with_id_2, title="Kit", created=CREATED)

    assert id_a not in scrubbed_1
    assert id_b not in scrubbed_1
    assert scrubbed_1 == scrubbed_2
    assert len(scrubbed_1) == len(with_id_1)
    assert _xref_offsets(scrubbed_1) == _xref_offsets(with_id_1)
    assert "Visible text line" in " ".join(extract_pages(scrubbed_1)[0].split())


def test_scrub_pdf_strips_literal_trailer_id_and_preserves_xref() -> None:
    from kitpdfharness import make_pdf
    from reach_around.kit.pdf import _xref_offsets, scrub_pdf
    from reach_around.kit.pdftext import extract_pages

    base = make_pdf([["Visible text line"]])
    with_lit_id = base.replace(
        b"/Info 1 0 R>>",
        b"/Info 1 0 R\n/ID [(secret-id-one)(secret-id-two)]>>",
        1,
    )
    scrubbed = scrub_pdf(with_lit_id, title="Kit", created=CREATED)
    assert b"secret-id-one" not in scrubbed
    assert b"secret-id-two" not in scrubbed
    assert b"/ID" not in scrubbed
    assert len(scrubbed) == len(with_lit_id)
    assert _xref_offsets(scrubbed) == _xref_offsets(with_lit_id)
    assert "Visible text line" in " ".join(extract_pages(scrubbed)[0].split())


@pytest.mark.parametrize(
    ("trailer_extra", "match"),
    [
        (
            b"/ID [<AABB><CCDD>]\n/ID [<1122><3344>]",
            "duplicate /ID",
        ),
        (
            b"/ID 9 0 R",
            "not in a supported form",
        ),
    ],
)
def test_scrub_pdf_rejects_duplicate_or_unsupported_trailer_id(
    trailer_extra: bytes, match: str
) -> None:
    from kitpdfharness import make_pdf
    from reach_around.kit.pdf import scrub_pdf

    base = make_pdf([["Visible text line"]])
    bad = base.replace(b"/Info 1 0 R>>", b"/Info 1 0 R\n" + trailer_extra + b">>", 1)
    with pytest.raises(PdfError, match=match):
        scrub_pdf(bad, title="Kit", created=CREATED)


def test_scrub_pdf_rejects_hex_escaped_pdf_names() -> None:
    from kitpdfharness import make_pdf
    from reach_around.kit.pdf import scrub_pdf

    base = make_pdf([["Visible text line"]])
    obfuscated = base.replace(b"/Info 1 0 R>>", b"/Info 1 0 R\n/Metada#74a 1 0 R>>", 1)
    with pytest.raises(PdfError, match="hex-escaped"):
        scrub_pdf(obfuscated, title="Kit", created=CREATED)


def test_scrub_pdf_rejects_hex_escaped_name_after_literal_stream_string() -> None:
    from kitpdfharness import make_pdf
    from reach_around.kit.pdf import scrub_pdf

    base = make_pdf([["Visible text line"]])
    extra = b"\n/Note (stream endstream endobj)\n/Metada#74a 9 0 R"
    target = b"/Type /Catalog\n/Pages 2 0 R"
    insert_at = base.index(target) + len(target)
    mutated = base[:insert_at] + extra + base[insert_at:]
    xref_pos = mutated.index(b"xref\n")
    head, tail = mutated[:xref_pos], mutated[xref_pos:]
    fixed_rows = []
    for line in tail.splitlines(keepends=True):
        if len(line) == 20 and line.endswith(b" n \n"):
            off = int(line[:10])
            if off > insert_at:
                line = f"{off + len(extra):010d}".encode() + line[10:]
        fixed_rows.append(line)
    old_xref = base.index(b"xref\n")
    rebuilt = (head + b"".join(fixed_rows)).replace(
        f"startxref\n{old_xref}\n".encode(),
        f"startxref\n{xref_pos}\n".encode(),
        1,
    )
    with pytest.raises(PdfError, match="hex-escaped"):
        scrub_pdf(rebuilt, title="Kit", created=CREATED)


def test_scrub_pdf_skips_comment_and_literal_before_real_trailer_id() -> None:
    from kitpdfharness import make_pdf
    from reach_around.kit.pdf import _xref_offsets, scrub_pdf
    from reach_around.kit.pdftext import extract_pages

    base = make_pdf([["Visible text line"]])
    id_a = b"A1B2C3D4E5F60718293A4B5C6D7E8F90"
    id_b = b"1029384756AABBCCDDEEFF0011223344"
    with_comment_trailer = base.replace(
        b"trailer\n<<",
        b"% trailer <</Size 1>>\ntrailer\n<</Note (text >> /ID [1 2])\n",
        1,
    ).replace(
        b"/Info 1 0 R>>",
        b"/Info 1 0 R\n/ID [<" + id_a + b"><" + id_b + b">]>>",
        1,
    )
    scrubbed = scrub_pdf(with_comment_trailer, title="Kit", created=CREATED)
    assert id_a not in scrubbed
    assert id_b not in scrubbed
    assert len(scrubbed) == len(with_comment_trailer)
    assert _xref_offsets(scrubbed) == _xref_offsets(with_comment_trailer)
    assert "Visible text line" in " ".join(extract_pages(scrubbed)[0].split())


@pytest.mark.parametrize("name", [b"/Foo;#74", b"/A$B#74", b"/#74"])
def test_scrub_pdf_rejects_hex_escaped_name_with_any_valid_prefix(name: bytes) -> None:
    from kitpdfharness import make_pdf
    from reach_around.kit.pdf import scrub_pdf

    base = make_pdf([["Visible text line"]])
    mutated = base.replace(b"/Info 1 0 R>>", b"/Info 1 0 R\n" + name + b" 1 0 R>>", 1)
    with pytest.raises(PdfError, match="hex-escaped"):
        scrub_pdf(mutated, title="Kit", created=CREATED)


def test_scrub_pdf_strips_literal_trailer_id_with_brackets_and_escapes() -> None:
    from kitpdfharness import make_pdf
    from reach_around.kit.pdf import _xref_offsets, scrub_pdf
    from reach_around.kit.pdftext import extract_pages

    base = make_pdf([["Visible text line"]])
    with_lit_id = base.replace(
        b"/Info 1 0 R>>",
        b"/Info 1 0 R\n/ID [(foo]bar)(sec\\(ond\\))]>>",
        1,
    )
    scrubbed = scrub_pdf(with_lit_id, title="Kit", created=CREATED)
    assert b"foo]bar" not in scrubbed
    assert b"ond" not in scrubbed
    assert b"/ID" not in scrubbed
    assert len(scrubbed) == len(with_lit_id)
    assert _xref_offsets(scrubbed) == _xref_offsets(with_lit_id)
    assert "Visible text line" in " ".join(extract_pages(scrubbed)[0].split())


@pytest.mark.parametrize(
    "payload",
    [
        b"[(one)(two)(three)]",
        b"[" + b"()" * 200_000 + b"]",
    ],
)
def test_parse_id_array_rejects_more_than_two_items_early(payload: bytes) -> None:
    from reach_around.kit.pdf import _parse_id_array

    with pytest.raises(PdfError, match="not in a supported form"):
        _parse_id_array(payload, 0, len(payload))


def test_scrub_pdf_rejects_trailer_id_array_with_three_items() -> None:
    from kitpdfharness import make_pdf
    from reach_around.kit.pdf import scrub_pdf

    base = make_pdf([["Visible text line"]])
    bad = base.replace(
        b"/Info 1 0 R>>",
        b"/Info 1 0 R\n/ID [(one)(two)(three)]>>",
        1,
    )
    with pytest.raises(PdfError, match="not in a supported form"):
        scrub_pdf(bad, title="Kit", created=CREATED)
