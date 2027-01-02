# SPDX-License-Identifier: Apache-2.0
"""Command line entry point."""

from __future__ import annotations

import argparse
import importlib
import json
import math
import os
import pkgutil
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, NoReturn

from jinja2 import TemplateError

from reach_around import __version__, commands, edit_cli
from reach_around.commands.counts import DOPPLER_TOKEN_ENV
from reach_around.config import ConfigError, load_site_config
from reach_around.config.imported_history import (
    ImportedHistory,
    imported_source,
    load_imported,
)
from reach_around.config.numbers import Numbers, load_numbers
from reach_around.counts.fediverse_store import feed_kit
from reach_around.counts.kit_collected import feed_collected
from reach_around.counts.secret_sink import TokenHolder
from reach_around.counts.youtube_feed import feed_youtube
from reach_around.editor.server import MAX_IDLE_SECONDS, run_editor
from reach_around.preview import PreviewError, serve
from reach_around.site.build import build_site, manifest_json
from reach_around.site.inventory import InventoryEntry, inventory_json
from reach_around.site.visibility import today_in

_OVERRIDES_HELP = "directory with templates/ and custom.css that override the defaults"


def _idle_minutes(text: str) -> float:
    """An argparse type: a finite number above 0 and at most a day."""
    try:
        value = float(text)
    except ValueError:
        # A fixed message: the typed text is never repeated (it could be anything).
        raise argparse.ArgumentTypeError("not a number") from None
    if not math.isfinite(value) or not 0 < value <= MAX_IDLE_SECONDS / 60:
        raise argparse.ArgumentTypeError(
            f"must be above 0 and at most {MAX_IDLE_SECONDS / 60:g} minutes"
        )
    return value


# The argparse messages that are built only from OUR option table (the names a parser
# defines), never from the command line text. Everything else (unrecognized arguments,
# an invalid choice, an ignored explicit argument, an invalid value, an ambiguous
# option, ...) repeats what the user typed and is replaced by one fixed message.
# Fail closed: a message not matching here is never printed.
_SAFE_ERRORS = (
    re.compile(r"the following arguments are required: [A-Za-z0-9_,/ .-]+"),
    re.compile(r"argument [A-Za-z0-9_,/ .-]+: expected (one|at least one) argument"),
    re.compile(r"argument [A-Za-z0-9_,/ .-]+: expected \d+ arguments?"),
    re.compile(r"one of the arguments [A-Za-z0-9_,/ .-]+ is required"),
    re.compile(
        r"argument [A-Za-z0-9_,/ .-]+: not allowed with argument [A-Za-z0-9_,/ .-]+"
    ),
)
_GENERIC_ERROR = "invalid command line: see --help"


class _Parser(argparse.ArgumentParser):
    """The parser of the command line and, because subparsers take their class from
    their parent, of every subcommand.

    Abbreviations are off for all of them: argparse would take `--ye` for `--yes`, and
    a destructive or private flag must be typed in full. And argparse echoes the
    offending text in many errors, so a mistyped `--email-f ADDRESS` or `--yes=ADDRESS`
    would put an address on stderr, where it can reach a log: only the messages that
    name our own options are printed, every other one is the same fixed text."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        if not any(p.fullmatch(message) for p in _SAFE_ERRORS):
            message = _GENERIC_ERROR
        super().error(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="reach-around",
        description="Build a static link page from a validated config.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--version", action="store_true", help="print the version and exit"
    )
    commands_parsers = parser.add_subparsers(dest="command")
    build = commands_parsers.add_parser("build", help="render the static site")
    build.add_argument("--config", type=Path, required=True, help="site config file")
    build.add_argument(
        "--out", type=Path, required=True, help="output directory (emptied first)"
    )
    build.add_argument("--overrides", type=Path, help=_OVERRIDES_HELP)
    build.add_argument(
        "--assets-dir",
        type=Path,
        help="asset-set root (default: the directory containing --config)",
    )
    build.add_argument(
        "--manifest",
        type=Path,
        help="where to write the link manifest (default: <out>.manifest.json "
        "beside --out); it is never written inside --out, which is published",
    )
    build.add_argument(
        "--assets-inventory",
        type=Path,
        help="where to write the published-file inventory (default: "
        "<out>.assets.json beside --out); it is never written inside --out, "
        "which is published",
    )
    build.add_argument(
        "--gated-out",
        type=Path,
        help="directory for the gated media kit page; required when the kit has "
        "gated content. It must be outside --out: it is never published",
    )
    build.add_argument(
        "--numbers",
        type=Path,
        help="JSON file of platform counts (default: numbers.json beside the "
        "config, if it exists); read at build time, never published",
    )
    build.add_argument(
        "--measures-file",
        type=Path,
        help="verified kit-measures.json used to build the gated sponsor price "
        "table; must be outside --out",
    )
    build.add_argument(
        "--funnel-report",
        type=Path,
        help="floored funnel report JSON (from 'reach-around report --json', "
        "fixed window >= 30 days, country level only) used to build "
        "kit/funnel/index.html; must be outside --out",
    )
    build.add_argument(
        "--funnel-as-of",
        type=date.fromisoformat,
        help="explicit UTC as-of date (YYYY-MM-DD) for kit/funnel/index.html "
        "(default: window end date); requires --funnel-report",
    )
    serve = commands_parsers.add_parser(
        "serve", help="preview the site locally (loopback only)"
    )
    serve.add_argument("--config", type=Path, required=True, help="site config file")
    serve.add_argument("--host", default="127.0.0.1", help="loopback address to bind")
    serve.add_argument("--port", type=int, default=8000, help="port (default 8000)")
    serve.add_argument("--overrides", type=Path, help=_OVERRIDES_HELP)
    editor = commands_parsers.add_parser(
        "edit",
        help="edit the config in the browser (loopback only; never opens a browser)",
    )
    editor.add_argument("--config", type=Path, required=True, help="site config file")
    editor.add_argument(
        "--idle-minutes",
        type=_idle_minutes,
        default=30.0,
        help="stop after this many minutes without activity (default 30, at most 1440)",
    )
    editor.add_argument(
        "--allow-remote-images",
        action="store_true",
        help="let the preview load https images (default: only the page's own "
        "files and data: images, so the preview makes no network request)",
    )
    edit_cli.register(commands_parsers)
    for module in pkgutil.iter_modules(commands.__path__):
        importlib.import_module(f"{commands.__name__}.{module.name}").register(
            commands_parsers
        )
    return parser


def _serve(config_path: Path, host: str, port: int, overrides: Path | None) -> int:
    try:
        serve(config_path, host=host, port=port, overrides=overrides)
    except (PreviewError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def _sidecar_target(
    label: str, suffix: str, out_dir: Path, explicit: Path | None, config_path: Path
) -> Path:
    """Where a build side file goes; refuse one inside ``out_dir`` (published)."""
    out = out_dir.resolve()
    target = explicit if explicit is not None else out.parent / f"{out.name}{suffix}"
    resolved = target.resolve()
    if resolved == out or out in resolved.parents:
        raise ValueError(
            f"{label} path {target} is inside the output directory {out_dir}, "
            "which is published; choose a path outside it"
        )
    if resolved == config_path.resolve():
        raise ValueError(f"{label} path {target} is the config file")
    if resolved.is_dir():
        raise ValueError(f"{label} path {target} is a directory")
    return target


def _manifest_target(out_dir: Path, manifest: Path | None, config_path: Path) -> Path:
    """The manifest path; refuse one inside ``out_dir`` (it gets published)."""
    return _sidecar_target("manifest", ".manifest.json", out_dir, manifest, config_path)


def _inventory_target(
    out_dir: Path, inventory: Path | None, manifest: Path, config_path: Path
) -> Path:
    """The inventory path, under the same rules as the manifest's."""
    target = _sidecar_target(
        "assets inventory", ".assets.json", out_dir, inventory, config_path
    )
    if target.resolve() == manifest.resolve():
        raise ValueError(
            f"assets inventory path {target} is the manifest path; use two files"
        )
    return target


def _numbers_source(
    out_dir: Path, numbers: Path | None, config_path: Path
) -> Path | None:
    """The numbers file to read, or None; refuse one inside ``out_dir``."""
    explicit = numbers is not None
    path = numbers if numbers is not None else config_path.parent / "numbers.json"
    if not explicit and not os.path.lexists(path):
        return None
    out = out_dir.resolve()
    resolved = path.resolve()
    if resolved == out or out in resolved.parents:
        raise ValueError(
            f"numbers path {path} is inside the output directory {out_dir}, "
            "which is published; choose a path outside it"
        )
    if resolved == config_path.resolve():
        raise ValueError(f"numbers path {path} is the config file")
    return path


def _write_inventory(
    target: Path, inventory: dict[str, InventoryEntry], is_default: bool
) -> None:
    """Write the inventory. A default location that cannot be written is a warning.

    A container with a read-only root has nowhere beside ``--out`` to write, and
    callers written before the inventory existed do not pass the flag; the
    build must not fail for them. An explicit path that cannot be written fails.
    """
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(inventory_json(inventory), encoding="utf-8")
    except OSError as exc:
        if not is_default:
            raise
        print(
            f"warning: assets inventory not written to {target} ({exc.strerror}); "
            "pass --assets-inventory PATH to keep it",
            file=sys.stderr,
        )


def _gated_record(out_dir: Path, manifest: Path) -> Path:
    """Where the build remembers its gated directory: beside the manifest, which
    is already refused inside ``--out`` (published) and is a location the caller
    chose to be writable. By default that is beside ``--out``; a container with a
    read-only root passes ``--manifest`` to a mounted volume."""
    out = out_dir.resolve()
    return manifest.resolve().parent / f"{out.name}.gated.json"


def _check_gated_record(record: Path, gated_out: Path | None) -> None:
    """Refuse a build that would forget a gated page an earlier build wrote.

    The earlier build recorded where it put the page. A later build must name
    the same directory, so the page is rewritten or, when the kit no longer has
    gated content, removed; omitting the flag would leave it behind."""
    if not os.path.lexists(record):
        return
    try:
        recorded = json.loads(record.read_text(encoding="utf-8"))["gated_out"]
        if not isinstance(recorded, str):
            raise TypeError
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError(
            f"{record} exists but cannot be read; it records where an earlier "
            "build wrote the gated page. Check that directory, then delete the "
            "record and build again."
        ) from None
    if gated_out is None or os.path.realpath(gated_out) != os.path.realpath(recorded):
        raise ValueError(
            f"an earlier build wrote a gated page to {recorded}; pass "
            f"--gated-out {recorded} so it is updated or removed. If you moved "
            f"it on purpose, delete that page and {record}, then build again."
        )


def _update_gated_record(record: Path, gated_page: Path | None) -> None:
    if gated_page is None:
        # nothing to remove: do not touch a directory that may be read-only
        if os.path.lexists(record):
            record.unlink()
        return
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        json.dumps({"gated_out": str(gated_page.parent)}, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _build(
    config_path: Path,
    out_dir: Path,
    overrides: Path | None,
    manifest_path: Path | None = None,
    numbers_path: Path | None = None,
    inventory_path: Path | None = None,
    gated_out: Path | None = None,
    assets_dir: Path | None = None,
    measures_file: Path | None = None,
    funnel_report: Path | None = None,
    funnel_as_of: date | None = None,
) -> int:
    try:
        target = _manifest_target(out_dir, manifest_path, config_path)
        inventory_target = _inventory_target(
            out_dir, inventory_path, target, config_path
        )
        source = _numbers_source(out_dir, numbers_path, config_path)
        record = _gated_record(out_dir, target)
        _check_gated_record(record, gated_out)
        config = feed_kit(
            load_site_config(config_path),
            config_path,
            numbers_path,
            datetime.now(UTC).date(),
            published=out_dir,
        )
        # Collected insight figures replace typed analytics values (#1257).
        config, collected_notes = feed_collected(
            config, config_path, datetime.now(UTC).date(), published=out_dir
        )
        for note in collected_notes:
            print(f"warning: {note}", file=sys.stderr)
        config = feed_youtube(config, config_path, published=out_dir)
        numbers: Numbers | None = None
        if source is not None:
            numbers = load_numbers(source)
            unknown = numbers.unknown_keys(config)
            if unknown:
                print(
                    f"warning: {len(unknown)} key(s) in {source} match no platform "
                    "and were ignored",
                    file=sys.stderr,
                )
        imported: ImportedHistory | None = None
        imported_file = imported_source(config, config_path)
        if imported_file is not None:
            imported = load_imported(imported_file)
        today = today_in(config.timezone, datetime.now(UTC))
        manifest = build_site(
            config,
            out_dir,
            today=today,
            protect=[config_path],
            overrides=overrides,
            assets_dir=assets_dir if assets_dir is not None else config_path.parent,
            numbers=numbers,
            gated_out=gated_out,
            number_day=datetime.now(UTC).date(),
            imported=imported,
            measures_file=measures_file,
            funnel_report=funnel_report,
            funnel_as_of=funnel_as_of,
        )
        for warning in manifest.warnings:
            print(f"warning: {warning}", file=sys.stderr)
        _update_gated_record(record, manifest.gated_page)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(manifest_json(manifest), encoding="utf-8")
        _write_inventory(inventory_target, manifest.inventory, inventory_path is None)
    except (ConfigError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except TemplateError as exc:
        # a refused or broken override template (for example a sandbox
        # violation): report it on one line, never a traceback
        message = " ".join(str(exc).split())
        print(f"error: template problem: {message}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    # The sink token leaves the environment before anything else runs, so a
    # bad option or any early exit cannot leave it behind. It is held privately
    # for the sink; a run that does not use the sink simply drops it.
    # It lives in a holder with a permanently hidden repr, so no frame an
    # argument error can reach has a plain string for it.
    held = TokenHolder(os.environ.pop(DOPPLER_TOKEN_ENV, ""))
    try:
        return _main(argv, held)
    finally:
        held.clear()
        os.environ.pop(DOPPLER_TOKEN_ENV, None)


def _main(argv: list[str] | None, held_token: TokenHolder) -> int:
    parser = _parser()
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    args.doppler_held_token = held_token
    if args.version:
        print(f"reach-around {__version__}")
        return 0
    if args.command == "build":
        return _build(
            args.config,
            args.out,
            args.overrides,
            args.manifest,
            args.numbers,
            args.assets_inventory,
            args.gated_out,
            args.assets_dir,
            args.measures_file,
            args.funnel_report,
            args.funnel_as_of,
        )
    if args.command == "serve":
        return _serve(args.config, args.host, args.port, args.overrides)
    if args.command == "edit":
        return run_editor(
            args.config,
            idle_minutes=args.idle_minutes,
            allow_remote_images=args.allow_remote_images,
        )
    if args.command in edit_cli.COMMANDS:
        return edit_cli.run(args)
    func = getattr(args, "func", None)
    if func is not None:
        return int(func(args))
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
