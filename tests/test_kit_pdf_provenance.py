# SPDX-License-Identifier: Apache-2.0
"""Private PDF isolation is owned by the production build path."""

import argparse
import inspect
import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest

import reach_around.commands.kit as command
import reach_around.kit.pdf as pdf
from kitpdfharness import build_instance, fake_renderer


def test_private_signature_has_no_injection_or_bypass() -> None:
    names = inspect.signature(pdf.build_kit_pdf).parameters
    assert not any(
        word in name
        for name in names
        for word in ("renderer", "bypass", "isolation", "unverified")
    )


def _build(tmp_path: Path) -> None:
    config, site, gated = build_instance(tmp_path)
    pdf.build_kit_pdf(
        config,
        gated_dir=gated,
        site_dir=site,
        out_dir=tmp_path / "private",
        name="kit.pdf",
        created=date(2027, 3, 10),
        chromium=Path(sys.executable),
    )


def _assert_wrapper(argv: list[str], wrapper: str) -> None:
    assert argv[:5] == [
        wrapper,
        "--user",
        f"--map-user={os.getuid()}",
        "--net",
        sys.executable,
    ]
    assert argv[5] == "--no-sandbox"


def test_private_browser_uses_wrapper(tmp_path: Path, fake_browser: Any) -> None:
    calls = fake_browser(fake_renderer)
    wrapper = shutil.which("unshare") or "/fake-unshare"
    _build(tmp_path)
    assert len(calls) == 1
    _assert_wrapper(calls[0], wrapper)
    # Revert proof: a scratch copy with the wrapper removed must fail the check.
    without_wrapper = calls[0][4:5] + calls[0][6:]
    with pytest.raises(AssertionError):
        _assert_wrapper(without_wrapper, wrapper)


def test_command_has_no_bypass_option_or_environment() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    command.register(sub)
    kit_parser = sub.choices["kit"]
    actions = next(
        a for a in kit_parser._actions if isinstance(a, argparse._SubParsersAction)
    )
    pdf_parser = actions.choices["pdf"]
    options = {
        option for action in pdf_parser._actions for option in action.option_strings
    }
    isolation = next(
        action for action in pdf_parser._actions if action.dest == "isolation"
    )
    assert isolation.choices == ("off", "netns")
    source = inspect.getsource(command)
    for name in (
        "unverified_renderer_for_tests",
        "allow_networked_rendering",
        "disable_isolation",
        "DISABLE_ISOLATION",
    ):
        assert name not in source
        assert "--" + name.replace("_", "-") not in options


def test_missing_wrapper_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, site, gated = build_instance(tmp_path)
    original = shutil.which
    monkeypatch.setattr(
        shutil, "which", lambda name: None if name == "unshare" else original(name)
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(pdf, "_run_browser", lambda argv, **kw: calls.append(argv))
    with pytest.raises(pdf.PdfError, match="needs the unshare program"):
        pdf.build_kit_pdf(
            config,
            gated_dir=gated,
            site_dir=site,
            out_dir=tmp_path / "private",
            name="kit.pdf",
            created=date(2027, 3, 10),
            chromium=Path(sys.executable),
        )
    assert calls == []


def test_browser_failure_does_not_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, site, gated = build_instance(tmp_path)
    calls: list[list[str]] = []

    def fail(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        raise OSError(2, "sentinel")

    monkeypatch.setattr(pdf, "_run_browser", fail)
    with pytest.raises(pdf.PdfError, match="browser could not be started"):
        pdf.build_kit_pdf(
            config,
            gated_dir=gated,
            site_dir=site,
            out_dir=tmp_path / "private",
            name="kit.pdf",
            created=date(2027, 3, 10),
            chromium=Path(sys.executable),
        )
    assert len(calls) == 1
    _assert_wrapper(calls[0], shutil.which("unshare") or "")
