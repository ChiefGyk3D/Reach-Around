# SPDX-License-Identifier: Apache-2.0
"""A small record of history writes whose numbers file may not have followed.

History is written before the status and numbers files. If a later write fails,
the history already holds the first value of that UTC day while the numbers file
still shows the old one. A retry the same day would then keep the first history
value (one value per day) and write a different number. To keep both sides in
step, the run ids of every attempt are listed in ``.<numbers file>.pending``
before history is touched and the file is removed once the numbers file is
written. The next run reads it and, for a day that an interrupted attempt
already recorded with another value, appends a correction instead of leaving the
old value standing.

Only run ids and settled day keys (platform, metric, UTC day, source) are stored
(no values). Held under the same lock as the run.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from reach_around.config.numbers import MAX_NUMBERS_BYTES, NumbersEntry
from reach_around.counts.files import utc_stamp, write_atomic
from reach_around.counts.history import (
    PRIVATE_PROVIDERS,
    History,
    HistoryError,
    Record,
)

DayKey = tuple[str, str, str, str]

MAX_IDS = 16
MAX_SETTLED = 64
MAX_BYTES = 4096
MAX_DIR_ENTRIES = 10_000
_NUMBERS_METRICS = frozenset({"followers", "subscribers", "members"})
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SETTLED = re.compile(
    r"^settled ([a-z0-9][a-z0-9-]{0,39}) "
    r"(followers|subscribers|members) "
    r"(\d{4}-\d{2}-\d{2}) "
    r"(api|hand_kept)$"
)
CORRECTION_NOTE = "replaces the value of an interrupted run; the later fetch stands"


def pending_path(numbers: Path) -> Path:
    return numbers.with_name(f".{numbers.name}.pending")


class PendingError(HistoryError):
    """The pending note is there but cannot be trusted. Never quotes content.

    The note is left exactly as it is (nothing is deleted or rewritten), so no
    information is lost; a person inspects or removes it and runs again.
    """


_UNUSABLE = (
    "the pending note next to the numbers file cannot be read or is not valid; "
    "it was left as it is; inspect or remove it, then run again"
)
_FULL = (
    "the pending note already lists the most unfinished attempts it can hold; "
    "it was left as it is; check that history matches the numbers file, remove "
    "the note, then run again"
)
_EXPECT = re.compile(r"^expect ([0-9a-f]{64})$")
_BASE = re.compile(r"^base (none|[0-9a-f]{1,32}(?::[0-9a-f]{1,32}){3})$")
_NONCE = re.compile(r"^nonce ([0-9a-f]{32})$")


@dataclass(frozen=True)
class Note:
    ids: list[str]
    base: str | None  # identity of the numbers file when the latest run began
    expect: str | None = None  # digest of the text that run was about to write
    nonce: str | None = None  # names this very note; only its writer removes it
    settled: tuple[DayKey, ...] = ()


def _valid_day(day: str) -> bool:
    try:
        date.fromisoformat(day)
    except ValueError:
        return False
    return True


def _read_exactly(fd: int, limit: int) -> bytes | None:
    """The whole regular file behind ``fd``, or ``None`` if it is not one, is
    over ``limit`` bytes, or changed size while it was read.

    Reads in a loop until the size ``fstat`` reported (one ``os.read`` may
    return less) and then requires end of file, so a short read is never taken
    for the whole file.
    """
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        return None
    chunks: list[bytes] = []
    total = 0
    while total < info.st_size:
        chunk = os.read(fd, info.st_size - total)
        if not chunk:
            return None  # shorter than it was a moment ago
        chunks.append(chunk)
        total += len(chunk)
    if os.read(fd, 1):
        return None  # longer than it was a moment ago
    return b"".join(chunks)


def read_note(path: Path) -> Note:
    """The note; empty only when there is no note. Anything else unusable raises.

    An absent note is the only state that means "nothing pending". A note that
    cannot be opened or read, is not a regular file, is too large, is not
    ASCII, or holds a line that is neither a run id nor the digest line raises
    ``PendingError`` so the run stops before history or the note is touched.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return Note([], None)
    except OSError:
        raise PendingError(_UNUSABLE) from None
    try:
        raw = _read_exactly(fd, MAX_BYTES)
    except OSError:
        raise PendingError(_UNUSABLE) from None
    finally:
        os.close(fd)
    if not raw:
        raise PendingError(_UNUSABLE)
    try:
        lines = raw.decode("ascii").splitlines()
    except UnicodeDecodeError:
        raise PendingError(_UNUSABLE) from None
    ids: list[str] = []
    settled: list[DayKey] = []
    seen_settled: set[DayKey] = set()
    base: str | None = None
    expect: str | None = None
    nonce: str | None = None
    for line in lines:
        found = _BASE.fullmatch(line)
        wanted = _EXPECT.fullmatch(line)
        named = _NONCE.fullmatch(line)
        done = _SETTLED.fullmatch(line)
        if found is not None and base is None:
            base = found.group(1)
        elif wanted is not None and expect is None:
            expect = wanted.group(1)
        elif named is not None and nonce is None:
            nonce = named.group(1)
        elif done is not None:
            key: DayKey = (
                done.group(1),
                done.group(2),
                done.group(3),
                done.group(4),
            )
            if not _valid_day(key[2]) or key in seen_settled:
                raise PendingError(_UNUSABLE)
            seen_settled.add(key)
            settled.append(key)
        elif _ID.fullmatch(line):
            ids.append(line)
        else:
            raise PendingError(_UNUSABLE)
    if len(ids) > MAX_IDS or len(settled) > MAX_SETTLED or (settled and not ids):
        raise PendingError(_UNUSABLE)
    return Note(ids, base, expect, nonce, tuple(settled))


def read_pending(path: Path) -> list[str]:
    """The run ids listed, oldest first; raises ``PendingError`` if unusable."""
    return read_note(path).ids


def _identity_of(info: os.stat_result) -> str:
    parts = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
    return ":".join(f"{part:x}" for part in parts)


def numbers_identity(numbers: Path) -> str:
    """Which file the numbers path is right now, or ``none`` when absent.

    Device, inode, modification time (ns) and size of the file itself (nothing is
    read, no link followed). Every successful numbers write is a temp file
    renamed over the old one, so it is a new file with a new identity even when
    its bytes equal the old ones; a content digest cannot tell those apart.
    """
    try:
        return _identity_of(os.lstat(numbers))
    except FileNotFoundError:
        return "none"


def content_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _numbers_state(numbers: Path) -> tuple[str, str | None]:
    """Identity and content digest of ONE open numbers file.

    The file is opened once (no link followed) and both are taken from that
    descriptor, so they describe the same file even if the path is swapped
    meanwhile. The digest is ``None`` when the file is absent, not a plain file,
    too large or changed while read (then it cannot be the file a run wrote).
    """
    try:
        fd = os.open(numbers, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return "none", None
    except OSError:
        return numbers_identity(numbers), None
    try:
        identity = _identity_of(os.fstat(fd))
        try:
            data = _read_exactly(fd, MAX_NUMBERS_BYTES)
        except OSError:
            return identity, None
    finally:
        os.close(fd)
    if data is None:
        return identity, None
    return identity, hashlib.sha256(data).hexdigest()


def live_ids(note: Note, numbers: Path) -> list[str]:
    """The ids whose numbers write may not have happened.

    A run is shown to have committed only when ONE numbers file now holds exactly
    the text that run was about to write (``expect``, a digest) AND is a
    different file than when the run began (``base``, its identity; this
    separates a rewrite of identical bytes from an untouched file). Identity and
    digest come from one open descriptor. A file restored by other means (a
    checkout, a copy of an older version) holds other content, so it proves
    nothing and the ids stay pending.
    """
    if note.base is None or note.expect is None:
        return note.ids
    identity, digest = _numbers_state(numbers)
    if note.base != identity and note.expect == digest:
        return []
    return note.ids


def _render(
    ids: Sequence[str],
    base: str | None,
    expect: str | None,
    nonce: str,
    settled: Sequence[DayKey] = (),
) -> str:
    unique_settled = tuple(sorted(set(settled)))
    if len(unique_settled) > MAX_SETTLED:
        raise PendingError(_FULL)
    lines = list(ids)
    for platform, metric, day, source in unique_settled:
        line = f"settled {platform} {metric} {day} {source}"
        if _SETTLED.fullmatch(line) is None or not _valid_day(day):
            raise PendingError(_UNUSABLE)
        lines.append(line)
    if base is not None:
        lines.append(f"base {base}")
        if expect is not None:
            lines.append(f"expect {expect}")
    lines.append(f"nonce {nonce}")
    text = "\n".join(lines) + "\n"
    if len(text.encode("ascii")) > MAX_BYTES:
        raise PendingError(_FULL)
    return text


def mark_pending(
    path: Path,
    ids: Sequence[str],
    run_id: str,
    base: str | None = None,
    expect: str | None = None,
    *,
    settled: Sequence[DayKey] = (),
) -> str:
    """List ``run_id`` after the ids already pending; returns the note's nonce.

    The nonce is written into the note; ``clear_pending`` and ``withdraw_pending``
    act only on a note that still carries it. Raises ``OSError``.

    Raises ``PendingError`` when the list would pass ``MAX_IDS`` or the note's
    size cap: an id is never dropped to make room (it may be the only one that
    can be corrected), so the run stops and the note is left as it is.
    """
    if len(ids) + 1 > MAX_IDS:
        raise PendingError(_FULL)
    nonce = secrets.token_hex(16)
    write_atomic(path, _render([*ids, run_id], base, expect, nonce, settled))
    return nonce


_STRANDED = (
    "a note set aside next to the numbers file (a '.take' file) was left behind "
    "by an interrupted or conflicting run; it may list unfinished runs; inspect "
    "it, merge or remove it, then run again"
)
_TOO_MANY_ENTRIES = (
    "the output folder has too many entries to inspect for stranded notes; "
    "clean up the folder, then run again"
)


def _take_names(path: Path) -> list[Path]:
    prefix = f"{path.name}."
    found: list[Path] = []
    seen = 0
    with os.scandir(path.parent) as entries:
        for entry in entries:
            seen += 1
            if seen > MAX_DIR_ENTRIES:
                raise PendingError(_TOO_MANY_ENTRIES)
            if entry.name.startswith(prefix) and entry.name.endswith(".take"):
                found.append(path.parent / entry.name)
                return found
    return found


def require_no_stranded(path: Path) -> None:
    """Refuse to go on while a set-aside note is lying next to the pending note.

    A note moved aside under a ``.take`` name is never read by anything else, so
    its ids would be lost without a trace. Leaving one behind (a crash, or a
    second note that appeared while it was set aside) therefore blocks every
    later run until a person has looked at it. Raises ``PendingError``.
    """
    try:
        found = _take_names(path)
    except OSError:
        raise PendingError(_UNUSABLE) from None
    if found:
        raise PendingError(_STRANDED)


def _set_aside(path: Path) -> Path:
    return path.with_name(f"{path.name}.{secrets.token_hex(8)}.take")


def _take(path: Path, nonce: str) -> Path | None:
    """Take the note at ``path`` out of the way if it is the one named ``nonce``.

    The name is renamed to a private ``.take`` name first (one atomic step that
    moves whatever is there), and only then read. A note that is not ours
    (another process put one in its place) is linked back and left alone; it is
    never deleted. If it cannot be linked back (a newer note already took the
    name) it stays under its ``.take`` name, which blocks every later run
    (``require_no_stranded``) so the ids in it cannot be lost quietly. Returns
    the private path of our note, ``None`` when there is no note, and raises
    ``PendingError`` for one that is not ours.
    """
    taken = _set_aside(path)
    try:
        os.rename(path, taken)
    except FileNotFoundError:
        return None
    try:
        mine = read_note(taken).nonce == nonce
    except PendingError:
        mine = False
    if mine:
        return taken
    try:
        os.link(taken, path, follow_symlinks=False)  # never replaces a new note
    except FileExistsError:
        raise PendingError(_STRANDED) from None  # kept as .take; blocks next run
    os.unlink(taken)
    raise PendingError(_UNUSABLE)


def clear_pending(path: Path, nonce: str) -> None:
    """Remove the note this run wrote (``nonce``); never another process's note."""
    taken = _take(path, nonce)
    if taken is not None:
        os.unlink(taken)


def _replace_taken(path: Path, taken: Path, text: str) -> None:
    """Install ``text`` in place of ``taken``, never replacing a foreign note."""
    fresh = path.with_name(f"{path.name}.{secrets.token_hex(8)}.new")
    write_atomic(fresh, text)
    try:
        os.link(fresh, path, follow_symlinks=False)
    except FileExistsError:
        os.rename(fresh, _set_aside(path))  # kept where the next run must look
        os.unlink(taken)
        raise PendingError(_STRANDED) from None
    except BaseException:
        os.unlink(fresh)  # our own note (taken) is still there to be found
        raise
    os.unlink(fresh)
    os.unlink(taken)


def retain_pending(
    path: Path,
    nonce: str,
    remaining: Sequence[str],
    *,
    settled: Sequence[DayKey] = (),
) -> None:
    """Replace the note this run wrote (``nonce``) with the unresolved prior ids.

    Acts only on the note carrying ``nonce``. When ``remaining`` is empty, the
    note is removed. Unresolved ids keep no base or expected digest, so a later
    run never mistakes this run's numbers write for a commit of those ids.
    """
    if not remaining:
        clear_pending(path, nonce)
        return
    text = _render(list(remaining), None, None, secrets.token_hex(16), settled)
    taken = _take(path, nonce)
    if taken is None:
        return
    _replace_taken(path, taken, text)


def withdraw_pending(path: Path, nonce: str, previous: Note) -> None:
    """Undo ``mark_pending`` after a failure that left history untouched.

    Puts back what the note held before this run listed itself (``previous``,
    with its own base, digest and settled day keys), or removes the note when it
    listed nothing live. Acts only on the note that carries ``nonce``. Our own
    note is kept until the previous one is installed; if another note took the
    name meanwhile the previous one is kept under a ``.take`` name (blocking,
    never silent).
    """
    text = (
        _render(
            previous.ids,
            previous.base,
            previous.expect,
            previous.nonce or "0" * 32,
            previous.settled,
        )
        if previous.ids
        else None
    )
    taken = _take(path, nonce)
    if taken is None:
        return
    if text is None:
        os.unlink(taken)
        return
    _replace_taken(path, taken, text)


def _numbers_source(entry: NumbersEntry) -> str:
    return "api" if entry.source == "api" else "hand_kept"


def _consistent_with_numbers(item: Record, numbers: Mapping[str, NumbersEntry]) -> bool:
    """True when ``numbers`` already proves ``item`` is consistent or superseded."""
    entry = numbers.get(item.platform)
    if entry is None:
        return False
    if _numbers_source(entry) != item.source:
        return False
    entry_day = utc_stamp(entry.as_of)[:10]
    item_day = item.as_of_utc[:10]
    if entry_day == item_day:
        return entry.count == item.value
    return entry_day > item_day


def _pending_state(
    history: History,
    ids: Sequence[str],
) -> tuple[dict[DayKey, Record], dict[DayKey, str], dict[DayKey, set[str]]]:
    wanted = set(ids)
    standing: dict[DayKey, Record] = {}
    latest_owner: dict[DayKey, str] = {}
    all_owners: dict[DayKey, set[str]] = {}
    for item in history.records:
        standing[item.day_key] = item  # a later correction supersedes the record
        if item.run_id in wanted:
            latest_owner[item.day_key] = item.run_id
            all_owners.setdefault(item.day_key, set()).add(item.run_id)
    return standing, latest_owner, all_owners


def _is_numbers_record(item: Record) -> bool:
    return (
        item.api_provider not in PRIVATE_PROVIDERS
        and item.metric in _NUMBERS_METRICS
        and item.source in ("api", "hand_kept")
    )


def settled_days(
    history: History,
    ids: Sequence[str],
    numbers: Mapping[str, NumbersEntry] | None = None,
    *,
    settled: Sequence[DayKey] = (),
) -> tuple[DayKey, ...]:
    """Day keys owned by ``ids`` already proven settled by ``settled`` or
    ``numbers``."""
    if not ids:
        return ()
    already = set(settled)
    standing, latest_owner, _ = _pending_state(history, ids)
    proven: list[DayKey] = []
    for day_key in latest_owner:
        item = standing[day_key]
        if not _is_numbers_record(item):
            continue
        if day_key in already or (
            numbers is not None and _consistent_with_numbers(item, numbers)
        ):
            proven.append(day_key)
    return tuple(sorted(proven))


def resolve_pending(
    history: History,
    ids: Sequence[str],
    records: Sequence[Record],
    numbers: Mapping[str, NumbersEntry] | None = None,
    *,
    settled: Sequence[DayKey] = (),
    prior_numbers: Mapping[str, NumbersEntry] | None = None,
) -> tuple[list[str], tuple[DayKey, ...]]:
    """The unresolved prior run ids and the settled day keys they still touch.

    A day key touched by a pending run id stays owned by that pending id even
    when a later correction carries another run id, and is checked against its
    current standing value. It is resolved when it was already recorded as
    settled, when ``prior_numbers`` already matched its standing value, when
    this run reconciles it (consistent with ``numbers`` when supplied), or when
    ``numbers`` already publishes a consistent or newer entry for that platform
    and source. Private analytics records have no entry in ``numbers.json`` and
    do not keep an id pending on their own.
    """
    if not ids:
        return [], ()
    already = set(settled)
    standing, latest_owner, all_owners = _pending_state(history, ids)
    reconciled = {r.day_key: r for r in records if r.type in ("record", "correction")}
    still_open: set[str] = set()
    done_days: set[DayKey] = set()
    for day_key, owner_id in latest_owner.items():
        item = standing[day_key]
        if not _is_numbers_record(item):
            continue
        if day_key in already or (
            prior_numbers is not None and _consistent_with_numbers(item, prior_numbers)
        ):
            done_days.add(day_key)
            continue
        proposed = reconciled.get(day_key)
        if proposed is not None:
            if numbers is None or _consistent_with_numbers(proposed, numbers):
                done_days.add(day_key)
                continue
        elif numbers is not None and _consistent_with_numbers(item, numbers):
            done_days.add(day_key)
            continue
        still_open.add(owner_id)
    remaining = [run_id for run_id in ids if run_id in still_open]
    if not remaining:
        return [], ()
    remaining_set = set(remaining)
    kept_settled = tuple(
        sorted(day_key for day_key in done_days if all_owners[day_key] & remaining_set)
    )
    return remaining, kept_settled


def unresolved_ids(
    history: History,
    ids: Sequence[str],
    records: Sequence[Record],
    numbers: Mapping[str, NumbersEntry] | None = None,
    *,
    settled: Sequence[DayKey] = (),
    prior_numbers: Mapping[str, NumbersEntry] | None = None,
) -> list[str]:
    """The prior pending run ids that still own an unverified standing day key."""
    return resolve_pending(
        history,
        ids,
        records,
        numbers,
        settled=settled,
        prior_numbers=prior_numbers,
    )[0]


def reconcile(
    history: History,
    ids: Sequence[str],
    records: Sequence[Record],
    *,
    numbers: Mapping[str, NumbersEntry] | None = None,
    settled: Sequence[DayKey] = (),
) -> list[Record]:
    """Turn a record whose day an interrupted run recorded differently into a
    correction of that record. A day key already marked settled or consistent
    with ``numbers`` is left alone so its standing value is not overwritten.
    Everything else is returned as it is."""
    if not ids:
        return list(records)
    wanted = set(ids)
    already_settled = set(settled)
    standing: dict[DayKey, Record] = {}
    pending_days: set[DayKey] = set()
    originals: dict[DayKey, Record] = {}
    for item in history.records:
        standing[item.day_key] = item  # a later correction supersedes the record
        if item.type == "record":
            originals[item.day_key] = item
        if item.run_id in wanted:
            pending_days.add(item.day_key)
    out: list[Record] = []
    for new in records:
        if (
            new.type != "record"
            or new.day_key not in pending_days
            or new.day_key in already_settled
        ):
            out.append(new)
            continue
        old = standing[new.day_key]
        if old.value == new.value or (
            numbers is not None and _consistent_with_numbers(old, numbers)
        ):
            out.append(new)
            continue
        first = originals[new.day_key]
        out.append(
            Record(
                platform=first.platform,
                metric=first.metric,
                value=new.value,
                as_of_utc=first.as_of_utc,
                source=first.source,
                run_id=new.run_id,
                note=CORRECTION_NOTE,
                era=first.era,
                type="correction",
                api_provider=first.api_provider,
            )
        )
    return out
