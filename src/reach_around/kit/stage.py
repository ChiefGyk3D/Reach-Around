# SPDX-License-Identifier: Apache-2.0
"""Stage the gated page for the printer: one sealed, self-contained document.

The input is ``kit.html`` from the gated directory (written by ``reach-around
build --gated-out``). It is treated as untrusted text: an override template, a
tampered file or a bug can put anything in it. The output is built from an
allowlist, never edited in place:

* only known layout tags and attributes are rebuilt (``class``, table ``scope``,
  ``datetime``); link targets and image descriptions are omitted because PDF
  annotations and tagged structures are outside page-content text extraction;
  the live-site chrome (skip link,
  navigation, footer with its cookie form, the inquiry form's aside, links back to the
  site) is dropped;
* a tag that can run code, fetch, nest a document or submit anything (script,
  iframe, form, object, embed, base, video, a refresh meta, ...) stops the build
  instead of being quietly removed, because its presence means the page is not
  the one the builder wrote; the generated demographics chart is the sole SVG
  exception and is rebuilt from a separate element and attribute allowlist;
* the page's own stylesheets are read from the site output directory, only from
  ``/static/*.css``, never through a symbolic link, and inlined; ``@import``,
  ``@font-face`` and every ``url(...)`` are removed, so there is nothing to fetch;
* a local root-based PNG/JPEG, or a gated PNG/JPEG data URI, is embedded after
  its metadata is dropped (PNG text chunks, JPEG EXIF and comments); any other
  type or a remote image is refused;
* a Content-Security-Policy meta forbids every load except the embedded data.

Limits are named constants below; going over one stops the build.
"""

from __future__ import annotations

import base64
import html
import os
import re
import stat
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

from reach_around.config.kit import MAX_KIT_PDF_IMAGES

MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_CSS_BYTES = 1024 * 1024
MAX_CSS_TOTAL = 3 * 1024 * 1024
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_IMAGES = MAX_KIT_PDF_IMAGES
GATED_FILE = "kit.html"
# The public half: the page the site publishes, in the site output directory.
PUBLIC_FILE = "kit/index.html"
# Boxes of the public page that mean nothing on paper (the gate form, the zone
# menu that needs a script). They are dropped whole in public mode, and only
# there; any other form, input or script still stops the build.
_PUBLIC_DROP = frozenset({"kit-gate-box", "kit-zone", "kit-actions", "kit-share"})
# Lines that belong to the web pages only. They are dropped whole from both the
# public and the gated PDF (the consulting line, #686).
_WEB_ONLY = frozenset({"kit-consulting"})

CSP = (
    "default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
    "font-src 'none'; script-src 'none'; connect-src 'none'; frame-src 'none'; "
    "object-src 'none'; base-uri 'none'; form-action 'none'"
)

# The printed page: dark like the screen (decision D9, #687), no site chrome, no
# splitting a row or a card. Every color is a token the screen's own stylesheets
# define (they travel inside the page), so the PDF and the screen cannot drift.
# print-color-adjust:exact makes Chromium paint the dark background; without it
# the browser drops backgrounds when it prints.
PRINT_CSS = (
    "@page{size:Letter;margin:0.6in;background:var(--ra-color-bg)}"
    ":root{color-scheme:dark!important}"
    "html,body{background:var(--ra-color-bg)!important;margin:0!important;"
    "-webkit-print-color-adjust:exact;print-color-adjust:exact}"
    "*,*::before,*::after{color:var(--ra-color-text)!important;background:transparent!important;"
    "box-shadow:none!important;text-shadow:none!important;min-height:0!important;"
    "backdrop-filter:none!important;filter:none!important;opacity:1!important;"
    "animation:none!important;transition:none!important}"
    "main{max-width:none!important;margin:0!important;padding:0!important}"
    ".skip-link,.cookie-banner{display:none!important}"
    "article,tr,li,.kit-legend,.kit-engagement,.kit-imported,.kit-partners,.kit-services,.kit-rates,.kit-testimonials,.kit-demographics,.kit-disclosure"
    "{break-inside:avoid}"
    # The audience section wraps the headline plate, the notes, the table and the
    # legend. Held whole it is taller than what is left of page 1, so Chromium
    # pushed all of it to page 2 and left page 1 mostly empty (#866). Its parts
    # (the summary, each row, the legend) stay whole instead. The legend is kept
    # whole in the list above (#749); no selector appears in both avoid and auto.
    ".kit-numbers{break-inside:auto}"
    ".kit-summary{break-inside:avoid}"
    "h1,h2,h3,h4{break-after:avoid}"
    "table{width:100%;border-collapse:collapse}"
    "th,td{border-bottom:1px solid var(--ra-brand-gray)!important}"
    "a{color:var(--ra-color-link)!important;text-decoration:underline}"
)

# Tags whose presence means the page is not what the builder wrote.
_FORBIDDEN = frozenset(
    {
        "script",
        "iframe",
        "frame",
        "frameset",
        "object",
        "embed",
        "applet",
        "form",
        "input",
        "button",
        "select",
        "textarea",
        "base",
        "svg",
        "math",
        "video",
        "audio",
        "source",
        "track",
        "canvas",
        "portal",
        "style",
        "noscript",
        "template",
        "picture",
    }
)
# Dropped with everything inside them: the live-site chrome, and the inquiry form's
# <aside> (a form means nothing on paper; the owner details are not inside it).
_CHROME = frozenset({"footer", "nav", "aside"})
_KEEP = frozenset(
    {
        "header",
        "main",
        "section",
        "article",
        "div",
        "span",
        "p",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "ul",
        "ol",
        "li",
        "table",
        "caption",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "th",
        "td",
        "strong",
        "em",
        "b",
        "i",
        "small",
        "br",
        "hr",
        "a",
        "time",
        "dl",
        "dt",
        "dd",
        "blockquote",
        "code",
        "pre",
        "abbr",
        "img",
        "figure",
        "figcaption",
        "sup",
        "sub",
    }
)
_VOID = frozenset({"br", "hr", "img"})
# Every HTML void element: inside a dropped box none of them has an end tag.
_VOID_ANY = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
     "param", "source", "track", "wbr"}
)  # fmt: skip
# Attributes that run code or load a script differently from a plain src.
_CODE_ATTRS = frozenset({"onload", "onerror", "integrity", "nomodule", "type"})
_CLASS = re.compile(r"[A-Za-z0-9_-]+")
_DATETIME = re.compile(r"[0-9T:+\-.Z ]{1,40}")
_SCOPE = frozenset({"col", "row", "colgroup", "rowgroup"})
_SPAN = re.compile(r"[1-9][0-9]?")
_SVG_NUMBER = r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?"
_SVG_NUMBERS = re.compile(rf"{_SVG_NUMBER}(?:[ ,]+{_SVG_NUMBER})*")
_SVG_PATH = re.compile(r"[MmZzLlHhVvCcSsQqTtAa0-9eE+.,\- ]+")
_SVG_TAGS = frozenset(
    {"svg", "g", "path", "rect", "circle", "line", "text", "title", "desc"}
)
_SVG_ATTRS = {
    "svg": frozenset({"class", "viewbox", "role", "aria-label"}),
    "g": frozenset({"class"}),
    "path": frozenset({"class", "d"}),
    "rect": frozenset({"class", "x", "y", "width", "height", "rx", "ry"}),
    "circle": frozenset(
        {
            "class",
            "cx",
            "cy",
            "r",
            "pathlength",
            "stroke-dasharray",
            "stroke-dashoffset",
        }
    ),
    "line": frozenset({"class", "x1", "y1", "x2", "y2"}),
    "text": frozenset({"class", "x", "y"}),
    "title": frozenset(),
    "desc": frozenset(),
}
_SVG_CASE = {"viewbox": "viewBox", "pathlength": "pathLength"}
_STATIC = re.compile(
    r"/static/((?:[A-Za-z0-9][A-Za-z0-9._-]*/)*[A-Za-z0-9][A-Za-z0-9._-]*)"
)


class StageError(ValueError):
    """The gated page cannot be staged safely."""


@dataclass(frozen=True)
class StagedPage:
    html: str


# --- reading files without following links ------------------------------------


def _read_fd(fd: int, limit: int, what: str) -> bytes:
    """Read a regular file from an open descriptor, capped, then close it."""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StageError(f"{what} is not a regular file")
        if info.st_size > limit:
            raise StageError(f"{what} is larger than {limit} bytes")
        data = b""
        while len(data) <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - len(data)))
            if not chunk:
                break
            data += chunk
        if len(data) > limit:
            raise StageError(f"{what} is larger than {limit} bytes")
        return data
    finally:
        os.close(fd)


def _read_regular(path: Path, limit: int, what: str) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        if path.is_symlink():
            raise StageError(f"{what} is a symbolic link; it is not followed") from exc
        raise StageError(f"{what} cannot be read ({exc.strerror})") from exc
    return _read_fd(fd, limit, what)


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _read_confined(
    site_dir: Path, parts: Sequence[str], limit: int, what: str, *, link_words: str
) -> bytes:
    """Read ``site_dir/<parts>`` through held directory descriptors.

    Each component is opened relative to the descriptor of its parent with
    O_NOFOLLOW, so no component can be swapped for a link between a check and
    the open. The last component must be a regular file.
    """
    try:
        fd = os.open(site_dir, _DIR_FLAGS)
    except OSError as exc:
        raise StageError(f"{what} cannot be read ({exc.strerror})") from exc
    try:
        for index, name in enumerate(parts):
            last = index == len(parts) - 1
            flags = (
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
                if last
                else _DIR_FLAGS
            )
            try:
                nxt = os.open(name, flags, dir_fd=fd)
            except OSError as exc:
                try:
                    linked = stat.S_ISLNK(
                        os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                    )
                except OSError:
                    linked = False
                if linked:
                    raise StageError(
                        f"{link_words} goes through a symbolic link"
                    ) from exc
                raise StageError(f"{what} cannot be read ({exc.strerror})") from exc
            os.close(fd)
            fd = nxt
        taken, fd = fd, -1
        return _read_fd(taken, limit, what)
    finally:
        if fd >= 0:
            os.close(fd)


def _static_file(url_path: str, suffixes: tuple[str, ...]) -> list[str]:
    """The path parts for a root-based ``/static/...`` link, to be read with
    ``_read_confined`` so no symbolic link is followed on the way."""
    match = _STATIC.fullmatch(url_path)
    if match is None or ".." in match.group(1).split("/"):
        raise StageError("a page asset link is not a plain /static/ path")
    if not match.group(1).lower().endswith(suffixes):
        raise StageError(
            "a page asset link has a file type that is not allowed; stylesheets "
            "must be .css and images must be .png, .jpg or .jpeg"
        )
    return ["static", *match.group(1).split("/")]


# --- stylesheets ---------------------------------------------------------------

_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_CSS_ESCAPE = re.compile(r"\\([0-9a-fA-F]{1,6})[ \t\n\r\f]?|\\(.)", re.S)
_LINE_CONTINUATION = re.compile(r"\\[\n\r\f]")
_FONT_FACE = re.compile(r"@font-face\s*\{[^{}]*\}", re.I)
_IMPORT = re.compile(r"@import\b[^;{}]*;?", re.I)
_URL = re.compile(r"url\s*\((?:[^()\\]|\\.)*\)", re.I)
_REMOTE_FUNCTIONS = re.compile(
    r"url\s*\(|@import|image-set\s*\(|\bimage\s*\(|\bsrc\s*\(", re.I
)


def _unescape_css(match: re.Match[str]) -> str:
    if match.group(1):
        code = int(match.group(1), 16)
        return chr(code) if 0 < code <= 0x10FFFF else "�"
    return match.group(2)


def clean_css(raw: bytes, what: str) -> str:
    """Stylesheet text with nothing in it that can fetch."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StageError(f"{what} is not valid UTF-8") from exc
    if "\x00" in text:
        raise StageError(f"{what} contains a NUL byte")
    text = _CSS_COMMENT.sub("", text)
    # A backslash before a line break is a CSS line continuation; the unescape
    # pass would turn it into a bare line break, so refuse it before decoding.
    if _LINE_CONTINUATION.search(text):
        raise StageError(f"{what} has a line continuation")
    text = _CSS_ESCAPE.sub(_unescape_css, text)
    # One unescape pass is not a fixed point: a backslash left over (written
    # directly, doubled, or produced by an escape) means the text would read
    # differently if unescaped again, so the filters below could be judging a
    # different string than a consumer sees. Refuse it rather than loop.
    if "\\" in text:
        raise StageError(f"{what} has a backslash that remains after unescaping")
    # Comments were removed before decoding, so decoding must not make new ones:
    # a comment opener that appears now would be skipped by a consumer and join
    # the text on either side, so the filters below would judge a different
    # string. Refuse it (fail closed) instead of stripping again.
    if "/*" in text:
        raise StageError(f"{what} has a comment that appears after unescaping")
    # A removal leaves a space, never a join, so the text on either side cannot
    # fuse into a new token or comment delimiter; the final text is re-checked.
    text = _FONT_FACE.sub(" ", text)
    text = _IMPORT.sub(" ", text)
    text = _URL.sub(" none ", text)
    if "/*" in text or "*/" in text:
        raise StageError(f"{what} has a comment delimiter after filtering")
    if _REMOTE_FUNCTIONS.search(text):
        raise StageError(f"{what} has a reference that could not be removed")
    if "<" in text:
        raise StageError(f"{what} contains a < character")
    return text


# --- images --------------------------------------------------------------------

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_PNG_KEEP = frozenset(
    {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"pHYs"}
)


def _scrub_png(data: bytes) -> bytes:
    out = bytearray(_PNG_MAGIC)
    pos = len(_PNG_MAGIC)
    seen_end = False
    while pos < len(data):
        if pos + 12 > len(data):
            raise StageError("an image (PNG) is cut short")
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        end = pos + 12 + length
        if end > len(data):
            raise StageError("an image (PNG) is cut short")
        kind = data[pos + 4 : pos + 8]
        if kind in _PNG_KEEP:
            out += data[pos:end]
        seen_end = seen_end or kind == b"IEND"
        pos = end
        if seen_end:
            break
    if not seen_end or not out.startswith(_PNG_MAGIC + b"\x00\x00\x00\x0dIHDR"):
        raise StageError("an image (PNG) is not well formed")
    return bytes(out)


# JPEG markers, every one classified: anything else stops the build.
_JPEG_STANDALONE = frozenset({0x01, *range(0xD0, 0xD8)})  # TEM and RSTn
_JPEG_STRUCTURE = frozenset(
    {
        0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE,
        0xCF,  # frame headers (SOFn)
        0xC4,  # DHT
        0xCC,  # DAC
        0xDB,  # DQT
        0xDC,  # DNL
        0xDD,  # DRI
        0xDE,  # DHP
        0xDF,  # EXP
    }
)  # fmt: skip


def _scrub_jpeg(data: bytes) -> bytes:
    """Rebuild a JPEG from its structural segments only.

    Every segment is classified: structure the decoder needs is kept, EXIF, XMP,
    ICC and other application segments and comments are dropped (JFIF and the
    Adobe colour flag stay), and a marker that is not classified stops the build.
    After a start-of-scan header the entropy-coded data is copied up to the next
    real marker (an FF not followed by 00, a restart marker or another FF), so a
    segment between scans of a progressive file is scrubbed like any other and
    bytes that look like an end marker inside one are never mistaken for it.
    Only bytes through the end-of-image marker are kept."""
    if not data.startswith(b"\xff\xd8"):
        raise StageError("an image (JPEG) is not well formed")
    out = bytearray(b"\xff\xd8")
    pos = 2
    while pos < len(data):
        if data[pos] != 0xFF or pos + 1 >= len(data):
            raise StageError("an image (JPEG) is not well formed")
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte before a marker
            pos += 1
            continue
        if marker == 0xD9:
            out += b"\xff\xd9"
            return bytes(out)
        if marker in _JPEG_STANDALONE:
            out += data[pos : pos + 2]
            pos += 2
            continue
        known = (
            marker in _JPEG_STRUCTURE
            or marker == 0xDA
            or 0xE0 <= marker <= 0xEF
            or marker == 0xFE
        )
        if not known:
            raise StageError("an image (JPEG) has a marker that is not accepted")
        if pos + 4 > len(data):
            raise StageError("an image (JPEG) is cut short")
        (length,) = struct.unpack(">H", data[pos + 2 : pos + 4])
        end = pos + 2 + length
        if length < 2 or end > len(data):
            raise StageError("an image (JPEG) is cut short")
        segment = data[pos:end]
        pos = end
        if 0xE0 <= marker <= 0xEF or marker == 0xFE:
            if (marker == 0xE0 and segment[4:9] == b"JFIF\x00") or (
                marker == 0xEE and segment[4:9] == b"Adobe"
            ):
                out += segment
            continue
        out += segment
        if marker == 0xDA:  # entropy-coded data up to the next real marker
            start = pos
            while pos + 1 < len(data):
                if data[pos] == 0xFF and not (
                    data[pos + 1] == 0x00 or 0xD0 <= data[pos + 1] <= 0xD7
                ):
                    break
                pos += 1
            else:
                raise StageError("an image (JPEG) has no end marker")
            out += data[start:pos]
    raise StageError("an image (JPEG) has no end marker")


def embed_image(site_dir: Path, src: str) -> str:
    data_url = re.fullmatch(r"data:image/(png|jpeg);base64,([A-Za-z0-9+/]*={0,2})", src)
    if data_url is not None:
        try:
            data = base64.b64decode(data_url.group(2), validate=True)
        except ValueError as exc:
            raise StageError("an embedded image is not valid base64") from exc
        if len(data) > MAX_IMAGE_BYTES:
            raise StageError(f"an image is larger than {MAX_IMAGE_BYTES} bytes")
        suffix = ".png" if data_url.group(1) == "png" else ".jpg"
    else:
        match = re.fullmatch(r"/([A-Za-z0-9._/-]+)", src)
        if match is None or ".." in match.group(1).split("/"):
            raise StageError("a page image link is not a plain root-based path")
        suffix = Path(match.group(1)).suffix.lower()
        if suffix not in (".png", ".jpg", ".jpeg"):
            raise StageError("a page image must be a PNG or JPEG")
        data = _read_confined(
            site_dir,
            match.group(1).split("/"),
            MAX_IMAGE_BYTES,
            "an image",
            link_words="a page image path",
        )
    if data.startswith(_PNG_MAGIC) and suffix == ".png":
        return "data:image/png;base64," + base64.b64encode(_scrub_png(data)).decode()
    if data.startswith(b"\xff\xd8") and suffix in (".jpg", ".jpeg"):
        return "data:image/jpeg;base64," + base64.b64encode(_scrub_jpeg(data)).decode()
    raise StageError(
        "an image must be a PNG (.png) or JPEG (.jpg, .jpeg) whose contents "
        "match its name; GIF, WebP and SVG are not accepted"
    )


# --- the page ------------------------------------------------------------------


class _Rebuild(HTMLParser):
    def __init__(self, site_dir: Path, *, public: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.site_dir = site_dir
        self.public = public
        self._dropped: list[str] = []
        self._skip_script = 0
        self.body: list[str] = []
        self.css: list[bytes] = []
        self.images = 0
        self._in_body = False
        self._chrome_depth = 0
        self._open: list[tuple[str, bool]] = []  # (tag, emitted)
        self._skip_a = 0
        self._hidden: list[str] = []
        self._svg_open: list[str] = []

    # -- helpers
    def _root_based(self, url: str) -> str:
        """The public kit page lives at /kit/ and links its files as
        ``../static/...`` or ``../media/...``; those are root-based files."""
        if self.public and url.startswith("../"):
            return url[2:]
        return url

    def _attrs(self, tag: str, attrs: list[tuple[str, str | None]]) -> str:
        found = {k.lower(): (v or "") for k, v in attrs}
        out: list[str] = []
        classes = [c for c in found.get("class", "").split() if _CLASS.fullmatch(c)]
        if classes:
            out.append(f'class="{" ".join(classes)}"')
        if tag in ("th", "td") and found.get("scope") in _SCOPE:
            out.append(f'scope="{found["scope"]}"')
        if tag in ("th", "td"):
            for key in ("colspan", "rowspan"):
                if _SPAN.fullmatch(found.get(key, "")):
                    out.append(f'{key}="{found[key]}"')
        if tag == "time" and _DATETIME.fullmatch(found.get("datetime", "")):
            out.append(f'datetime="{found["datetime"]}"')
        if tag == "img":
            self.images += 1
            if self.images > MAX_IMAGES:
                raise StageError(f"the page has more than {MAX_IMAGES} images")
            src = self._root_based(found.get("src", ""))
            out.append(f'src="{embed_image(self.site_dir, src)}"')
            out.append('alt=""')
        return (" " + " ".join(out)) if out else ""

    def _svg_attrs(self, tag: str, attrs: list[tuple[str, str | None]]) -> str:
        found: dict[str, str] = {}
        for raw_name, value in attrs:
            name = raw_name.lower()
            if name in found or name not in _SVG_ATTRS[tag]:
                raise StageError(
                    f"the chart <{tag}> has an attribute that is not allowed"
                )
            found[name] = value or ""
        out: list[str] = []
        for name, value in found.items():
            if name == "class":
                classes = value.split()
                if not classes or any(_CLASS.fullmatch(one) is None for one in classes):
                    raise StageError("the chart has a class that is not allowed")
            elif name == "role":
                if value != "img":
                    raise StageError("the chart has a role that is not allowed")
            elif name == "aria-label":
                if not value or len(value) > 500:
                    raise StageError("the chart has an aria-label that is not allowed")
            elif name == "d":
                if not value or _SVG_PATH.fullmatch(value) is None:
                    raise StageError("the chart has path data that is not allowed")
            elif _SVG_NUMBERS.fullmatch(value) is None:
                raise StageError(
                    f"the chart <{tag}> has an attribute value that is not allowed"
                )
            out.append(
                f'{_SVG_CASE.get(name, name)}="{html.escape(value, quote=True)}"'
            )
        return (" " + " ".join(out)) if out else ""

    def _start_svg(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _SVG_TAGS:
            raise StageError(f"the chart has a <{tag}> element, which is not allowed")
        if tag == "svg":
            if self._svg_open:
                raise StageError("the chart has a nested <svg> element")
            found = {name.lower(): value or "" for name, value in attrs}
            if found.get("class") != "kit-gender-pie":
                raise StageError("the page has an <svg> element, which is not allowed")
        elif not self._svg_open:
            raise StageError(f"the page has a <{tag}> element, which is not allowed")
        self.body.append(f"<{tag}{self._svg_attrs(tag, attrs)}>")
        self._svg_open.append(tag)

    # -- parser events
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        names = {k.lower() for k, _ in attrs}
        if self._svg_open:
            self._start_svg(tag, attrs)
            return
        if self._chrome_depth:
            if tag in _CHROME:
                self._chrome_depth += 1
            return
        if self._dropped:
            if tag not in _VOID_ANY:
                self._dropped.append(tag)
            return
        classes_here = set((dict(attrs).get("class") or "").split())
        if self._in_body and (
            _WEB_ONLY & classes_here or (self.public and _PUBLIC_DROP & classes_here)
        ):
            if tag not in _VOID_ANY:
                self._dropped.append(tag)
            return
        if self.public and tag == "script" and not self._in_body:
            # the page's own deferred helper script: never run (no JavaScript,
            # and the sealed copy has no script tag); only a plain /static/ file
            # is accepted, an inline script stops the build as always
            src = self._root_based(dict(attrs).get("src") or "")
            if _STATIC.fullmatch(src) and not _CODE_ATTRS & names:
                self._skip_script += 1
                return
        if tag in _CHROME:
            self._chrome_depth = 1
            return
        if tag == "link":
            self._link(attrs)
            return
        if tag == "meta":
            if any(k.lower() == "http-equiv" for k, _ in attrs):
                raise StageError("the page has a meta http-equiv tag")
            return
        if tag == "svg" and self._in_body:
            self._start_svg(tag, attrs)
            return
        if tag in _FORBIDDEN:
            raise StageError(f"the page has a <{tag}> element, which is not allowed")
        if tag == "body":
            self._in_body = True
            return
        if not self._in_body:
            return
        if self._hidden or "hidden" in names:
            if tag not in _VOID:
                self._hidden.append(tag)
            return
        classes = dict(attrs).get("class") or ""
        if tag == "a" and "skip-link" in classes.split():
            self._skip_a += 1
            self._open.append((tag, False))
            return
        if tag == "a":
            href = (dict(attrs).get("href") or "").strip()
            if href.startswith("/") and not href.startswith("//"):
                # a link inside the live site means nothing on paper
                self._skip_a += 1
                self._open.append((tag, False))
                return
        if tag == "img" and "kit-post-thumb" in classes.split():
            # Recent-post thumbnails are useful on the live page but add no
            # information to paper. Leave them out of both PDF paths, which
            # also keeps their instance-asset paths and count outside the
            # printer's deliberately narrow /static image boundary.
            self._open.append((tag, False))
            return
        if tag not in _KEEP:
            self._open.append((tag, False))
            return
        self.body.append(f"<{tag}{self._attrs(tag, attrs)}>")
        if tag not in _VOID:
            self._open.append((tag, True))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        in_svg = bool(self._svg_open) or tag == "svg"
        self.handle_starttag(tag, attrs)
        if in_svg:
            self.handle_endtag(tag)
            return
        if tag not in _VOID and not self._chrome_depth and tag in _KEEP:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._svg_open:
            if tag not in self._svg_open:
                raise StageError(f"the chart has a mismatched </{tag}> tag")
            index = len(self._svg_open) - 1 - self._svg_open[::-1].index(tag)
            for name in reversed(self._svg_open[index:]):
                self.body.append(f"</{name}>")
            del self._svg_open[index:]
            return
        if self._chrome_depth:
            if tag in _CHROME:
                self._chrome_depth -= 1
            return
        if self._skip_script and tag == "script":
            self._skip_script -= 1
            return
        if self._dropped:
            if tag in self._dropped:
                index = len(self._dropped) - 1 - self._dropped[::-1].index(tag)
                del self._dropped[index:]
            return
        if self._hidden:
            # close only the matching open element; a stray end tag changes
            # nothing, so hidden content stays hidden until its own element ends
            if tag in self._hidden:
                index = len(self._hidden) - 1 - self._hidden[::-1].index(tag)
                del self._hidden[index:]
            return
        if tag == "body":
            self._in_body = False
            return
        if tag in _VOID or not self._in_body:
            return
        for index in range(len(self._open) - 1, -1, -1):
            if self._open[index][0] == tag:
                for name, emitted in reversed(self._open[index:]):
                    if emitted:
                        self.body.append(f"</{name}>")
                    elif name == "a" and self._skip_a:
                        self._skip_a -= 1
                del self._open[index:]
                return

    def handle_data(self, data: str) -> None:
        if self._svg_open:
            if self._svg_open[-1] in {"text", "title", "desc"}:
                self.body.append(html.escape(data, quote=False))
            elif data.strip():
                raise StageError("the chart has text outside a text element")
            return
        if (
            self._in_body
            and not self._chrome_depth
            and not self._dropped
            and not self._hidden
            and not self._skip_a
        ):
            self.body.append(html.escape(data, quote=False))

    def _link(self, attrs: list[tuple[str, str | None]]) -> None:
        found = {k.lower(): (v or "") for k, v in attrs}
        if "stylesheet" not in found.get("rel", "").lower().split():
            return
        href = self._root_based(found.get("href", ""))
        parts = _static_file(href, (".css",))
        self.css.append(
            _read_confined(
                self.site_dir,
                parts,
                MAX_CSS_BYTES,
                "a stylesheet",
                link_words="a page asset path",
            )
        )


def _check_gated_dir(gated_dir: Path) -> None:
    try:
        info = os.lstat(gated_dir)
    except OSError as exc:
        raise StageError(
            f"the gated directory cannot be read ({exc.strerror})"
        ) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise StageError("the gated directory is not a plain directory")
    if info.st_mode & 0o077:
        raise StageError(
            "the gated directory can be entered by someone other than the owner; "
            "fix it with chmod 700 before the private kit is printed from it"
        )


def valid_as_of_text(day: date) -> str:
    """The line printed on the public PDF; a UTC calendar day."""
    return f"Valid as of {day.isoformat()} (UTC)"


def stage_page(
    gated_dir: Path,
    site_dir: Path,
    *,
    public: bool = False,
    valid_as_of: date | None = None,
) -> StagedPage:
    """The sealed print document for ``gated_dir/kit.html``; ``site_dir`` is the
    public output the page's stylesheets and images come from.

    With ``public`` the page is the public kit, ``kit/index.html`` in
    ``site_dir`` (``gated_dir`` is then not used). The gate form box and the zone
    menu are dropped whole and the page's own helper script is never carried
    over; nothing else is relaxed. ``valid_as_of`` adds a "Valid as of" line
    with that UTC day."""
    if public:
        name, base = PUBLIC_FILE, site_dir
    else:
        _check_gated_dir(gated_dir)
        name, base = GATED_FILE, gated_dir
    page = base / name
    if not os.path.lexists(page):
        where = "site output" if public else "gated"
        hint = "" if public else " with --gated-out"
        raise StageError(
            f"{name} is not in the {where} directory; run reach-around build"
            f"{hint} first"
        )
    if public:
        raw = _read_confined(
            site_dir,
            PUBLIC_FILE.split("/"),
            MAX_PAGE_BYTES,
            name,
            link_words="the public kit path",
        )
    else:
        raw = _read_regular(page, MAX_PAGE_BYTES, name)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StageError(f"{name} is not valid UTF-8") from exc
    if "\x00" in text:
        raise StageError(f"{name} contains a NUL byte")
    site_root = Path(os.path.abspath(site_dir))
    if site_root.is_symlink() or not site_root.is_dir():
        raise StageError(
            "the site output directory is a symbolic link or not a directory; "
            "use the real path"
        )
    parser = _Rebuild(site_root, public=public)
    parser.feed(text)
    parser.close()
    if parser._svg_open:
        raise StageError("the chart has an unclosed SVG element")
    if not parser.body:
        raise StageError(f"{name} has no page content")
    css_parts: list[str] = []
    total = 0
    for sheet in parser.css:
        total += len(sheet)
        if total > MAX_CSS_TOTAL:
            raise StageError("the stylesheets are larger than the limit")
        css_parts.append(clean_css(sheet, "a stylesheet"))
    line = (
        ""
        if valid_as_of is None
        else f'<p class="kit-valid-as-of">{valid_as_of_text(valid_as_of)}</p>'
    )
    document = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
        "<title>Media kit</title>"
        f"<style>{''.join(css_parts)}</style><style>{PRINT_CSS}</style>"
        f"</head><body>{''.join(parser.body)}{line}</body></html>"
    )
    return StagedPage(html=document)
