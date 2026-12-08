# SPDX-License-Identifier: Apache-2.0
"""Private PDF renderers must come from the isolated Chromium factory."""

import inspect
from datetime import date
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from reach_around.config import SiteConfig
from reach_around.kit.pdf import (
    ChromiumRenderer,
    PdfError,
    build_kit_pdf,
    chromium_renderer,
)


def test_renderer_construction_requires_capability() -> None:
    with pytest.raises(TypeError):
        ChromiumRenderer("netns", False, lambda html, work: b"", _capability=object())


def test_private_renderer_provenance(tmp_path: Path) -> None:
    isolated = chromium_renderer(tmp_path / "chromium", isolation="netns")
    networked = chromium_renderer(
        tmp_path / "chromium", isolation="off", allow_networked_rendering=True
    )
    config = cast(SiteConfig, SimpleNamespace(kit=None))
    args: dict[str, Any] = {
        "gated_dir": tmp_path,
        "site_dir": tmp_path,
        "out_dir": tmp_path,
        "name": "kit.pdf",
        "created": date(2026, 1, 1),
    }
    for renderer in (networked, partial(networked), lambda h, w: networked(h, w)):
        with pytest.raises(PdfError, match="verified Chromium"):
            build_kit_pdf(config, renderer=renderer, **args)
    with pytest.raises(PdfError, match="no gated media kit content"):
        build_kit_pdf(config, renderer=isolated, **args)


def test_no_unverified_renderer_parameter() -> None:
    assert (
        "unverified_renderer_for_tests"
        not in inspect.signature(build_kit_pdf).parameters
    )
