# SPDX-License-Identifier: Apache-2.0
"""Pull the text out of the PDF this tool writes, with no dependency.

The leak check needs the words a reader would see, not the bytes of the file
(fonts are subset and text is stored as glyph numbers). This reads the shape the
Chromium print path writes: a classic cross-reference table, Flate streams, Type0
fonts with a ``ToUnicode`` map, and text shown with ``Tj`` and ``TJ``. It is not a
general PDF reader. Anything it does not understand is an error, never an empty
result, so the check cannot pass because the extractor was blind:

* a form XObject (nested content) is refused, since its text would be missed;
* a page with text operators but no usable ``ToUnicode`` map is refused;
* a document with no pages, or with no text at all, is refused.

Limits: 20,000 objects, 16 MiB per decompressed stream, 64 MiB in total, 300
pages. Text drawn as an image is out of reach of any text search.
"""

from __future__ import annotations

import re
import zlib
from collections.abc import Iterator

MAX_OBJECTS = 20_000
MAX_STREAM_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_PAGE_COUNT = 300
MAX_DEPTH = 16
MAX_CMAP_MAPPINGS = 65_536
MAX_STACK_OPERANDS = 1024
MAX_ARRAY_ITEMS = 65_536


class PdfTextError(ValueError):
    """The PDF could not be read well enough to search its text."""


_REF = re.compile(rb"(\d{1,7}) \d{1,5} R")
_LENGTH = re.compile(rb"/Length\s+(\d+)(?!\s+\d+\s+R)")
_TRAILER_TAIL = re.compile(rb"startxref[ \t]*\r?\n(\d+)[ \t]*\r?\n%%EOF[ \t]*\r?\n?\Z")
_TRAILER_KW = re.compile(rb"[ \t\r\n]*trailer[ \t\r\n]*")
_OBJ_HEADER = re.compile(rb"(\d{1,7}) (\d{1,5}) obj(?=$|[\s<\[/(])")
_XREF_HEAD = re.compile(rb"xref[ \t]*\r?\n")
_XREF_SUB = re.compile(rb"(\d+) (\d+)[ \t]*\r?\n")
_XREF_ROW = re.compile(rb"(\d{10}) (\d{5}) ([nf])(?: \r\n| \n| \r|\r\n)")
_EOF_LINE = re.compile(rb"(?:^|[\r\n])%%EOF(?:[ \t]*[\r\n]|$)")
_STARTXREF_LINE = re.compile(rb"(?:^|[\r\n])startxref[ \t]*[\r\n]")


class _Object:
    __slots__ = ("body", "stream")

    def __init__(self, body: bytes, stream: bytes | None) -> None:
        self.body = body
        self.stream = stream


def _parse_xref(data: bytes) -> tuple[dict[int, tuple[int, int]], int, bytes]:
    tail = _TRAILER_TAIL.search(data)
    if tail is None:
        raise PdfTextError("the PDF has no valid startxref and %%EOF trailer")
    xref_offset = int(tail.group(1))
    if xref_offset <= 0 or xref_offset >= tail.start():
        raise PdfTextError("the PDF startxref offset is out of range")
    if (
        _EOF_LINE.search(data, 0, xref_offset) is not None
        or _STARTXREF_LINE.search(data, 0, xref_offset) is not None
    ):
        raise PdfTextError("the PDF has incremental revisions or multiple trailers")
    head = _XREF_HEAD.match(data, xref_offset)
    if head is None:
        raise PdfTextError("the PDF uses a cross-reference form that is not supported")
    offsets: dict[int, tuple[int, int]] = {}
    pos = head.end()
    seen_sub = False
    while True:
        sub = _XREF_SUB.match(data, pos)
        if sub is None:
            break
        seen_sub = True
        first, count = int(sub.group(1)), int(sub.group(2))
        if count > MAX_OBJECTS or len(offsets) + count > MAX_OBJECTS:
            raise PdfTextError("the PDF has too many objects")
        pos = sub.end()
        for index in range(count):
            entry = _XREF_ROW.match(data, pos, pos + 21)
            if entry is None:
                raise PdfTextError("the PDF cross-reference table is not readable")
            if entry.group(3) == b"n":
                obj_num = first + index
                obj_off = int(entry.group(1))
                obj_gen = int(entry.group(2))
                if obj_off <= 0 or obj_off >= xref_offset:
                    raise PdfTextError("a cross-reference offset is out of range")
                if obj_num in offsets:
                    raise PdfTextError(
                        "duplicate object number in cross-reference table"
                    )
                offsets[obj_num] = (obj_off, obj_gen)
            pos = entry.end()
    if not seen_sub:
        raise PdfTextError("the PDF cross-reference table is empty")
    pos = _skip_ws_and_comments(data, pos, tail.start())
    trailer_kw = _TRAILER_KW.match(data, pos, tail.start())
    if trailer_kw is None:
        raise PdfTextError("the PDF has no trailer dictionary after xref")
    dict_start = _skip_ws_and_comments(data, trailer_kw.end(), tail.start())
    trailer_dict = _balanced(data, dict_start, tail.start())
    if not trailer_dict or data[dict_start : dict_start + 2] != b"<<":
        raise PdfTextError("the PDF trailer dictionary is malformed")
    after_dict = data[dict_start + len(trailer_dict) : tail.start()]
    if after_dict.strip():
        raise PdfTextError("unexpected bytes between PDF trailer and startxref")
    if (
        _entry(trailer_dict, b"Prev") is not None
        or _entry(trailer_dict, b"XRefStm") is not None
    ):
        raise PdfTextError("incremental PDF updates are not supported")
    return offsets, xref_offset, trailer_dict


def _parse_objects(
    data: bytes, offsets: dict[int, tuple[int, int]], xref_offset: int
) -> dict[int, _Object]:
    ordered = sorted(
        ((offset, number, gen) for number, (offset, gen) in offsets.items()),
        key=lambda item: item[0],
    )
    objects: dict[int, _Object] = {}
    for index, (offset, number, gen) in enumerate(ordered):
        limit = ordered[index + 1][0] if index + 1 < len(ordered) else xref_offset
        if limit <= offset:
            raise PdfTextError("overlapping object offsets in cross-reference table")
        header = _OBJ_HEADER.match(data, offset, min(offset + 32, limit))
        if (
            header is None
            or int(header.group(1)) != number
            or int(header.group(2)) != gen
        ):
            raise PdfTextError(
                "cross-reference offset does not point to the expected object"
            )
        start = header.end()
        end_obj = data.find(b"endobj", start, limit)
        stream_kw = data.find(b"stream", start, limit)
        if stream_kw != -1 and (end_obj == -1 or stream_kw < end_obj):
            body = data[start:stream_kw]
            first = stream_kw + len(b"stream")
            if data[first : first + 2] == b"\r\n":
                first += 2
            elif data[first : first + 1] == b"\n":
                first += 1
            length = _LENGTH.search(body)
            if length is not None and first + int(length.group(1)) <= limit:
                stop = first + int(length.group(1))
            else:
                stop = data.find(b"endstream", first, limit)
                if stop == -1:
                    raise PdfTextError("a stream has no end")
            tail_end = data.find(b"endstream", stop, limit)
            if tail_end == -1:
                raise PdfTextError("a stream has no end")
            if tail_end - stop > 64 or data[stop:tail_end].strip():
                raise PdfTextError(
                    "unexpected bytes between stream length and endstream"
                )
            if data.find(b"endobj", tail_end + len(b"endstream"), limit) == -1:
                raise PdfTextError("an object has no end")
            objects[number] = _Object(body, data[first:stop])
        else:
            if end_obj == -1:
                raise PdfTextError("an object has no end")
            objects[number] = _Object(data[start:end_obj], None)
    return objects


class _Budget:
    def __init__(self) -> None:
        self.total = 0

    def inflate(self, raw: bytes, body: bytes) -> bytes:
        if b"/FlateDecode" not in body:
            if re.search(rb"/Filter", body):
                raise PdfTextError("a stream uses an unsupported filter")
            data = raw
        else:
            inflater = zlib.decompressobj()
            try:
                data = inflater.decompress(raw, MAX_STREAM_BYTES + 1)
            except zlib.error as exc:
                raise PdfTextError("a stream could not be decompressed") from exc
            if len(data) > MAX_STREAM_BYTES or inflater.unconsumed_tail:
                raise PdfTextError("a stream is larger than the limit")
            if not inflater.eof:
                raise PdfTextError("a stream is truncated: it is not complete")
            if inflater.unused_data:
                raise PdfTextError("a stream has trailing bytes after its end")
        self.total += len(data)
        if self.total > MAX_TOTAL_BYTES:
            raise PdfTextError("the PDF is larger than the limit when unpacked")
        return data


def _skip_ws_and_comments(data: bytes, i: int, limit: int) -> int:
    while i < limit:
        ch = data[i]
        if ch in _CONTENT_WS:
            i += 1
        elif ch == 37:  # '%' comment
            nl = data.find(b"\n", i + 1, limit)
            cr = data.find(b"\r", i + 1, limit)
            ends = [p for p in (nl, cr) if p != -1]
            i = min(ends) + 1 if ends else limit
        else:
            break
    return i


def _skip_literal(data: bytes, i: int, limit: int) -> int:
    depth = 1
    i += 1
    while i < limit and depth > 0:
        cur = data[i]
        if cur == 92:  # '\\' escape
            i += 2
        elif cur == 40:
            depth += 1
            i += 1
        elif cur == 41:
            depth -= 1
            i += 1
        else:
            i += 1
    if depth != 0:
        raise PdfTextError("unterminated literal string")
    return i


def _skip_hex(data: bytes, i: int, limit: int) -> int:
    end = data.find(b">", i + 1, limit)
    if end == -1:
        raise PdfTextError("unterminated hex string")
    return end + 1


def _balanced(body: bytes, start: int, end: int | None = None) -> bytes:
    """The ``<< ... >>`` dictionary that begins at or after ``start``, skipping
    comments, literal strings, and hex strings."""
    limit = len(body) if end is None else end
    i = start
    begin = -1
    while i < limit:
        i = _skip_ws_and_comments(body, i, limit)
        if i >= limit:
            break
        ch = body[i]
        if ch == 60:
            if i + 1 < limit and body[i + 1] == 60:
                begin = i
                break
            i = _skip_hex(body, i, limit)
        elif ch == 40:
            i = _skip_literal(body, i, limit)
        else:
            i += 1
    if begin == -1:
        return b""
    depth = 1
    i = begin + 2
    while i < limit and depth > 0:
        i = _skip_ws_and_comments(body, i, limit)
        if i >= limit:
            break
        ch = body[i]
        if ch == 40:
            i = _skip_literal(body, i, limit)
        elif ch == 60:
            if i + 1 < limit and body[i + 1] == 60:
                depth += 1
                i += 2
            else:
                i = _skip_hex(body, i, limit)
        elif ch == 62:
            if i + 1 < limit and body[i + 1] == 62:
                depth -= 1
                i += 2
            else:
                i += 1
        else:
            i += 1
    if depth != 0:
        raise PdfTextError("an unterminated dictionary")
    return body[begin:i]


def _skip_value(body: bytes, i: int, limit: int) -> int:
    """Skip one PDF dictionary value starting at ``i``."""
    if i >= limit:
        return i
    ch = body[i]
    if ch == 40:  # '('
        return _skip_literal(body, i, limit)
    if ch == 60:  # '<' or '<<'
        if i + 1 < limit and body[i + 1] == 60:
            nested = _balanced(body, i, limit)
            return i + len(nested)
        return _skip_hex(body, i, limit)
    if ch == 91:  # '[' array
        depth = 1
        i += 1
        while i < limit and depth > 0:
            i = _skip_ws_and_comments(body, i, limit)
            if i >= limit:
                break
            c = body[i]
            if c == 40:
                i = _skip_literal(body, i, limit)
            elif c == 60:
                if i + 1 < limit and body[i + 1] == 60:
                    i += 2
                else:
                    i = _skip_hex(body, i, limit)
            elif c == 91:
                depth += 1
                i += 1
            elif c == 93:
                depth -= 1
                i += 1
            else:
                i += 1
        if depth != 0:
            raise PdfTextError("an unterminated array")
        return i
    if ch == 47:  # '/' Name
        i += 1
        while i < limit and body[i] not in _CONTENT_DELIM:
            i += 1
        return i
    tok_start = i
    while i < limit and body[i] not in _CONTENT_DELIM:
        i += 1
    if i == tok_start:
        return i + 1
    tok = body[tok_start:i]
    if tok.isdigit():
        gen_start = _skip_ws_and_comments(body, i, limit)
        gen_end = gen_start
        while gen_end < limit and body[gen_end] not in _CONTENT_DELIM:
            gen_end += 1
        if gen_end > gen_start and body[gen_start:gen_end].isdigit():
            r_start = _skip_ws_and_comments(body, gen_end, limit)
            r_end = r_start
            while r_end < limit and body[r_end] not in _CONTENT_DELIM:
                r_end += 1
            if body[r_start:r_end] == b"R":
                return r_end
    return i


def _entry(body: bytes, key: bytes) -> bytes | None:
    """Return the bytes starting at the value of top-level dictionary entry
    ``/key``, parsing dictionary entries as PDF syntax tokens."""
    limit = len(body)
    i = _skip_ws_and_comments(body, 0, limit)
    if i + 1 >= limit or body[i : i + 2] != b"<<":
        return None
    i += 2
    while i < limit:
        i = _skip_ws_and_comments(body, i, limit)
        if i >= limit or body[i : i + 2] == b">>":
            return None
        if body[i] != 47:  # '/'
            raise PdfTextError("malformed dictionary entry")
        name_start = i + 1
        i += 1
        while i < limit and body[i] not in _CONTENT_DELIM:
            i += 1
        name = body[name_start:i]
        val_start = _skip_ws_and_comments(body, i, limit)
        if name == key:
            return body[val_start:]
        i = _skip_value(body, val_start, limit)
    return None


def _ref_after(body: bytes, key: bytes) -> int | None:
    tail = _entry(body, key)
    if tail is None:
        return None
    ref = _REF.match(tail)
    return None if ref is None else int(ref.group(1))


def _refs_in_array(tail: bytes) -> list[int]:
    start = tail.find(b"[")
    end = tail.find(b"]", start)
    if start == -1 or end == -1:
        return []
    return [int(m.group(1)) for m in _REF.finditer(tail[start:end])]


def _hex_text(hexdigits: bytes) -> str:
    raw = bytes.fromhex(re.sub(rb"\s", b"", hexdigits).decode("ascii"))
    return raw.decode("utf-16-be", errors="replace")


class _CMap:
    def __init__(self, text: str, *, max_mappings: int = MAX_CMAP_MAPPINGS) -> None:
        self.single: dict[int, str] = {}
        self.width = 2
        self.mapping_count = 0
        space = re.search(r"begincodespacerange\s*<([0-9A-Fa-f]+)>", text, flags=re.S)
        if space is not None:
            self.width = max(1, len(space.group(1)) // 2)
        for block in re.findall(r"beginbfchar(.*?)endbfchar", text, flags=re.S):
            for src, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]*)>", block):
                self.mapping_count += 1
                if self.mapping_count > max_mappings:
                    raise PdfTextError("ToUnicode map exceeds mapping limit")
                self.single[int(src, 16)] = _hex_text(dst.encode())
        for block in re.findall(r"beginbfrange(.*?)endbfrange", text, flags=re.S):
            for lo, hi, rest in re.findall(
                r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]*>|\[[^\]]*\])",
                block,
            ):
                first, last = int(lo, 16), int(hi, 16)
                if last < first:
                    raise PdfTextError("ToUnicode bfrange has inverted bounds")
                span = last - first + 1
                if span > max_mappings - self.mapping_count:
                    raise PdfTextError("ToUnicode map exceeds mapping limit")
                if rest.startswith("["):
                    items = re.findall(r"<([0-9A-Fa-f]*)>", rest)
                    if len(items) > max_mappings - self.mapping_count:
                        raise PdfTextError("ToUnicode map exceeds mapping limit")
                    self.mapping_count += len(items)
                    for offset, item in enumerate(items):
                        self.single[first + offset] = _hex_text(item.encode())
                else:
                    self.mapping_count += span
                    base = _hex_text(rest[1:-1].encode())
                    if base and ord(base[-1]) + span - 1 > 0x10FFFF:
                        raise PdfTextError("ToUnicode bfrange codepoint out of range")
                    for offset in range(span):
                        self.single[first + offset] = (
                            base[:-1] + chr(ord(base[-1]) + offset) if base else ""
                        )

    def decode(self, raw: bytes) -> str:
        if len(raw) % self.width:
            raise PdfTextError("text has an incomplete character code")
        out: list[str] = []
        for i in range(0, len(raw), self.width):
            code = int.from_bytes(raw[i : i + self.width])
            if code not in self.single:
                raise PdfTextError("text has an unmapped character code")
            out.append(self.single[code])
        return "".join(out)


_CONTENT_WS = frozenset(b" \t\r\n\f\x00")
_CONTENT_DELIM = _CONTENT_WS | frozenset(b"/()<>[]{}%")
_NUM_TOKEN = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)")


def _scan_content_tokens(content: bytes) -> Iterator[tuple[str, bytes]]:
    """Linear-time streaming PDF content stream tokenizer with balanced nested
    parentheses for literal strings (PDF 7.3.4.2)."""
    i = 0
    n = len(content)
    while i < n:
        ch = content[i]
        if ch in _CONTENT_WS:
            i += 1
            continue
        if ch == 37:  # '%' comment
            nl = content.find(b"\n", i + 1)
            cr = content.find(b"\r", i + 1)
            ends = [p for p in (nl, cr) if p != -1]
            i = min(ends) + 1 if ends else n
            continue
        if ch == 40:  # '(' balanced literal string
            start = i
            depth = 1
            i += 1
            while i < n and depth > 0:
                cur = content[i]
                if cur == 92:  # '\\' escape
                    i += 2
                elif cur == 40:
                    depth += 1
                    i += 1
                elif cur == 41:
                    depth -= 1
                    i += 1
                else:
                    i += 1
            if depth != 0:
                raise PdfTextError("unterminated literal string in content stream")
            yield ("lit", content[start:i])
            continue
        if ch == 60:  # '<'
            if i + 1 < n and content[i + 1] == 60:
                i += 2
                continue
            end = content.find(b">", i + 1)
            if end == -1:
                raise PdfTextError("unterminated hex string in content stream")
            yield ("hex", content[i + 1 : end])
            i = end + 1
            continue
        if ch == 62:  # '>'
            i += 2 if (i + 1 < n and content[i + 1] == 62) else 1
            continue
        if ch == 91:  # '['
            yield ("open", b"[")
            i += 1
            continue
        if ch == 93:  # ']'
            yield ("close", b"]")
            i += 1
            continue
        if ch == 47:  # '/' Name
            start = i + 1
            i += 1
            while i < n and content[i] not in _CONTENT_DELIM:
                i += 1
            yield ("name", content[start:i])
            continue
        if ch == 41:  # ')' unmatched
            raise PdfTextError("unmatched closing parenthesis in content stream")
        if ch in (123, 125):
            i += 1
            continue
        start = i
        while i < n and content[i] not in _CONTENT_DELIM:
            i += 1
        if i == start:
            i += 1
            continue
        tok = content[start:i]
        if _NUM_TOKEN.fullmatch(tok) is not None:
            yield ("num", tok)
        else:
            yield ("op", tok)


_SIMPLE_ESCAPES = {
    ord("n"): 10,
    ord("r"): 13,
    ord("t"): 9,
    ord("b"): 8,
    ord("f"): 12,
}


def _literal(raw: bytes) -> bytes:
    """Decode a PDF literal string token (PDF 7.3.4.2) in linear time."""
    out = bytearray()
    i = 1
    end = len(raw) - 1
    while i < end:
        ch = raw[i]
        if ch == 92 and i + 1 < end:  # '\\'
            nxt = raw[i + 1]
            if nxt in _SIMPLE_ESCAPES:
                out.append(_SIMPLE_ESCAPES[nxt])
                i += 2
            elif nxt == 13:  # '\r' line continuation (optional '\n')
                i += 3 if (i + 2 < end and raw[i + 2] == 10) else 2
            elif nxt == 10:  # '\n' line continuation
                i += 2
            elif 48 <= nxt <= 55:  # octal '0'-'7', 1 to 3 digits
                val = 0
                count = 0
                while count < 3 and i + 1 + count < end:
                    digit = raw[i + 1 + count]
                    if not (48 <= digit <= 55):
                        break
                    val = (val << 3) | (digit - 48)
                    count += 1
                out.append(val & 0xFF)
                i += 1 + count
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(ch)
            i += 1
    return bytes(out)


def _show(operand: tuple[str, bytes], cmap: _CMap | None) -> str:
    kind, raw = operand
    data = bytes.fromhex(re.sub(rb"\s", b"", raw).decode()) if kind == "hex" else raw
    if cmap is None:
        raise PdfTextError("text uses a font with no ToUnicode map")
    return cmap.decode(data)


Operand = tuple[str, bytes]


def _page_text(content: bytes, fonts: dict[bytes, _CMap | None]) -> str:
    out: list[str] = []
    current: _CMap | None = None
    stack: list[Operand | list[Operand]] = []
    array: list[Operand] | None = None
    for kind, tok in _scan_content_tokens(content):
        if kind == "name":
            if len(stack) >= MAX_STACK_OPERANDS:
                raise PdfTextError("content stream operand stack exceeds limit")
            stack.append(("name", tok))
        elif kind in ("hex", "lit"):
            raw = tok if kind == "hex" else _literal(tok)
            if array is not None:
                if len(array) >= MAX_ARRAY_ITEMS:
                    raise PdfTextError("content stream array exceeds limit")
                array.append((kind, raw))
            else:
                if len(stack) >= MAX_STACK_OPERANDS:
                    raise PdfTextError("content stream operand stack exceeds limit")
                stack.append((kind, raw))
        elif kind == "open":
            if array is not None:
                raise PdfTextError("nested arrays in content stream are not supported")
            array = []
        elif kind == "close":
            if array is None:
                raise PdfTextError("unmatched closing bracket in content stream")
            if len(stack) >= MAX_STACK_OPERANDS:
                raise PdfTextError("content stream operand stack exceeds limit")
            stack.append(array)
            array = None
        elif kind == "num":
            if array is None:
                if len(stack) >= MAX_STACK_OPERANDS:
                    raise PdfTextError("content stream operand stack exceeds limit")
                stack.append(("num", tok))
        elif kind == "op":
            if array is not None:
                raise PdfTextError("unterminated array in content stream")
            op = tok
            top = stack[-1] if stack else None
            if op == b"Tf" and len(stack) >= 2:
                name = stack[-2]
                if not isinstance(name, tuple) or name[0] != "name":
                    raise PdfTextError("a font is selected in a way not understood")
                if name[1] not in fonts:
                    raise PdfTextError("text uses a font the extractor cannot map")
                current = fonts[name[1]]
            elif op in (b"Tj", b"'", b'"') and isinstance(top, tuple):
                if top[0] in ("hex", "lit"):
                    out.append(_show(top, current))
            elif op == b"TJ" and isinstance(top, list):
                out.append("".join(_show(item, current) for item in top))
            elif op in (b"Td", b"TD") and len(stack) >= 2:
                ty = stack[-1]
                if isinstance(ty, tuple) and ty[0] == "num" and float(ty[1]) != 0.0:
                    out.append("\n")
            elif op in (b"T*", b"ET"):
                out.append("\n")
            stack.clear()
    if array is not None:
        raise PdfTextError("unterminated array in content stream")
    return "".join(out)


def extract_pages(data: bytes) -> list[str]:
    """The text of each page, in order. Raises ``PdfTextError`` rather than
    returning less than the whole document."""
    if not data.startswith(b"%PDF-"):
        raise PdfTextError("not a PDF")
    offsets, xref_offset, trailer_dict = _parse_xref(data)
    objects = _parse_objects(data, offsets, xref_offset)
    budget = _Budget()
    for obj in objects.values():
        if re.search(rb"/Subtype\s*/Form\b", obj.body):
            raise PdfTextError(
                "the PDF has a form XObject; its text would not be searched"
            )
    root_ref = _ref_after(trailer_dict, b"Root")
    if root_ref is None or root_ref not in objects:
        raise PdfTextError("the PDF has no document catalog")
    pages_ref = _ref_after(objects[root_ref].body, b"Pages")
    if pages_ref is None:
        raise PdfTextError("the document catalog has no page tree")
    leaves: list[int] = []

    def walk(number: int, depth: int) -> None:
        if depth > MAX_DEPTH or number not in objects:
            raise PdfTextError("the page tree is not readable")
        body = objects[number].body
        if re.search(rb"/Type\s*/Pages\b", body):
            for kid in _refs_in_array(_entry(body, b"Kids") or b""):
                walk(kid, depth + 1)
        else:
            leaves.append(number)
        if len(leaves) > MAX_PAGE_COUNT:
            raise PdfTextError("the PDF has too many pages")

    walk(pages_ref, 0)
    if not leaves:
        raise PdfTextError("the PDF has no pages")

    cmaps: dict[int, _CMap | None] = {}
    remaining_mappings = MAX_CMAP_MAPPINGS

    def font_map(number: int) -> _CMap | None:
        nonlocal remaining_mappings
        if number not in cmaps:
            body = objects[number].body if number in objects else b""
            ref = _ref_after(body, b"ToUnicode")
            cmap_obj = objects.get(ref) if ref is not None else None
            if cmap_obj is None or cmap_obj.stream is None:
                cmaps[number] = None
            else:
                text = budget.inflate(cmap_obj.stream, cmap_obj.body)
                cmap = _CMap(text.decode("latin-1"), max_mappings=remaining_mappings)
                remaining_mappings -= cmap.mapping_count
                cmaps[number] = cmap
        return cmaps[number]

    pages: list[str] = []
    for leaf in leaves:
        body = objects[leaf].body
        resources = _entry(body, b"Resources") or b""
        res_ref = _REF.match(resources.lstrip())
        if res_ref is not None and int(res_ref.group(1)) in objects:
            resources = objects[int(res_ref.group(1))].body
        else:
            resources = _balanced(resources, 0)
        font_tail = _entry(resources, b"Font") or b""
        font_ref = _REF.match(font_tail.lstrip())
        if font_ref is not None and int(font_ref.group(1)) in objects:
            font_dict = objects[int(font_ref.group(1))].body
        else:
            font_dict = _balanced(font_tail, 0)
        fonts: dict[bytes, _CMap | None] = {
            m.group(1): font_map(int(m.group(2)))
            for m in re.finditer(rb"/([^\s/\[\]<>()]+)\s+(\d+)\s+\d+\s+R", font_dict)
        }
        contents = _entry(body, b"Contents") or b""
        stripped = contents.lstrip()
        refs = (
            _refs_in_array(stripped)
            if stripped.startswith(b"[")
            else [int(m.group(1)) for m in [_REF.match(stripped)] if m is not None]
        )
        text: list[str] = []
        for ref in refs:
            content = objects.get(ref)
            if content is None or content.stream is None:
                raise PdfTextError("a page's content stream is missing")
            text.append(_page_text(budget.inflate(content.stream, content.body), fonts))
        pages.append("".join(text))
    if not "".join(pages).strip():
        raise PdfTextError("the PDF has no text")
    return pages
