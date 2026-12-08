# SPDX-License-Identifier: Apache-2.0
"""The browser command line the kit PDF renderer builds (#706).

A stand-in executable records its arguments, so this runs without a Chromium.
Recent Chromium builds tag every PDF by default; the kit scrub refuses tagged
output, so the renderer must ask the browser not to tag (``--disable-pdf-tagging``).
"""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

from reach_around.kit.pdf import chromium_renderer


def _recording_browser(tmp_path: Path) -> tuple[Path, Path]:
    log = tmp_path / "argv.txt"
    script = tmp_path / "fake-chromium"
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"open({str(log)!r}, 'w').write('\\n'.join(sys.argv[1:]))\n"
        "out = [a for a in sys.argv if a.startswith('--print-to-pdf=')][0]\n"
        "open(out.split('=', 1)[1], 'wb').write(b'%PDF-1.4\\n')\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, log


def test_the_browser_is_told_not_to_tag_the_pdf(tmp_path: Path) -> None:
    script, log = _recording_browser(tmp_path)
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    chromium_renderer(script, isolation="off", allow_networked_rendering=True)(
        "<p>x</p>", work
    )
    args = log.read_text(encoding="utf-8").splitlines()
    assert "--disable-pdf-tagging" in args
    assert any(a.startswith("--print-to-pdf=") for a in args)


def test_networked_renderer_requires_explicit_opt_in(tmp_path: Path) -> None:
    import pytest

    from reach_around.kit.pdf import PdfError

    with pytest.raises(PdfError, match="allow_networked_rendering"):
        chromium_renderer(tmp_path / "browser", isolation="off")


def test_private_renderer_requires_verified_isolation(tmp_path: Path) -> None:
    from datetime import date
    from functools import partial
    from typing import Any

    from reach_around.config import SiteConfig
    from reach_around.kit.pdf import PdfError, build_kit_pdf

    script = tmp_path / "browser"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o700)
    networked = chromium_renderer(
        script, isolation="off", allow_networked_rendering=True
    )
    isolated = chromium_renderer(script, isolation="netns")
    config = SiteConfig.model_construct(kit=None)
    kwargs: dict[str, Any] = dict(
        gated_dir=tmp_path,
        site_dir=tmp_path,
        out_dir=tmp_path,
        name="kit.pdf",
        created=date(2027, 1, 1),
    )

    def wrapped(html: str, work: Path) -> bytes:
        return networked(html, work)

    for renderer in (wrapped, partial(networked), networked):
        with pytest.raises(PdfError, match="verified Chromium renderer"):
            build_kit_pdf(config, renderer=renderer, **kwargs)
    with pytest.raises(PdfError, match="no gated media kit content"):
        build_kit_pdf(config, renderer=isolated, **kwargs)
