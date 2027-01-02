# SPDX-License-Identifier: Apache-2.0
"""Private PDF isolation is owned by the production build path."""

import argparse
import inspect
import os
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
    assert argv[:9] == [
        wrapper,
        "--user",
        f"--map-user={os.getuid()}",
        "--net",
        "--pid",
        "--fork",
        "--kill-child",
        "--",
        sys.executable,
    ]
    assert argv[9] == "--no-sandbox"


def test_private_browser_uses_wrapper(
    tmp_path: Path, fake_browser: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = fake_browser(fake_renderer)
    wrapper = "/usr/bin/unshare"
    monkeypatch.setattr(pdf, "_trusted_unshare", lambda path: path == wrapper)
    _build(tmp_path)
    assert len(calls) == 1
    _assert_wrapper(calls[0], wrapper)
    # Revert proof: a scratch copy with the wrapper removed must fail the check.
    without_wrapper = calls[0][7:8] + calls[0][9:]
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
    monkeypatch.setattr(pdf, "_trusted_unshare", lambda path: False)
    calls: list[list[str]] = []
    monkeypatch.setattr(pdf, "_run_browser", lambda argv, **kw: calls.append(argv))
    with pytest.raises(pdf.PdfError, match="private PDF cannot be isolated"):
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

    monkeypatch.setattr(pdf, "_trusted_unshare", lambda path: True)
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
    _assert_wrapper(calls[0], "/usr/bin/unshare")


def test_path_unshare_is_never_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "unshare"
    marker = tmp_path / "ran"
    fake.write_text(f"#!/bin/sh\ntouch {marker}\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(
        pdf, "_trusted_unshare", lambda path: path == "/usr/bin/unshare"
    )
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        (kwargs["cwd"] / "out.pdf").write_bytes(b"pdf")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(pdf, "_run_browser", run)
    work = tmp_path / "work"
    work.mkdir()
    assert (
        pdf.chromium_renderer(Path(sys.executable), isolation="netns")("html", work)
        == b"pdf"
    )
    _assert_wrapper(calls[0], "/usr/bin/unshare")
    assert not marker.exists()


@pytest.mark.parametrize(
    "bad", ["file_mode", "file_owner", "parent_mode", "parent_owner"]
)
def test_untrusted_wrapper_rejected(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    import stat
    from types import SimpleNamespace

    def fake_stat(path: Any, **kwargs: Any) -> Any:
        is_file = str(path) == "/usr/bin/unshare"
        mode = (stat.S_IFREG | 0o755) if is_file else (stat.S_IFDIR | 0o755)
        owner = 0
        if bad == ("file_mode" if is_file else "parent_mode"):
            mode |= 0o002
        if bad == ("file_owner" if is_file else "parent_owner"):
            owner = 1000
        return SimpleNamespace(st_mode=mode, st_uid=owner)

    monkeypatch.setattr(os.path, "realpath", lambda path: path)
    monkeypatch.setattr(os, "stat", fake_stat)
    assert not pdf._trusted_unshare("/usr/bin/unshare")


def test_renderer_fails_closed_without_trusted_unshare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pdf, "_trusted_unshare", lambda path: False)
    calls: list[list[str]] = []
    monkeypatch.setattr(pdf, "_run_browser", lambda argv, **kw: calls.append(argv))
    with pytest.raises(pdf.PdfError, match="private PDF cannot be isolated"):
        pdf.chromium_renderer(Path(sys.executable), isolation="netns")("html", tmp_path)
    assert not calls


def test_auto_discovered_chromium_rejects_writable_path_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writable_bin = tmp_path / "bin"
    writable_bin.mkdir(mode=0o777)
    fake_browser = writable_bin / "chromium"
    fake_browser.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_browser.chmod(0o755)
    monkeypatch.delenv("RA_CHROMIUM", raising=False)
    monkeypatch.setenv("PATH", str(writable_bin))

    assert pdf.find_chromium(None) is None
    with pytest.raises(pdf.PdfError, match="no Chromium found"):
        pdf.chromium_renderer(None, isolation="netns")
