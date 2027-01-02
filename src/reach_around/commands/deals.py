# SPDX-License-Identifier: Apache-2.0
"""Local owner-side sponsor pipeline commands."""

from __future__ import annotations

import argparse
import re
import sqlite3
import struct
import sys
from datetime import UTC, date, datetime
from pathlib import Path

from reach_around.config import ConfigError, load_site_config
from reach_around.kit.output import OutputError, confine_out_dir, write_private
from reach_around.sponsor.deals import Lead, QuoteRef, Stage
from reach_around.sponsor.deals_store import (
    DealSchemaError,
    DealStore,
    SequenceExhausted,
    StaleClaim,
)
from reach_around.sponsor.notify import (
    AmbiguousDelivery,
    DeliveryError,
    PushoverSettings,
    PushoverTransport,
    notify_due,
)
from reach_around.sponsor.pull import PullError, PullSettings, pull_quotes


def _run(args: argparse.Namespace) -> int:
    try:
        config = load_site_config(args.config)
        settings = config.deals
        if settings is None or not settings.enabled:
            raise ValueError("deals is not enabled")
        if settings.store_path is None:
            raise ValueError("deals requires a store path")
        path = Path(settings.store_path)
        # Build destinations and the assets root are CLI arguments, not config
        # settings; builds reject their overlap with the store in the other direction.
        try:
            confine_out_dir(path.parent, [args.config.absolute().parent])
        except OutputError as exc:
            labels = {
                "protected": "directory is inside the config directory",
                "git": "directory is inside a git work tree",
                "symlink": "path crosses a symlink",
                "owner": "directory is not owned by the current user",
                "writable": "directory is group or world writable",
            }
            if exc.reason in labels:
                print(
                    f"error: deal store refused: {labels[exc.reason]}", file=sys.stderr
                )
                return 2
            raise
        now = datetime.now(UTC)
        today = now.date()
        with DealStore(path, clock=lambda: today) as store:
            command = args.deals_command
            if command == "add":
                store.put(
                    "lead", Lead(args.id, args.brand, args.category, Stage.NEW, today)
                )
            elif command == "move":
                store.move_stage(args.id, Stage(args.stage), today)
            elif command == "quote-sent":
                with store.db.transaction(immediate=True):
                    if any(record.id == args.id for record in store.records("quote")):
                        raise ValueError("quote already exists")
                    store.move_stage(args.lead_id, Stage.QUOTED, today)
                    store.put(
                        "quote",
                        QuoteRef(args.id, args.lead_id, date.fromisoformat(args.date)),
                    )
            elif command in ("due", "notify"):
                store.refresh()
                for summary in store.due(now):
                    print(summary)
                if command == "notify" and not args.dry_run:
                    notify_due(
                        store,
                        PushoverTransport(
                            PushoverSettings(
                                settings.pushover_token_env, settings.pushover_user_env
                            )
                        ),
                        now,
                    )
            elif command == "export":
                data = (
                    store.export_json() if args.format == "json" else store.export_csv()
                )
                write_private(
                    args.out.parent,
                    args.out.name,
                    data.encode(),
                    overwrite=args.overwrite,
                    pattern=re.compile(
                        r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(?:json|csv)"
                    ),
                )
            elif command == "backup":
                store.backup(args.out.parent, args.out.name, overwrite=args.overwrite)
            elif command == "restore":
                try:
                    store.restore(args.input)
                except (OverflowError, struct.error):
                    print(
                        "error: deal store refused: backup could not be restored",
                        file=sys.stderr,
                    )
                    return 2
            elif command == "release":
                if not args.force:
                    raise ValueError("release requires --force")
                store.release_claim(date.fromisoformat(args.date), force=True)
            elif command == "pull":
                result = pull_quotes(
                    store,
                    PullSettings(args.endpoint, args.token_env),
                    execute=args.apply,
                    now=now,
                )
                mode = "applied" if args.apply else "dry-run"
                print(
                    f"deals pull ({mode}): fetched={result.fetched} "
                    f"imported={result.imported} deleted={result.deleted} "
                    f"verified={result.verified} has_more={result.has_more}"
                )
        return 0
    except DealSchemaError as exc:
        labels = {
            "newer": "store schema is newer than this version",
            "orphan": "backup has an orphaned reference",
            "active quotes": "backup has more than one active quote",
            "delivery": "backup has an invalid delivery record",
            "sequence": "backup has an invalid sequence",
            "colliding sequences": "backup has colliding sequences",
        }
        label = labels.get(str(exc), "store schema version is not supported")
        print(f"error: deal store refused: {label}", file=sys.stderr)
        return 2
    except SequenceExhausted:
        print(
            "error: deal store refused: sequence counter is exhausted", file=sys.stderr
        )
        return 2
    except sqlite3.Error as exc:
        if isinstance(exc, sqlite3.OperationalError) and exc.sqlite_errorcode in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            print("error: deal store refused: store is locked", file=sys.stderr)
            return 2
        print(
            "error: deal store refused: store is not a readable database",
            file=sys.stderr,
        )
        return 2
    except (AmbiguousDelivery, StaleClaim):
        print("error: delivery outcome unknown; claim kept", file=sys.stderr)
        return 3
    except (OSError, MemoryError):
        print("error: deal store refused: store could not be opened", file=sys.stderr)
        return 2
    except (ConfigError, ValueError, DeliveryError, PullError):
        print("error: deal operation refused", file=sys.stderr)
        return 2


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("deals", help="manage the local sponsor pipeline")
    actions = parser.add_subparsers(dest="deals_command", required=True)
    for name in (
        "add",
        "move",
        "quote-sent",
        "due",
        "notify",
        "export",
        "backup",
        "restore",
        "release",
        "pull",
    ):
        action = actions.add_parser(name)
        action.add_argument("--config", type=Path, required=True)
        if name == "add":
            action.add_argument("--id", required=True)
            action.add_argument("--brand", required=True)
            action.add_argument("--category", required=True)
        if name == "move":
            action.add_argument("--id", required=True)
            action.add_argument(
                "--stage", choices=[stage.value for stage in Stage], required=True
            )
        if name == "quote-sent":
            action.add_argument("--id", required=True)
            action.add_argument("--lead-id", required=True)
            action.add_argument("--date", required=True)
        if name == "notify":
            action.add_argument("--dry-run", action="store_true")
        if name in ("backup", "export"):
            action.add_argument("--out", type=Path, required=True)
            action.add_argument("--overwrite", action="store_true")
        if name == "export":
            action.add_argument("--format", choices=("json", "csv"), required=True)
        if name == "restore":
            action.add_argument("--input", type=Path, required=True)
        if name == "release":
            action.add_argument("--date", required=True)
            action.add_argument("--force", action="store_true")
        if name == "pull":
            action.add_argument("--endpoint", required=True)
            action.add_argument("--token-env", default="QUOTE_ADMIN_TOKEN")
            action.add_argument("--apply", action="store_true")
    parser.set_defaults(func=_run)
