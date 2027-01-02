# SPDX-License-Identifier: Apache-2.0
"""Render the full private media kit to a PDF, offline and reproducibly.

Pipeline (``build_kit_pdf``):

1. ``stage_page`` turns the gated page into a sealed, self-contained document
   (``reach_around.kit.stage``): allowlisted markup, inlined local CSS, embedded
   local images, a Content-Security-Policy that forbids every load.
2. A renderer prints it in an owner-only work directory that is removed on every
   exit path. The shipped renderer runs headless Chromium (no Python dependency:
   the browser the visual tests already use, ``RA_CHROMIUM``). Browser flags
   disable DNS, proxy traffic, background networking and JavaScript as layered
   defenses. The PDF commands require a network namespace,
   which is the actual network cutoff.
3. ``scrub_pdf`` rewrites the Info dictionary in place to a fixed form (title,
   the producer string ``Reach Around`` and the creation date you give), so the
   same inputs give the same bytes. No author, creator, browser version or
   modification time is kept, and the file is checked for the leftovers.
4. The text is extracted (``reach_around.kit.pdftext``) and searched: the build
   fails if any field the config marks private or not-for-PDF is in it, and if
   any configured gated text is missing (a stale staging directory, or text the
   renderer lost).
5. ``reach_around.kit.output`` writes the file, owner-only, into a confined
   directory.

The public half (``build_public_kit_pdf``, ``kit pdf --public``) runs the same
steps on the page the site publishes, with the gate box dropped, a "Valid as of"
line added and a wider leak search (every gated value). Both go through ``_print``.

The size and page caps are ``MAX_PDF_BYTES`` and ``MAX_PAGES``.
"""

from __future__ import annotations

import contextlib
import fcntl
import getpass
import os
import re
import resource
import selectors
import shutil
import signal
import stat as stat_module
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from types import FrameType
from typing import Any, Literal, NoReturn

from reach_around.config.blocks import platform_name
from reach_around.config.channels import PEOPLE_KEYS
from reach_around.config.cutover import cutover_label, live_since, utc_today
from reach_around.config.engagement import percent_text
from reach_around.config.imported_history import ImportedHistory, expected_text
from reach_around.config.kit import (
    DISPLAY_POLICY,
    KitConfig,
    enforce_display_policy,
    pdf_excluded_values,
    policy_fingerprint,
    summary_total,
)
from reach_around.config.measures import (
    REGISTRY,
    Measure,
    compile_measures,
    visible,
)
from reach_around.config.models import SiteConfig
from reach_around.config.numbers import Numbers, source_platforms
from reach_around.config.trust import (
    LEGEND_HEADING,
    LEGEND_SENTENCES,
    LEGEND_SENTENCES_GATED,
    demographic_trust,
)
from reach_around.funnel.floor import shown_count
from reach_around.kit.binding import (
    BINDING_FILE,
    AnchoredReadError,
    GatedLockError,
    check_no_pending_commit,
    gated_lock,
    read_anchored,
    read_binding,
    require_absent,
    rows_digest,
    sha256_text,
)
from reach_around.kit.output import check_name, confine_out_dir, write_private
from reach_around.kit.pdftext import PdfTextError, extract_pages
from reach_around.kit.stage import MAX_PAGE_BYTES, stage_page, valid_as_of_text
from reach_around.site.kit import (
    GATED_FILE,
    GATED_POLICY_FILE,
    GUARD_MIN_LENGTH,
    POLICY_FILE,
    _analytics_rows,
    _case_rows,
    _change_text,
    _community,
    _compact_number,
    _engagement_rows,
    _gated_strings,
    _imported_block,
    _is_stale,
    _metric_rows,
    _post_trust,
    _public_values,
    _total,
    audience_bases,
    canonical,
    demographic_withheld,
    has_sponsor_section,
    live_block,
    platform_counts,
    section_cards,
    share_url,
    text_fields,
)
from reach_around.sponsor.price_table import (
    PRICE_TABLE_FILE,
    PriceTable,
    PriceTableError,
    build_price_table,
    load_price_table,
    price_table_leak_strings,
    sponsor_section_view,
)

OUT_OF_DATE = "(out of date)"
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_PAGES = 60
RENDER_TIMEOUT = 120
PRODUCER = "Reach Around"
TITLE_MAX = 120

WORKDIR_PREFIX = "ra-pdf-"
STALE_WORKDIR_SECONDS = 60
# A build removes at most 16 dead directories and opens at most 256 of the
# qualifying ones (real, ours, owner-only, old enough: decided from the listing,
# so entries that cannot qualify cost nothing), oldest first, out of at most 4096
# collected, and it lists at most 20000 names; a cap hit gives a warning. A
# directory is emptied through its open descriptor within 10000 entries and 16
# levels; over that it is kept and reported.
SWEEP_LIST_LIMIT = 20000
SWEEP_CANDIDATE_LIMIT = 4096
SWEEP_INSPECT_LIMIT = 256
SWEEP_REMOVE_LIMIT = 16
SWEEP_ENTRY_LIMIT = 10000
SWEEP_DEPTH_LIMIT = 16
# test hook: called with the entry name after the lock is taken, before the removal
_after_workdir_lock: Callable[[str], None] | None = None
_before_final_rmdir: Callable[[str], None] | None = None

Isolation = Literal["off", "netns"]
Renderer = Callable[[str, Path], bytes]

# Words that belong to the gate form; a printed kit has none of them.
GATE_PHRASES = ("cf-turnstile", "challenges.cloudflare.com", "turnstile")


class PdfError(ValueError):
    """The PDF could not be made."""


class PdfLeakError(PdfError):
    """Private text was found in the rendered PDF; nothing was written."""


@dataclass(frozen=True)
class PdfResult:
    path: Path
    pages: int
    size: int


# --- the work directory --------------------------------------------------------


def _terminate(signum: int, frame: FrameType | None) -> NoReturn:
    raise SystemExit(143)


@contextlib.contextmanager
def private_workdir() -> Iterator[Path]:
    """An owner-only directory, removed on every exit path (an error, Ctrl-C,
    and SIGTERM, which is turned into an exit so the cleanup runs)."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    parent = tempfile.gettempdir()
    if runtime:
        info = os.stat(runtime) if os.path.isdir(runtime) else None
        if (
            info is not None
            and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077
        ):
            parent = runtime
    work = Path(tempfile.mkdtemp(prefix=WORKDIR_PREFIX, dir=parent))
    lock = _hold_workdir(work)
    previous = None
    with contextlib.suppress(ValueError):  # not the main thread: no handler
        previous = signal.signal(signal.SIGTERM, _terminate)
    problem = ""
    try:
        _remove_dead_workdirs(parent, keep=work)
        yield work
    except BaseException as exc:
        problem = _remove(work)
        if problem:
            exc.add_note(problem)  # the original error stays the one raised
        raise
    else:
        problem = _remove(work)
        if problem:
            raise PdfError(problem)
    finally:
        os.close(lock)
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def _hold_workdir(work: Path) -> int:
    """Lock the work directory for as long as this build lives. The lock dies
    with the process, even on SIGKILL, which is how a later build tells a dead
    build's directory from a running one."""
    fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        shutil.rmtree(work, ignore_errors=True)
        raise
    return fd


SWEEP_WARNING = (
    "kit pdf: stale work directory could not be removed; "
    "it is kept and retried by the next build"
)


SWEEP_LIMIT_WARNING = (
    "kit pdf: stale work directory sweep stopped at its limit; "
    "kept and retried by the next build"
)


def _warn(text: str) -> None:
    """Print one fixed line to stderr; a closed or failing stderr never fails
    the build."""
    try:
        print(text, file=sys.stderr)
    except Exception:  # noqa: BLE001 - the warning is best effort
        return


def _remove_dead_workdirs(parent: str, *, keep: Path) -> None:
    """Remove work directories a killed build (SIGKILL, power loss) left behind,
    which may hold an unscrubbed PDF. Housekeeping: nothing that goes wrong in
    here may fail the build in progress (an interrupt or exit still propagates),
    but nothing fails silently either: one fixed warning, no paths, is printed
    when an error happened or a directory was kept because it was not safe to
    remove."""
    try:
        outcome = _sweep(parent, keep)
    except Exception:  # noqa: BLE001 - housekeeping must never fail the build
        outcome = "unsafe"
    if outcome == "limit":
        _warn(SWEEP_LIMIT_WARNING)
    elif outcome == "unsafe":
        _warn(SWEEP_WARNING)


def _candidate(entry: os.DirEntry[str], now: float) -> float | None:
    """The directory's mtime if the entry could be a dead build's directory (a
    real directory, ours, owner-only, old enough), else None. Cheap: the stat
    comes with the listing, so entries that cannot qualify cost no open."""
    if not entry.name.startswith(WORKDIR_PREFIX) or entry.is_symlink():
        return None
    if not entry.is_dir(follow_symlinks=False):
        return None
    info = entry.stat(follow_symlinks=False)
    if (
        info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or now - info.st_mtime < STALE_WORKDIR_SECONDS
    ):
        return None
    return info.st_mtime


def _sweep(parent: str, keep: Path) -> str:
    """Sweep one parent. Returns "" (nothing to report), "unsafe" (a directory
    was kept because it was unsafe to remove) or "limit" (a scan cap was hit).

    Only an owner-private parent is swept: ours, no group or other access, not a
    link. In a shared parent (the sticky temporary directory) another user can
    plant entries, so nothing is touched there and a killed build's directory
    stays until its owner removes it."""
    if stat_module.S_ISLNK(os.lstat(parent).st_mode):
        return ""
    pfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        top = os.fstat(pfd)
        if top.st_uid != os.geteuid() or top.st_mode & 0o077:
            return ""
        parent_dev = top.st_dev
        now = time.time()
        found: list[tuple[float, str]] = []
        limit = False
        listed = 0
        with os.scandir(pfd) as entries:  # streamed, never the whole listing
            for entry in entries:
                listed += 1
                if listed > SWEEP_LIST_LIMIT:
                    limit = True
                    break
                mtime = _candidate(entry, now)
                if mtime is not None and entry.name != keep.name:
                    found.append((mtime, entry.name))
                    if len(found) >= SWEEP_CANDIDATE_LIMIT:
                        limit = True
                        break
        found.sort()  # oldest first: a live build's directory is younger
        if len(found) > SWEEP_INSPECT_LIMIT:
            limit = True  # some are not looked at this build; say so
        unsafe = False
        removed = 0
        for _, name in found[:SWEEP_INSPECT_LIMIT]:
            if removed >= SWEEP_REMOVE_LIMIT:
                break
            outcome = _remove_one(pfd, parent_dev, name)
            if outcome == "removed":
                removed += 1
            elif outcome == "unsafe":
                unsafe = True
        if limit:
            return "limit"
        return "unsafe" if unsafe else ""
    finally:
        os.close(pfd)


def _remove_one(pfd: int, parent_dev: int, name: str) -> str:
    """Remove one dead work directory: "removed", "busy" (a running build holds
    it, or it changed under us: normal) or "unsafe" (kept for a reason to report).
    The lock protects the inode that was opened, so the contents are removed
    through that open descriptor and never through a path; only the last step,
    ``rmdir`` of the name, uses the name, and it only succeeds on an empty
    directory, so a directory swapped in under the name survives."""
    info = os.lstat(name, dir_fd=pfd)
    if not stat_module.S_ISDIR(info.st_mode):
        return "busy"
    if info.st_dev != parent_dev:
        return "unsafe"  # a mount point
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pfd)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return "busy"  # a running build holds it
        held = os.fstat(fd)
        if (held.st_dev, held.st_ino) != (info.st_dev, info.st_ino):
            return "busy"
        if _after_workdir_lock is not None:
            _after_workdir_lock(name)
        if not _empty_dir(fd, held.st_dev, 0, [SWEEP_ENTRY_LIMIT]):
            return "unsafe"
        # the name must still be the directory that was locked and emptied; a
        # replacement (even an empty one) is kept. A process of the same user can
        # still race the last syscall: outside the threat model, since it already
        # has every file of ours. A non-empty replacement is refused by rmdir.
        again = os.lstat(name, dir_fd=pfd)
        if (again.st_dev, again.st_ino) != (held.st_dev, held.st_ino):
            return "unsafe"
        if _before_final_rmdir is not None:
            _before_final_rmdir(name)
        try:
            os.rmdir(name, dir_fd=pfd)
        except OSError:
            return "unsafe"  # not empty: the name is no longer the directory we emptied
        return "removed"
    finally:
        os.close(fd)


def _empty_dir(fd: int, device: int, depth: int, budget: list[int]) -> bool:
    """Delete everything inside the open directory ``fd``, relative to it only.
    False (with the rest kept) if it holds a mount point, nests deeper than
    SWEEP_DEPTH_LIMIT or has more than the entry budget."""
    if depth >= SWEEP_DEPTH_LIMIT:
        return False
    with os.scandir(fd) as entries:
        names = [entry.name for entry in entries]
    for name in names:
        budget[0] -= 1
        if budget[0] < 0:
            return False
        info = os.lstat(name, dir_fd=fd)
        if not stat_module.S_ISDIR(info.st_mode):
            os.unlink(name, dir_fd=fd)  # a file or a link: the link itself
            continue
        if info.st_dev != device:
            return False
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            opened = os.fstat(child)
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                return False
            if not _empty_dir(child, device, depth + 1, budget):
                return False
        finally:
            os.close(child)
        os.rmdir(name, dir_fd=fd)
    return True


def _remove(work: Path) -> str:
    """Delete the work directory; the problem text if that failed, else empty.
    A failure is never hidden: the unscrubbed PDF may still be in there."""
    try:
        shutil.rmtree(work)
    except OSError as exc:
        return (
            f"the work directory {work} could not be fully removed "
            f"({exc.strerror or exc}); it may hold the unscrubbed PDF, delete it"
        )
    return ""


# --- the browser ----------------------------------------------------------------


_BROWSER_TRUSTED_ROOTS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/opt")
_UNSHARE_TRUSTED_ROOTS = ("/usr", "/bin", "/sbin", "/lib")


def _trusted_system_binary(path: str, roots: tuple[str, ...]) -> bool:
    """Check both the named path and its resolved target and ancestors."""
    resolved = os.path.realpath(path)
    if not any(resolved.startswith(root + "/") for root in roots):
        return False
    try:
        for name in (path, resolved):
            target = os.stat(name)
            if (
                not stat_module.S_ISREG(target.st_mode)
                or target.st_uid != 0
                or target.st_mode & 0o022
                or not target.st_mode & 0o111
                or not os.access(name, os.X_OK)
            ):
                return False
            parent = Path(name).parent
            while True:
                info = parent.stat()
                if (
                    not stat_module.S_ISDIR(info.st_mode)
                    or info.st_uid != 0
                    or info.st_mode & 0o022
                ):
                    return False
                if parent == parent.parent:
                    break
                parent = parent.parent
    except OSError:
        return False
    return True


def _trusted_browser(path: str) -> bool:
    return _trusted_system_binary(path, _BROWSER_TRUSTED_ROOTS)


def _which_trusted_browser(name: str) -> Path | None:
    """Locate ``name`` on PATH, skipping relative or untrusted entries."""
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        candidate = os.path.join(entry, name)
        if _trusted_browser(candidate):
            return Path(candidate)
    return None


def find_chromium(explicit: Path | None) -> Path | None:
    """The browser binary: the given path, ``RA_CHROMIUM``, or a trusted one on PATH."""
    if explicit is not None:
        return explicit
    env = os.environ.get("RA_CHROMIUM")
    if env:
        return Path(env)
    for name in (
        "chromium",
        "chromium-browser",
        "google-chrome",
        "google-chrome-stable",
    ):
        found = _which_trusted_browser(name)
        if found is not None:
            return found
    return None


MAX_BROWSER_OUTPUT = 1024 * 1024  # bytes kept from each of stdout and stderr
_FSIZE_LIMIT = 256 * 1024 * 1024  # largest single file the browser may write
_TERM_GRACE = 2.0  # seconds between SIGTERM and SIGKILL for the process group
_PIPE_GRACE = 1.0  # seconds the pipes may stay open after the browser exits


def _limit_browser(cpu_seconds: int) -> None:  # pragma: no cover - child, pre-exec
    """Bounded CPU time (per process) and file size. Only setrlimit calls run
    here, after the fork; ``resource`` is imported at module level so the child
    does no import work. RLIMIT_AS and RLIMIT_NPROC are left alone on purpose:
    Chromium reserves large address ranges and starts many helper processes,
    and either limit makes it fail at startup."""
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 5))
    resource.setrlimit(resource.RLIMIT_FSIZE, (_FSIZE_LIMIT, _FSIZE_LIMIT))


def _signal_group(pgid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def _stop_group(proc: subprocess.Popen[bytes]) -> None:
    """End descendants in the browser's process group, then reap the child."""
    _signal_group(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=_TERM_GRACE)
    except subprocess.TimeoutExpired:
        pass
    _signal_group(proc.pid, signal.SIGKILL)
    proc.wait()


def _joined(kept: dict[int, list[bytes]], fds: list[int]) -> tuple[bytes, bytes]:
    return b"".join(kept[fds[0]]), b"".join(kept[fds[1]])


def _collect(
    proc: subprocess.Popen[bytes], deadline: float
) -> tuple[bool, bytes, bytes]:
    """Read both pipes with raw, non-blocking reads under an absolute deadline.

    Only the first MAX_BROWSER_OUTPUT bytes of each are kept; the rest is read
    and dropped. A descendant that left the session and still holds a pipe
    cannot stall this: once the browser itself has exited, the pipes get
    _PIPE_GRACE seconds to reach end of file and are then abandoned. Returns
    whether the deadline passed, then the kept stdout and stderr."""
    kept: dict[int, list[bytes]] = {}
    fds: list[int] = []
    room: dict[int, int] = {}
    with selectors.DefaultSelector() as sel:
        for stream in (proc.stdout, proc.stderr):
            if stream is None:
                raise PdfError("the browser output could not be read")
            fd = stream.fileno()
            fds.append(fd)
            os.set_blocking(fd, False)
            sel.register(fd, selectors.EVENT_READ)
            kept[fd], room[fd] = [], MAX_BROWSER_OUTPUT
        exit_at: float | None = None
        while sel.get_map():
            now = time.monotonic()
            if now >= deadline:
                return True, *_joined(kept, fds)
            if exit_at is None and proc.poll() is not None:
                exit_at = now + _PIPE_GRACE
            if exit_at is not None and now >= exit_at:
                return False, *_joined(kept, fds)
            wait = min(deadline, exit_at if exit_at is not None else deadline) - now
            for key, _ in sel.select(min(wait, 0.1)):
                fd = key.fd
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    continue
                except OSError:
                    chunk = b""
                if not chunk:
                    sel.unregister(fd)
                    continue
                take = chunk[: room[fd]]
                if take:
                    kept[fd].append(take)
                    room[fd] -= len(take)
        left = deadline - time.monotonic()
        try:
            proc.wait(timeout=max(left, 0))
        except subprocess.TimeoutExpired:
            return True, *_joined(kept, fds)
    return False, *_joined(kept, fds)


def _run_browser(
    command: list[str], *, env: dict[str, str], cwd: Path, timeout: int
) -> subprocess.CompletedProcess[bytes]:
    """Run the browser in its own session so timeout and failure signals reach
    descendants in its process group, with bounded output and file size.
    Descendants that call ``setsid()`` to leave the process group are only fully
    contained inside a PID namespace (``isolation='netns'`` uses ``unshare
    --pid --fork --kill-child``)."""
    cpu = max(60, timeout * 4)
    proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell, scrubbed environment
        command,
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        start_new_session=True,
        preexec_fn=lambda: _limit_browser(cpu),  # noqa: PLW1509 - setrlimit only
    )
    try:
        timed_out, out, err = _collect(proc, time.monotonic() + timeout)
    finally:
        _stop_group(proc)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    if timed_out:
        raise subprocess.TimeoutExpired(command, timeout)
    return subprocess.CompletedProcess(command, proc.returncode, out, err)


_UNSHARE_LOCATIONS = (
    "/usr/bin/unshare",
    "/bin/unshare",
    "/usr/sbin/unshare",
    "/sbin/unshare",
)


def _trusted_unshare(path: str) -> bool:
    """Check both the named path and its resolved target and ancestors."""
    return _trusted_system_binary(path, _UNSHARE_TRUSTED_ROOTS)


def _find_unshare() -> str:
    for path in _UNSHARE_LOCATIONS:
        if _trusted_unshare(path):
            return path
    raise PdfError("private PDF cannot be isolated: no trusted unshare program")


def chromium_renderer(
    binary: Path | None,
    *,
    isolation: Isolation,
    allow_networked_rendering: bool = False,
    timeout: int = RENDER_TIMEOUT,
) -> Renderer:
    """A renderer that prints the page with headless Chromium."""
    if isolation not in ("netns", "off"):
        raise PdfError("unknown renderer isolation mode")
    if isolation == "off" and not allow_networked_rendering:
        raise PdfError("networked rendering requires allow_networked_rendering=True")
    browser = find_chromium(binary)
    if browser is None:
        raise PdfError(
            "no Chromium found; install one, set RA_CHROMIUM, or pass --chromium"
        )

    if not os.path.dirname(str(browser)):
        found = _which_trusted_browser(str(browser))
        if found is None:
            raise PdfError("the configured Chromium could not be found")
        browser = found
    browser = Path(os.path.abspath(browser))

    def render(html: str, work: Path) -> bytes:
        page, out = work / "page.html", work / "out.pdf"
        for sub in ("profile", "home", "cache", "config"):
            (work / sub).mkdir(mode=0o700)
        page.write_text(html, encoding="utf-8")
        page.chmod(0o600)
        command = [
            str(browser),
            "--headless",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-sync",
            "--disable-javascript",
            "--host-resolver-rules=MAP * ~NOTFOUND",
            "--proxy-server=http://127.0.0.1:1",
            "--proxy-bypass-list=<-loopback>",
            f"--user-data-dir={work / 'profile'}",
            "--no-pdf-header-footer",
            # recent Chromium tags PDFs by default; the scrub refuses tagged output
            "--disable-pdf-tagging",
            f"--print-to-pdf={out}",
            page.as_uri(),
        ]
        if isolation == "netns":
            # a network and PID namespace of its own; the browser's own sandbox
            # needs namespaces it cannot nest here, so it is off in this mode only
            unshare = _find_unshare()
            command = [
                unshare,
                "--user",
                f"--map-user={os.getuid()}",
                "--net",
                "--pid",
                "--fork",
                "--kill-child",
                "--",
                command[0],
                "--no-sandbox",
                *command[1:],
            ]
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(work / "home"),
            "XDG_CACHE_HOME": str(work / "cache"),
            "XDG_CONFIG_HOME": str(work / "config"),
            "LANG": "C.UTF-8",
            "TZ": "UTC",
        }
        try:
            done = _run_browser(command, env=env, cwd=work, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise PdfError(f"the browser did not finish in {timeout} seconds") from exc
        except OSError as exc:
            raise PdfError(
                f"the browser could not be started ({exc.strerror})"
            ) from exc
        if done.returncode != 0 or not out.is_file():
            raise PdfError(
                f"the browser failed (exit {done.returncode}); check network namespace "
                "support or try a different --chromium"
            )
        if out.stat().st_size > MAX_PDF_BYTES:
            raise PdfError(f"the PDF is larger than {MAX_PDF_BYTES} bytes")
        return out.read_bytes()

    return render


# --- metadata scrub -------------------------------------------------------------

_LEFTOVERS = (
    b"HeadlessChrome",
    b"Mozilla",
    b"Skia",
    b"Chromium",
    b"/Creator",
    b"/ModDate",
    b"/Author",
    b"/Subject",
    b"/Keywords",
    b"/Metadata",
)


_HEX_ESCAPE = re.compile(rb"#[0-9A-Fa-f]{2}")
_PDF_WS = frozenset(b" \t\r\n\f\x00")
_PDF_DELIM = _PDF_WS | frozenset(b"/()<>[]{}%")
_XREF_ROW = re.compile(rb"(\d{10}) (\d{5}) ([nf])(?: \r\n| \n| \r|\r\n)")


def _skip_pdf_ws_and_comments(data: bytes, i: int, stop: int) -> int:
    while i < stop:
        ch = data[i]
        if ch in _PDF_WS:
            i += 1
        elif ch == 37:  # '%' comment
            nl = data.find(b"\n", i + 1, stop)
            cr = data.find(b"\r", i + 1, stop)
            ends = [p for p in (nl, cr) if p != -1]
            i = min(ends) + 1 if ends else stop
        else:
            break
    return i


def _skip_pdf_literal(data: bytes, i: int, stop: int) -> int:
    depth = 1
    i += 1
    while i < stop and depth > 0:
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
        raise PdfError("the PDF contains an unterminated literal string")
    return i


def _skip_pdf_hex(data: bytes, i: int, stop: int) -> int:
    end = data.find(b">", i + 1, stop)
    if end == -1:
        raise PdfError("the PDF contains an unterminated hex string")
    return end + 1


def _find_trailer_dict(data: bytes, xref: int) -> tuple[int, int] | None:
    """Locate the real ``trailer << ... >>`` dictionary starting from ``xref``
    using syntax-aware scanning so comments and strings cannot shadow it."""
    stop = len(data)
    i = xref
    dict_depth = 0
    while i < stop:
        i = _skip_pdf_ws_and_comments(data, i, stop)
        if i >= stop:
            break
        ch = data[i]
        if ch == 40:  # '('
            i = _skip_pdf_literal(data, i, stop)
            continue
        if ch == 60:  # '<'
            if i + 1 < stop and data[i + 1] == 60:
                dict_depth += 1
                i += 2
            else:
                i = _skip_pdf_hex(data, i, stop)
            continue
        if ch == 62:  # '>'
            if i + 1 < stop and data[i + 1] == 62:
                dict_depth -= 1
                if dict_depth < 0:
                    raise PdfError("the PDF contains a malformed dictionary")
                i += 2
            else:
                i += 1
            continue
        if ch == 47:  # '/' Name
            i += 1
            while i < stop and data[i] not in _PDF_DELIM:
                i += 1
            continue
        if ch == 41:  # ')'
            raise PdfError("the PDF contains an unmatched closing parenthesis")
        if ch in (91, 93, 123, 125):
            i += 1
            continue
        tok_start = i
        while i < stop and data[i] not in _PDF_DELIM:
            i += 1
        if dict_depth == 0 and data[tok_start:i] == b"trailer":
            dict_start = _skip_pdf_ws_and_comments(data, i, stop)
            if data[dict_start : dict_start + 2] != b"<<":
                continue
            depth = 1
            j = dict_start + 2
            while j < stop and depth > 0:
                j = _skip_pdf_ws_and_comments(data, j, stop)
                if j >= stop:
                    break
                c = data[j]
                if c == 40:
                    j = _skip_pdf_literal(data, j, stop)
                elif c == 60:
                    if j + 1 < stop and data[j + 1] == 60:
                        depth += 1
                        j += 2
                    else:
                        j = _skip_pdf_hex(data, j, stop)
                elif c == 62:
                    if j + 1 < stop and data[j + 1] == 62:
                        depth -= 1
                        j += 2
                    else:
                        j += 1
                else:
                    j += 1
            if depth != 0:
                raise PdfError("the PDF trailer dictionary is unterminated")
            return dict_start, j
    return None


def _find_top_level_id_names(
    data: bytes, dict_start: int, dict_end: int
) -> list[tuple[int, int]]:
    """Return byte spans of top-level ``/ID`` Name tokens inside a trailer dict."""
    spans: list[tuple[int, int]] = []
    i = dict_start + 2
    stop = dict_end - 2
    dict_depth = 0
    array_depth = 0
    while i < stop:
        i = _skip_pdf_ws_and_comments(data, i, stop)
        if i >= stop:
            break
        ch = data[i]
        if ch == 40:
            i = _skip_pdf_literal(data, i, stop)
        elif ch == 60:
            if i + 1 < stop and data[i + 1] == 60:
                dict_depth += 1
                i += 2
            else:
                i = _skip_pdf_hex(data, i, stop)
        elif ch == 62:
            if i + 1 < stop and data[i + 1] == 62:
                dict_depth -= 1
                i += 2
            else:
                i += 1
        elif ch == 91:  # '['
            array_depth += 1
            i += 1
        elif ch == 93:  # ']'
            array_depth -= 1
            i += 1
        elif ch == 47:  # '/'
            name_start = i
            i += 1
            while i < stop and data[i] not in _PDF_DELIM:
                i += 1
            if dict_depth == 0 and array_depth == 0 and data[name_start:i] == b"/ID":
                spans.append((name_start, i))
        else:
            i += 1
    return spans


def _parse_id_array(
    data: bytes, start: int, stop: int
) -> tuple[list[tuple[str, int, int]], int]:
    """Parse a trailer ``/ID`` two-element array with string-aware balancing."""
    pos = _skip_pdf_ws_and_comments(data, start, stop)
    if pos >= stop or data[pos] != 91:  # '['
        raise PdfError("the PDF trailer /ID is not in a supported form")
    items: list[tuple[str, int, int]] = []
    arr_close = -1
    j = pos + 1
    while j < stop:
        j = _skip_pdf_ws_and_comments(data, j, stop)
        if j >= stop:
            break
        ch = data[j]
        if ch == 93:  # ']'
            arr_close = j
            break
        if len(items) >= 2:
            raise PdfError("the PDF trailer /ID is not in a supported form")
        if ch == 40:  # '(' literal string
            end_lit = _skip_pdf_literal(data, j, stop)
            items.append(("lit", j, end_lit))
            j = end_lit
        elif ch == 60:  # '<' hex string
            if j + 1 < stop and data[j + 1] == 60:
                raise PdfError("the PDF trailer /ID is not in a supported form")
            end_hex = _skip_pdf_hex(data, j, stop)
            if re.fullmatch(rb"[0-9A-Fa-f\s]*", data[j + 1 : end_hex - 1]) is None:
                raise PdfError("the PDF trailer /ID is not in a supported form")
            items.append(("hex", j, end_hex))
            j = end_hex
        else:
            raise PdfError("the PDF trailer /ID is not in a supported form")
    if arr_close == -1 or len(items) != 2:
        raise PdfError("the PDF trailer /ID is not in a supported form")
    return items, arr_close


def _xref_offsets(data: bytes) -> tuple[dict[int, int], int]:
    starts = re.findall(rb"startxref\s+(\d+)", data)
    if not starts:
        raise PdfError("the PDF has no cross-reference table to rewrite safely")
    xref = int(starts[-1])
    table = re.compile(rb"xref[ \t]*\r?\n")
    head = table.match(data, xref)
    if head is None:
        raise PdfError("the PDF uses a cross-reference form that is not supported")
    offsets: dict[int, int] = {}
    pos = head.end()
    while True:
        sub = re.compile(rb"(\d+) (\d+)[ \t]*\r?\n").match(data, pos)
        if sub is None:
            break
        first, count = int(sub.group(1)), int(sub.group(2))
        pos = sub.end()
        for index in range(count):
            entry = _XREF_ROW.match(data, pos, pos + 21)
            if entry is None:
                raise PdfError("the PDF cross-reference table is not readable")
            if entry.group(3) == b"n":
                offsets[first + index] = int(entry.group(1))
            pos = entry.end()
    return offsets, xref


def _scrub_trailer_id(data: bytes, xref: int) -> bytes:
    """Normalize or strip classic trailer ``/ID`` arrays in place without
    shifting any byte offsets."""
    bounds = _find_trailer_dict(data, xref)
    if bounds is None:
        return data
    dict_start, dict_end = bounds
    id_spans = _find_top_level_id_names(data, dict_start, dict_end)
    if not id_spans:
        return data
    if len(id_spans) > 1:
        raise PdfError("the PDF trailer contains duplicate /ID entries")
    id_start, id_end = id_spans[0]
    items, arr_close = _parse_id_array(data, id_end, dict_end - 2)
    span_start = id_start
    span_end = arr_close + 1
    if items[0][0] == "hex" and items[1][0] == "hex":
        buf = bytearray(data[span_start:span_end])
        for _, tok_start, tok_end in items:
            rel_s = tok_start - span_start + 1
            rel_e = tok_end - span_start - 1
            buf[rel_s:rel_e] = re.sub(rb"[0-9A-Fa-f]", b"0", bytes(buf[rel_s:rel_e]))
        replacement = bytes(buf)
    elif items[0][0] == "lit" and items[1][0] == "lit":
        replacement = b" " * (span_end - span_start)
    else:
        raise PdfError("the PDF trailer /ID is not in a supported form")
    if len(replacement) != span_end - span_start:
        raise PdfError("the scrubbed trailer /ID did not preserve byte length")
    out = data[:span_start] + replacement + data[span_end:]
    remaining = _find_top_level_id_names(out, dict_start, dict_end)
    if remaining:
        if len(remaining) != 1:
            raise PdfError("the PDF trailer /ID could not be scrubbed cleanly")
        check_items, _ = _parse_id_array(out, remaining[0][1], dict_end - 2)
        if not all(
            kind == "hex" and re.fullmatch(rb"[0\s]*", out[s + 1 : e - 1]) is not None
            for kind, s, e in check_items
        ):
            raise PdfError("the PDF trailer /ID could not be scrubbed cleanly")
    return out


def _scan_pdf_names_for_hex(
    data: bytes, start: int, stop: int, *, stop_at_stream: bool
) -> bool:
    """Scan PDF syntax tokens in ``data[start:stop]`` and return True if any
    real Name token contains a hex escape (``#XX``). Literal strings, hex
    strings, comments, and stream payloads are skipped accurately."""
    i = start
    dict_depth = 0
    while i < stop:
        i = _skip_pdf_ws_and_comments(data, i, stop)
        if i >= stop:
            break
        ch = data[i]
        if ch == 40:  # '(' balanced literal string
            i = _skip_pdf_literal(data, i, stop)
            continue
        if ch == 60:  # '<'
            if i + 1 < stop and data[i + 1] == 60:
                dict_depth += 1
                i += 2
            else:
                i = _skip_pdf_hex(data, i, stop)
            continue
        if ch == 62:  # '>'
            if i + 1 < stop and data[i + 1] == 62:
                dict_depth -= 1
                if dict_depth < 0:
                    raise PdfError("the PDF contains a malformed dictionary")
                i += 2
            else:
                i += 1
            continue
        if ch == 47:  # '/' Name token
            name_start = i
            i += 1
            while i < stop and data[i] not in _PDF_DELIM:
                i += 1
            if _HEX_ESCAPE.search(data, name_start + 1, i) is not None:
                return True
            continue
        if ch == 41:  # ')' unmatched
            raise PdfError("the PDF contains an unmatched closing parenthesis")
        if ch in (91, 93, 123, 125):  # '[', ']', '{', '}'
            i += 1
            continue
        tok_start = i
        while i < stop and data[i] not in _PDF_DELIM:
            i += 1
        if i == tok_start:
            i += 1
            continue
        if stop_at_stream and dict_depth == 0 and data[tok_start:i] == b"stream":
            break
    return False


def _has_hex_escaped_name(data: bytes, offsets: dict[int, int], xref: int) -> bool:
    """Return True if any PDF object dictionary or trailer uses a hex-escaped
    name token (``/Name#XX``), skipping strings, comments, and stream payloads."""
    bounds = sorted(offsets.values()) + [xref]
    for start, stop in zip(bounds, bounds[1:], strict=False):
        if _scan_pdf_names_for_hex(data, start, stop, stop_at_stream=True):
            return True
    return _scan_pdf_names_for_hex(data, xref, len(data), stop_at_stream=False)


def scrub_pdf(data: bytes, *, title: str, created: date) -> bytes:
    """Rewrite the Info dictionary to title, producer and creation date only,
    normalize any trailer ``/ID``, keep every byte offset, and fail if browser
    or user traces remain."""
    if re.search(rb"/Annots\b|/Type\s*/Annot\b", data):
        raise PdfError("the PDF contains annotations, which are not allowed")
    if re.search(
        rb"/StructTreeRoot\b|/StructElem\b|/MarkInfo\b|/ActualText\b|/Alt\b",
        data,
    ):
        raise PdfError("the PDF contains tagged structures, which are not allowed")
    infos = re.findall(rb"/Info\s+(\d+)\s+\d+\s+R", data)
    if not infos:
        raise PdfError("the PDF has no Info dictionary to scrub")
    number = int(infos[-1])
    offsets, xref = _xref_offsets(data)
    if _has_hex_escaped_name(data, offsets, xref):
        raise PdfError("the PDF contains hex-escaped names, which are not allowed")
    if number not in offsets:
        raise PdfError("the PDF Info dictionary is not in its cross-reference table")
    start = offsets[number]
    stop = min([o for o in offsets.values() if o > start] + [xref])
    span = data[start:stop]
    head = re.match(rb"%d 0 obj\s*(<<)" % number, span)
    close = span.rfind(b">>")
    if (
        head is None
        or close == -1
        or not re.fullmatch(rb"\s*endobj\s*", span[close + 2 :])
    ):
        raise PdfError("the PDF Info dictionary is not in the expected form")
    first = start + head.start(1)
    last = start + close + 2
    stamp = created.strftime("%Y%m%d") + "000000Z"
    new = (
        b"<</Title <FEFF"
        + title[:TITLE_MAX].encode("utf-16-be").hex().upper().encode()
        + b">\n/Producer ("
        + PRODUCER.encode()
        + b")\n/CreationDate (D:"
        + stamp.encode()
        + b")>>"
    )
    if len(new) > last - first:
        raise PdfError("the scrubbed Info dictionary does not fit in the old one")
    out = data[:first] + new + b" " * (last - first - len(new)) + data[last:]
    out = _scrub_trailer_id(out, xref)
    for marker in _LEFTOVERS:
        if marker in out:
            raise PdfError("the PDF still holds browser metadata after the scrub")
    return out


# --- the checks on the text -------------------------------------------------------


_FIELD_OF_BLOCK = {
    "headline": "metrics",
    "tile": "analytics",
    "derived": "engagement",
    "live": "live",
    "fediverse": "fediverse",
    "channels": "channels",
}


def private_measure_strings(kit: KitConfig, numbers: Numbers | None) -> dict[str, str]:
    """The text a page would print for every figure of a private measure, keyed
    by the field it came from (the key starts with that field's name). Private
    measures are never expected; these must be absent from the PDF text.

    The forms are the ones the templates render: a headline row (platform, label,
    value), an analytics panel (the sync line, "Followers" with its compact value
    and the real 30-day text, each tile's label with its compact value), an
    engagement row (measure name and value), a live card row (label and
    value) and a fediverse card row (label and figure). A labeled form is specific
    enough to search for whatever its length; a bare number is searched for only
    from ``GUARD_MIN_LENGTH`` characters. Owner-defined labels are searched for alone
    unless a visible measure prints the same word."""
    measures = compile_measures(kit, numbers, None)
    shown_labels = {m.label.casefold() for m in measures if m.visibility != "private"}
    shown_labels |= {entry.label.casefold() for entry in REGISTRY.values()}
    followers = {
        m.platform: m.value
        for m in measures
        if m.block == "tile" and m.key == "followers" and m.value is not None
    }
    found: dict[str, str] = {}
    for m in measures:
        if m.visibility != "private":
            continue
        field = _FIELD_OF_BLOCK[m.block]
        # the platform is part of the key: two platforms may share a key and a label
        key = f"{field}.{m.platform}.{m.key}.{m.label}"
        name = platform_name(m.platform)
        if m.value is not None:
            text = ""
            if m.block == "derived":
                text = (
                    percent_text(m.value)
                    if m.unit == "percent"
                    else shown_count(m.value)
                )
                found[f"{key} (row)"] = m.label + text
                found[f"{key} (platform row)"] = name + m.label + text
                # the row exactly as printed: the owner-supplied mark and the
                # interactions note sit between the measure name and the value
                lead = f"{m.provenance}." if m.provenance else ""
                note = f"{m.note}." if m.note else ""
                found[f"{key} (printed row)"] = name + m.label + lead + note + text
            elif m.block == "live":
                # a live card row prints the label and the shown count
                text = shown_count(m.value)
                found[f"{key} (live row)"] = m.label + text
            elif m.block == "fediverse":
                # a fediverse card row prints the label and the figure: the
                # follower count keeps the floor, a post count or per-post
                # median/mean prints as it is
                text = shown_count(m.value) if m.key == "followers" else f"{m.value:,}"
                found[f"{key} (fediverse row)"] = m.label + text
            elif m.block == "channels":
                # a channel card row prints the label and the figure: a count of
                # people keeps the floor, the rest prints as typed
                text = shown_count(m.value) if m.key in PEOPLE_KEYS else f"{m.value:,}"
                found[f"{key} (channel row)"] = m.label + text
            elif m.block == "tile" and m.key == "followers_change_30d":
                change = _change_text(followers.get(m.platform, 0), m.value)
                if change:
                    found[f"{key} (change)"] = change
            elif m.block == "tile":
                text = _compact_number(m.value)
                found[f"{key} (tile)"] = m.label + text
            else:
                text = shown_count(m.value)
                found[f"{key} (platform row)"] = name + m.label + text
                found[f"{key} (row)"] = m.label + text
            if m.key != "followers_change_30d":
                for bare in {f"{m.value:,}", str(m.value), text}:
                    if len(bare) >= GUARD_MIN_LENGTH:
                        found[f"{key} ({bare})"] = bare
        if m.block == "tile" and m.key == "followers" and m.as_of is not None:
            found[f"{key} (sync line)"] = (
                f"Synced with {m.source_note} on {m.as_of.isoformat()}"
            )
            found[f"{key} (source)"] = f"Typed by the owner from {m.source_note}"
        owner_label = m.block == "headline" or m.key == "analytics_stat"
        if (
            owner_label
            and len(m.label) >= GUARD_MIN_LENGTH
            and m.label.casefold() not in shown_labels
        ):
            found[f"{key} (label)"] = m.label
    return found


def check_policy_record(record: Path, what: str, lock_fd: int | None = None) -> None:
    """Refuse a staged page whose policy record is missing or differs from the
    current policy: the page was built before the display policy changed, so it
    may still hold figures the policy now keeps out. Rebuild, then print."""
    recorded: str | None
    try:
        if lock_fd is not None:
            # read through the held directory of the locked gated directory
            recorded = read_anchored(record, 4096, lock_fd)[:256].decode(
                "ascii", errors="replace"
            )
        elif record.is_symlink() or not record.is_file():
            recorded = None
        else:
            recorded = record.read_bytes()[:256].decode("ascii", errors="replace")
    except (OSError, AnchoredReadError):
        recorded = None
    if recorded is None or recorded.strip() != policy_fingerprint():
        raise PdfError(
            f"the {what} was built under a different display policy, or has no "
            "policy record; nothing was written. Rebuild the site first "
            f"(reach-around build{' --gated-out' if what == 'gated page' else ''}), "
            "then print the PDF"
        )


def _measures(
    kit: KitConfig, numbers: Numbers | None, config: SiteConfig | None, public: bool
) -> list[Measure]:
    """The measures the page for this audience prints. With a config each carries
    its trust label; without one the page is expected to print none."""
    api = source_platforms(config) if config is not None else None
    allowed = frozenset({"public"} if public else {"public", "gated"})
    return visible(compile_measures(kit, numbers, api), allowed)


def _sponsor_state(
    kit: KitConfig,
    measures: Sequence[Measure],
    *,
    config: SiteConfig | None,
    days: Sequence[date],
    sponsor_table: PriceTable | None,
) -> tuple[PriceTable, dict[str, Any]] | None:
    """Compute the expected sponsor ``PriceTable`` and template view for a
    private kit page, or ``None`` when no sponsor section is configured."""
    has_sponsor = (
        has_sponsor_section(config)
        if config is not None
        else bool(kit.rate_card is not None and kit.rate_card.lines)
    )
    if not has_sponsor or kit.rate_card is None:
        return None
    if sponsor_table is not None:
        table = sponsor_table
        view_day = max((sponsor_table.generated, *days))
    else:
        table_day = max(
            (
                *(days or (utc_today(),)),
                *(m.as_of for m in measures if type(m.as_of) is date),
            )
        )
        table = build_price_table(kit.rate_card, measures, generated=table_day)
        view_day = table_day
    view = sponsor_section_view(
        table,
        today=view_day,
        contact=kit.contact,
        has_inquiry=kit.inquiry is not None,
    )
    return table, view


_CURRENCY_SYMBOLS: Mapping[str, str] = {
    "AUD": "$",
    "CAD": "$",
    "EUR": "\u20ac",
    "GBP": "\u00a3",
    "USD": "$",
}
_CENTS = Decimal("0.01")


def _amount_forms(value: Decimal) -> set[str]:
    """Common human-readable renderings of a monetary amount (fixed decimals,
    stripped trailing zeros, and comma-grouped forms)."""
    rounded = value.quantize(_CENTS, rounding=ROUND_HALF_EVEN)
    forms = {f"{rounded:.2f}", f"{rounded:,.2f}"}
    plain = format(rounded, "f")
    if "." in plain:
        stripped = plain.rstrip("0").rstrip(".") or "0"
        forms.add(stripped)
        if "." in stripped:
            whole, frac = stripped.split(".", 1)
            forms.add(f"{int(whole):,}.{frac}")
        else:
            forms.add(f"{int(stripped):,}")
    return forms


def _withheld_sponsor_strings(
    kit: KitConfig, table: PriceTable
) -> list[tuple[str, str, bool]]:
    """Sponsor range text that must not appear when the sponsor table is stale
    or empty. Each entry is ``(where, text, numeric_end)``."""
    found: list[tuple[str, str, bool]] = [
        (
            "the sponsor pricing intro",
            "Indicative ranges precomputed at build time",
            False,
        ),
        ("the sponsor pricing notice", "Ranges, not offers.", False),
    ]
    seen: set[tuple[str, bool]] = set()

    def add_pair(prefix: str, currency: str, low: Decimal, high: Decimal) -> None:
        low_forms = _amount_forms(low)
        high_forms = _amount_forms(high)
        prefixes = [currency]
        sym = _CURRENCY_SYMBOLS.get(currency)
        if sym is not None:
            prefixes.append(sym)
        for cur in prefixes:
            for lo in sorted(low_forms):
                for hi in sorted(high_forms):
                    for candidate in (
                        f"{cur} {lo} to {hi}",
                        f"{cur} {lo}-{hi}",
                        *(
                            (f"{cur}{lo} to {cur}{hi}", f"{cur}{lo}-{cur}{hi}")
                            if cur == sym
                            else ()
                        ),
                    ):
                        key = (_flat(candidate), True)
                        if key not in seen:
                            seen.add(key)
                            found.append((f"{prefix}.range", candidate, True))
            for amt in sorted(low_forms | high_forms):
                candidate = f"{cur} {amt}"
                key = (_flat(candidate), True)
                if key not in seen:
                    seen.add(key)
                    found.append((f"{prefix}.amount", candidate, True))

    for index, line in enumerate(table.lines):
        add_pair(
            f"kit.price_table.lines[{index}]",
            table.currency,
            line.low,
            line.high,
        )
    card = kit.rate_card
    if card is not None:
        for index, card_line in enumerate(card.lines):
            if card_line.unit == "flat" and card_line.price is not None:
                add_pair(
                    f"kit.rate_card.lines[{index}].raw",
                    card.currency,
                    card_line.price.low,
                    card_line.price.high,
                )
                low = max(card.min_booking, card_line.price.low)
                high = max(card.min_booking, card_line.price.high)
                add_pair(
                    f"kit.rate_card.lines[{index}]",
                    card.currency,
                    low,
                    high,
                )
            elif card_line.rate is not None:
                add_pair(
                    f"kit.rate_card.lines[{index}].rate",
                    card.currency,
                    card_line.rate.low,
                    card_line.rate.high,
                )
    return found


def _sponsor_staleness(table: PriceTable, day: date) -> tuple[bool, bool, bool]:
    """The staleness state tuple rendered by ``sponsor_section_view`` on ``day``."""
    view = sponsor_section_view(table, today=day)
    return (bool(view["stale"]), bool(view["clock_skew"]), bool(view["expired"]))


def _expected_text(
    kit: KitConfig,
    numbers: Numbers | None,
    *,
    public: bool = False,
    imported: ImportedHistory | None = None,
    live_day: date | None = None,
    platform_counts: Mapping[str, list[int]] | None = None,
    config: SiteConfig | None = None,
    days: Sequence[date] = (),
    exact: list[tuple[str, str]] | None = None,
    sponsor_table: PriceTable | None = None,
) -> list[tuple[str, str]]:
    """(where, text) for everything the page must print. A headline
    number is one entry per row (platform, measure, value and date together, in
    the order the page prints them) and one for the combined total, computed
    from the same resolved values the page was built from. With ``public`` only
    the fields the display policy gives every visitor are expected."""
    found: list[tuple[str, str]] = [("kit.title", kit.title), ("kit.about", kit.about)]
    if kit.contact is not None:
        found.append(("kit.contact", kit.contact))
    for index, tag in enumerate(kit.tags):
        found.append((f"kit.tags[{index}]", tag))
    measures = _measures(kit, numbers, config, public)
    # With the config the provenance of every number is known, and so is the
    # label the page must print beside it (#626). Without it none is expected.
    labeled = False

    def is_old(as_of: date | None, platform: str | None) -> bool:
        """Stale on every day the page may have been built on, so a build on
        either side of the limit never makes the check wrong."""
        return bool(
            config is not None
            and days
            and as_of is not None
            and all(_is_stale(as_of, day, config, platform) for day in days)
        )

    def put(where: str, text: str) -> None:
        """An expected label text: checked with its case, too (API is not Api)."""
        found.append((where, text))
        if exact is not None:
            exact.append((where, text))

    shown = [m for m in measures if m.block == "headline" and m.value is not None]
    for m, row in zip(shown, _metric_rows(measures, config), strict=True):
        text = _trust_text(row["trust"])
        labeled = labeled or bool(text)
        where = f"the metric row {row['platform'] or row['label']!r}"
        found.append(
            (where, row["platform"] + row["label"] + row["value"] + text + row["as_of"])
        )
        if text:
            if exact is not None:
                exact.append((where, row["value"] + text))
            if is_old(m.as_of, m.platform):
                put(where, row["as_of"] + "UTC" + OUT_OF_DATE)
    derived = [m for m in measures if m.block == "derived"]
    for entry, row in zip(
        derived, _engagement_rows(measures, config, None), strict=True
    ):
        where = f"the engagement row {row['platform']!r} {row['measure']!r}"
        found.append((where, row["platform"] + row["measure"]))
        if row["provenance"]:
            found.append((where, row["provenance"]))
        found.append((where, row["formula"]))
        found.append((where, row["value"] + row["period"]))
        found.append((where, row["as_of"]))
        text = _trust_text(row["trust"]) if config is not None else ""
        if text:
            labeled = True
            old = OUT_OF_DATE if is_old(entry.as_of, entry.platform) else ""
            put(where, row["as_of"] + "UTC" + text + old)
    total = _total(
        summary_total(measures), measures, None, config, None, kit.audience_summary
    )
    community = _community(measures)
    if community is not None:
        found.append(
            ("the community members line", community["text"] + " " + community["note"])
        )
    if total is not None:
        # Anchored on the date line printed under the number, so the range
        # sentence (which also prints the total) cannot satisfy it.
        found.append(
            (
                "the metric total",
                total["headline"] + "Figures dated" + total["oldest"] + "UTC",
            )
        )
        if total["range_text"]:
            found.append(("the audience range", total["range_text"]))
        # The summary block's own sentences (#627): the bounds, the largest
        # audience, the overlap sentence and the labeled estimate.
        for where, key in (
            ("the audience summary bounds", "bounds_text"),
            ("the largest single audience", "largest"),
            ("the overlap sentence", "overlap"),
            ("the audience summary caveat", "caveat"),
            ("the audience estimate", "estimate"),
        ):
            if total[key]:
                put(where, total[key])
        if total["estimate"]:
            put("the audience estimate method", total["estimate_method"])
        text = _trust_text(total["trust"])
        if text:
            labeled = True
            old = (
                OUT_OF_DATE
                if any(is_old(m.as_of, m.platform) for m in shown if m.in_summary)
                else ""
            )
            put("the metric total label", text + old)
    # The analytics tiles (#397): the sync line, the followers with the change
    # beside them, and each stat. Anchored on the sync line, which no headline
    # number row prints, so an unrelated row cannot satisfy them. A count under
    # the privacy floor is expected as "Under 5".
    for card in _analytics_rows(measures, None):
        where = f"the analytics row {card['platform_name']!r}"
        change = (
            f"{card['delta']} last 30 days"
            if card["delta"]
            else "30-day change not shown"
        )
        found.append(
            (
                where,
                f"Synced with {card['synced_with']} on {card['as_of']}"
                f"Followers{card['followers']}{change}",
            )
        )
        for stat in card["stats"]:
            found.append((where, stat["label"] + stat["value"]))
        if config is not None:
            labeled = True
            # The line follows the last tile, which anchors it to its panel.
            tile = (
                card["stats"][-1]["label"]
                + card["stats"][-1]["value"]
                + card["stats"][-1]["note"]
                if card["stats"]
                else f"Followers{card['followers']}{change}"
            )
            old = (
                OUT_OF_DATE
                if is_old(date.fromisoformat(card["as_of"]), card["platform"])
                else ""
            )
            put(where, tile + _trust_text(card["trust"]) + old)
    # The platform cards (#628): each card's name, its "No numbers yet" line or
    # its numbers with their labels, from the same measures the page was built from.
    for card in section_cards(
        kit.sections, measures, config, None, live_day, kit.fediverse, kit.channels
    ):
        where = f"the platform card {card['name']!r}"
        found.append((where, card["name"] + (card["account"] or "")))
        if card["empty"]:
            found.append((where, card["no_numbers"]))
        else:
            labeled = labeled or config is not None
            lead = card["headline"]
            found.append((where, lead["value"] + lead["label"]))
            for row in card["rows"]:
                found.append((where, row["label"] + row["value"]))
        # The fediverse lines (#630): the server note, the re-check link as a
        # plain URL (a PDF is read on paper) and each "not provided" line.
        if card["server_note"]:
            found.append((where, card["server_note"]))
        lead_link = card["headline"]["recheck"] if card["headline"] else ""
        for url in {r["recheck"] for r in card["rows"] if r["recheck"]} | {
            link for link in (card["recheck"], lead_link) if link
        }:
            found.append((where, url))
        for line in card["not_provided"]:
            found.append((where, line))
    # The live block (#629): each platform's seven fields, or its empty line.
    live = live_block(kit.live, measures, config, None, live_day)
    for card in live["cards"] if live else []:
        where = f"the live block {card['name']!r}"
        found.append((where, card["name"]))
        if card["empty"]:
            found.append((where, card["no_numbers"]))
            continue
        labeled = labeled or config is not None
        for row in card["rows"]:
            found.append((where, row["label"] + row["value"]))
    # Only the public page prints recent posts; the gated page has no such section.
    if config is not None and public:
        for platform, trust in _post_trust(kit.recent_posts).items():
            labeled = True
            put(f"the recent posts of {platform!r}", platform + _trust_text(trust))
    # The block "Before Reach Around" prints where the display policy puts it.
    if imported is not None and (not public or kit.imported_history_public):
        found.extend(expected_text(imported, live_day))
        block = _imported_block(imported, live_day)
        if config is not None and block is not None:
            labeled = True
            put("the imported history label", _trust_text(block["trust"]))
    if public:
        return _with_legend(found, labeled, exact, True)
    if kit.disclosure is not None:
        found.append(("kit.disclosure", kit.disclosure))
    for name in (
        "partners",
        "case_studies",
        "services",
        "rates",
        "engagement",
        "testimonials",
        "demographics",
    ):
        # Policy-aware: a field the table no longer gives the gated page is not
        # expected (a private engagement figure is checked as absent instead).
        if DISPLAY_POLICY[name] != "gated":
            continue
        for index, item in enumerate(getattr(kit, name)):
            withheld = (
                demographic_withheld(
                    item,
                    audience_bases(item.platform, measures, platform_counts),
                )
                if name == "demographics"
                else frozenset()
            )
            for field, text in text_fields(item):
                if field in {"url", "thumbnails"}:  # targets, not printed text
                    continue
                if any(field.startswith(group) for group in withheld):
                    continue  # a group held back for the privacy floor
                if text:
                    found.append((f"kit.{name}[{index}].{field}", text))
            if name == "case_studies" and config is not None:
                labeled = True
                (case,) = _case_rows([item])
                put(f"kit.{name}[{index}].trust", _trust_text(case["trust"]))
            if name == "demographics" and config is not None:
                labeled = True
                old = OUT_OF_DATE if is_old(item.as_of, item.platform) else ""
                put(
                    f"kit.{name}[{index}].trust",
                    f"As of {item.as_of.isoformat()} UTC"
                    + _trust_text(demographic_trust(item.as_of, item.collected).view())
                    + old,
                )
            if name == "case_studies":
                for field, label in (
                    ("views", "Views"),
                    ("likes", "Likes"),
                    ("comments", "Comments"),
                ):
                    value = getattr(item, field)
                    found.append(
                        (f"kit.{name}[{index}].{field}", label + shown_count(value))
                    )
    sponsor_state = _sponsor_state(
        kit,
        measures,
        config=config,
        days=days,
        sponsor_table=sponsor_table,
    )
    if sponsor_state is not None:
        _, view = sponsor_state
        found.append(("the sponsor pricing heading", "Sponsorship pricing"))
        if view["stale"]:
            if view["clock_skew"]:
                found.append(
                    (
                        "the sponsor pricing stale notice",
                        f"Pricing ranges cannot be verified (table date "
                        f"{view['generated']} UTC / data as of {view['as_of']} UTC "
                        "is ahead of the build clock). Contact me directly for "
                        "current sponsorship rates.",
                    )
                )
            elif view["expired"]:
                found.append(
                    (
                        "the sponsor pricing stale notice",
                        f"Pricing ranges have expired (valid until "
                        f"{view['valid_until']} UTC). Contact me directly for "
                        "current sponsorship rates.",
                    )
                )
            else:
                found.append(
                    (
                        "the sponsor pricing stale notice",
                        f"Pricing ranges are out of date (last updated "
                        f"{view['as_of']} UTC, more than "
                        f"{view['max_table_age_days']} days ago). Contact me "
                        "directly for current sponsorship rates.",
                    )
                )
            if view["contact"]:
                found.append(
                    ("the sponsor pricing contact", f"Contact: {view['contact']}")
                )
        elif view["empty"]:
            found.append(
                (
                    "the sponsor pricing empty notice",
                    "Current metric data is not available for automated ranges. "
                    "Contact me directly for sponsorship rates.",
                )
            )
            if view["contact"]:
                found.append(
                    ("the sponsor pricing contact", f"Contact: {view['contact']}")
                )
        else:
            found.append(
                (
                    "the sponsor pricing intro",
                    f"Indicative ranges precomputed at build time "
                    f"({view['currency']}).",
                )
            )
            if sponsor_table is not None:
                found.append(
                    (
                        "the sponsor pricing validity",
                        f"Table as of {view['as_of']} UTC, valid for "
                        f"{view['valid_days']} days (until "
                        f"{view['valid_until']} UTC).",
                    )
                )
            else:
                found.append(
                    (
                        "the sponsor pricing validity",
                        f"valid for {view['valid_days']} days",
                    )
                )
            found.append(
                (
                    "the sponsor pricing notice",
                    "Ranges, not offers. The owner confirms a final price in "
                    "writing. Check the current numbers and rules before relying "
                    "on these ranges.",
                )
            )
            for line in view["lines"]:
                where = f"the sponsor pricing row {line['id']!r}"
                deliverable = (
                    line["platform_name"]
                    + line["format_label"]
                    + line["unit_label"]
                    + (f"({line['quantity_text']})" if line["quantity_text"] else "")
                )
                source_text = line["source"] + (
                    "; ".join(line["references"]) if line["references"] else ""
                )
                metric = line["metric"]
                if metric is not None:
                    metric_head = (
                        f"{metric['label']}: {metric['value']} {metric['unit']} "
                        f"({metric['window']}, as of {metric['as_of']} UTC)"
                    )
                    if config is not None:
                        labeled = True
                        trust_text = _trust_text(metric["trust"])
                        put(where, metric_head + trust_text)
                        found.append(
                            (
                                where,
                                deliverable
                                + line["formula"]
                                + metric_head
                                + trust_text
                                + line["range_text"]
                                + source_text,
                            )
                        )
                    else:
                        found.append(
                            (where, deliverable + line["formula"] + metric_head)
                        )
                        found.append((where, line["range_text"] + source_text))
                elif sponsor_table is not None:
                    found.append(
                        (
                            where,
                            deliverable
                            + line["formula"]
                            + f"As of {line['as_of']} UTC"
                            + line["range_text"]
                            + source_text,
                        )
                    )
                else:
                    found.append((where, deliverable + line["formula"]))
                    found.append((where, line["range_text"] + source_text))
            if view["bundle_discount"] is not None:
                found.append(
                    (
                        "the sponsor bundle discount",
                        f"Multi-platform package: {view['bundle_discount']['text']}",
                    )
                )
            if view["modifiers"]:
                found.append(("the sponsor modifiers heading", "Optional modifiers"))
                for mod in view["modifiers"]:
                    ref = f"; {mod['reference']}" if mod["reference"] else ""
                    found.append(
                        (
                            f"the sponsor modifier {mod['id']!r}",
                            f"{mod['label']}: {mod['effect_text']} "
                            f"({mod['source']}{ref})",
                        )
                    )
    if (
        kit.inquiry is not None
    ):  # the owner details print; the form beside them does not
        found.append(("kit.inquiry.email", kit.inquiry.email))
        if kit.inquiry.pgp_fingerprint is not None:
            found.append(("kit.inquiry.pgp_fingerprint", kit.inquiry.pgp_fingerprint))
    return _with_legend(found, labeled, exact)


def _trust_text(trust: Mapping[str, str] | None) -> str:
    """What a labeled number prints: the label, then the method line."""
    return "" if trust is None else trust["text"] + trust["method"]


def _with_legend(
    found: list[tuple[str, str]],
    labeled: bool,
    exact: list[tuple[str, str]] | None,
    public: bool = False,
) -> list[tuple[str, str]]:
    """The legend is expected once any labeled number is (#626)."""
    if labeled:
        sentences = LEGEND_SENTENCES if public else LEGEND_SENTENCES_GATED
        # The stylesheet prints the heading in capitals and the renderer puts
        # the capitals in the text layer, so check_text accepts the heading as
        # written or in its ASCII capitals, and nothing else (#890). The
        # sentences keep their case.
        found.append((LEGEND_HEADING_WHERE, LEGEND_HEADING))
        lines = [(LEGEND_SENTENCES_WHERE, sentence) for sentence in sentences]
        found.extend(lines)
        if exact is not None:
            exact.extend(lines)
    return found


LEGEND_HEADING_WHERE = "the trust legend heading"
LEGEND_SENTENCES_WHERE = "the trust legend"


def _legend_heading_precedes(text: str, sentences: Sequence[str]) -> bool:
    """Is the heading present, as written or in ASCII capitals, before the
    legend sentences it introduces (#890)?

    Only those two spellings count: no case folding and no Unicode
    normalization (a long s or a ligature is a different heading), and runs of
    whitespace, including line breaks, collapse to one space, so a word cannot
    be split or joined. The order is text order across the whole document. It
    is not a page, card or visibility check: the text layer cannot show where a
    line is drawn or whether it is seen."""
    flat = " ".join(text.split())
    heading = " ".join(LEGEND_HEADING.split())
    spellings = (heading, heading.upper())
    starts = [flat.find(one) for one in spellings if one in flat]
    if not starts:
        return False
    first = min(starts)
    for sentence in sentences:
        at = flat.find(" ".join(sentence.split()))
        if at != -1 and first >= at:
            return False
    return True


def _flat(text: str) -> str:
    """Comparison form for text a reader sees: Unicode NFKC, case-folded, with
    spaces and invisible format characters removed (so a value broken across
    lines or runs, or hidden by zero-width characters, is still found). No
    entity or percent decoding: rendered text is already plain, and decoding
    would turn '40%' followed by '20...' into something else."""
    folded = unicodedata.normalize("NFKC", text).casefold()
    return "".join(
        ch for ch in folded if not ch.isspace() and unicodedata.category(ch) != "Cf"
    )


def _flat_exact(text: str) -> str:
    """Like ``_flat`` but case-sensitive."""
    folded = unicodedata.normalize("NFKC", text)
    return "".join(
        ch for ch in folded if not ch.isspace() and unicodedata.category(ch) != "Cf"
    )


def _short_gated_strings(kit: KitConfig) -> list[tuple[str, str]]:
    """Gated prose omitted from the substring guard because it is too short."""
    found: list[tuple[str, str]] = []
    if kit.disclosure is not None and len(kit.disclosure) < GUARD_MIN_LENGTH:
        found.append(("kit.disclosure", kit.disclosure))
    for name in (
        "partners",
        "case_studies",
        "services",
        "rates",
        "testimonials",
        "demographics",
    ):
        for index, item in enumerate(getattr(kit, name)):
            for field, value in text_fields(item):
                if name == "demographics" and field == "platform":
                    continue  # public vocabulary, as in the long-value guard
                if field != "url" and value and len(value) < GUARD_MIN_LENGTH:
                    found.append((f"kit.{name}[{index}].{field}", value))
    if kit.inquiry is not None:
        for field, value in kit.inquiry.model_dump().items():
            if isinstance(value, str) and value and len(value) < GUARD_MIN_LENGTH:
                found.append((f"kit.inquiry.{field}", value))
    return found


def _bare_engagement_counts(kit: KitConfig) -> list[tuple[str, str]]:
    """Standalone numeric forms of gated engagement counts."""
    found: list[tuple[str, str]] = []
    for index, item in enumerate(kit.engagement):
        for field, value in (
            ("views", item.views),
            ("posts", item.posts),
            ("interactions", item.interactions),
        ):
            if value is None:
                continue
            for rendered in dict.fromkeys((str(value), f"{value:,}")):
                found.append((f"kit.engagement[{index}].{field}", rendered))
    return found


def _count_numeric_exact(text: str, value: str) -> int:
    """Count standalone occurrences of a numeric string without matching inside
    larger numbers or alphanumeric identifiers."""
    visible = unicodedata.normalize("NFKC", text).casefold()
    visible = "".join(ch for ch in visible if unicodedata.category(ch) != "Cf")
    needle = unicodedata.normalize("NFKC", value).casefold()
    needle = "".join(ch for ch in needle if unicodedata.category(ch) != "Cf")
    pattern = (
        r"(?<![A-Za-z0-9])(?<![0-9][.,])"
        + re.escape(needle)
        + r"(?![A-Za-z0-9])(?![.,][0-9])"
    )
    return len(re.findall(pattern, visible))


def _public_expected_corpus(
    kit: KitConfig,
    numbers: Numbers | None,
    *,
    imported: ImportedHistory | None,
    live_day: date | None,
    config: SiteConfig | None,
    live_since_text: str | None,
    valid_as_of_text: str | None,
) -> str:
    """Space-separated expected public text used to budget legitimate numeric
    occurrences when checking for standalone gated engagement counts."""
    pieces: list[str] = [kit.title, kit.about]
    if config is not None:
        pieces.append(config.creator.title or config.creator.name)
        public_link = share_url(config)
        if public_link is not None:
            pieces.append(public_link)
    if kit.contact is not None:
        pieces.append(kit.contact)
    pieces.extend(kit.tags)
    measures = _measures(kit, numbers, config, True)
    for row in _metric_rows(measures, config):
        pieces.extend((row["platform"], row["label"], row["value"], row["as_of"]))
    for row in _engagement_rows(measures, config, None):
        pieces.extend(
            (
                row["platform"],
                row["measure"],
                row["provenance"],
                row["formula"],
                row["value"],
                row["period"],
                row["as_of"],
            )
        )
    total = _total(
        summary_total(measures), measures, None, config, None, kit.audience_summary
    )
    community = _community(measures)
    if community is not None:
        pieces.extend((community["text"], community["note"]))
    if total is not None:
        pieces.extend(
            (
                total["headline"],
                total["oldest"],
                str(total["platforms"]),
                total["sum"],
                str(total["counted"]),
                total["range_text"],
            )
        )
        if total["oldest"]:
            pieces.append(total["oldest"])
        for key in (
            "bounds_text",
            "largest",
            "overlap",
            "caveat",
            "estimate",
            "estimate_method",
        ):
            if total[key]:
                pieces.append(total[key])
    for card in _analytics_rows(measures, None):
        change = (
            f"{card['delta']} last 30 days"
            if card["delta"]
            else "30-day change not shown"
        )
        pieces.extend((card["synced_with"], card["as_of"], card["followers"], change))
        for stat in card["stats"]:
            pieces.extend((stat["label"], stat["value"], stat["note"]))
    for card in section_cards(
        kit.sections, measures, config, None, live_day, kit.fediverse, kit.channels
    ):
        pieces.append(card["name"])
        if card["account"]:
            pieces.append(card["account"])
        if card["empty"]:
            pieces.append(card["no_numbers"])
        else:
            lead = card["headline"]
            pieces.extend((lead["value"], lead["label"]))
            for row in card["rows"]:
                pieces.extend((row["label"], row["value"]))
    live = live_block(kit.live, measures, config, None, live_day)
    for card in live["cards"] if live else []:
        pieces.append(card["name"])
        if card["empty"]:
            pieces.append(card["no_numbers"])
        else:
            for row in card["rows"]:
                pieces.extend((row["label"], row["value"]))
    for post in kit.recent_posts:
        pieces.extend(
            (
                shown_count(post.views),
                shown_count(post.likes),
                shown_count(post.comments),
            )
        )
        if post.reposts is not None:
            pieces.append(shown_count(post.reposts))
        if post.quotes is not None:
            pieces.append(shown_count(post.quotes))
    if imported is not None and kit.imported_history_public:
        pieces.extend(text for _, text in expected_text(imported, live_day))
    if live_since_text is not None:
        pieces.append(live_since_text)
    if valid_as_of_text is not None:
        pieces.append(valid_as_of_text)
    if config is not None:
        pieces.append(LEGEND_HEADING)
        pieces.extend(LEGEND_SENTENCES)
    return " ".join(p for p in pieces if p)


def _contains_exact(text: str, value: str) -> bool:
    """Match a short value as text of its own, not inside another word."""
    visible = unicodedata.normalize("NFKC", text).casefold()
    visible = "".join(ch for ch in visible if unicodedata.category(ch) != "Cf")
    needle = unicodedata.normalize("NFKC", value).casefold()
    needle = "".join(ch for ch in needle if unicodedata.category(ch) != "Cf")
    pattern = re.escape(needle).replace(r"\ ", r"\s+")
    return re.search(r"(?<!\w)" + pattern + r"(?!\w)", visible) is not None


def _public_pdf_values(kit: KitConfig, numbers: Numbers | None) -> set[str]:
    """Public values, including the resolved figures rendered in this PDF."""
    allowed = _public_values(kit)
    measures = _measures(kit, numbers, None, True)
    for row in _metric_rows(measures):
        allowed.add(canonical(row["value"]))
        if row["as_of"]:
            allowed.add(canonical(row["as_of"]))
    total = _total(summary_total(measures), measures)
    if total is not None:
        allowed.add(canonical(total["value"]))
        allowed.add(canonical(total["sum"]))
    return allowed


def check_text(
    kit: KitConfig,
    text: str,
    numbers: Numbers | None = None,
    live_since_text: str | None = None,
    *,
    public: bool = False,
    valid_as_of_text: str | None = None,
    imported: ImportedHistory | None = None,
    live_day: date | None = None,
    platform_counts: Mapping[str, list[int]] | None = None,
    config: SiteConfig | None = None,
    check_days: Sequence[date] = (),
    sponsor_table: PriceTable | None = None,
) -> None:
    """Fail if a private value is in ``text`` or configured gated text is not.

    With ``public`` the text is the public half: every gated value (and every
    owner-report-only one) is also a leak, except one that the display policy
    already gives every visitor, and only the public fields are expected."""
    flat = _flat(text)
    for field, value in pdf_excluded_values(kit).items():
        needle = _flat(value)
        if len(value) >= GUARD_MIN_LENGTH and needle in flat:
            raise PdfLeakError(
                f"the private field {field} appears in the PDF text; nothing was "
                "written"
            )
    for field, value in private_measure_strings(kit, numbers).items():
        if _flat(value) in flat:
            raise PdfLeakError(
                f"a figure of the private field {field} appears in the PDF text; "
                "nothing was written"
            )
    if public:
        allowed = _public_pdf_values(kit, numbers)
        contact = canonical(kit.contact) if kit.contact is not None else ""
        computed_price_table: PriceTable | None = None
        if kit.rate_card is not None and kit.rate_card.lines:
            gated_measures = _measures(kit, numbers, config, False)
            table_day = max(
                (
                    *(check_days or (utc_today(),)),
                    *(m.as_of for m in gated_measures if type(m.as_of) is date),
                )
            )
            computed_price_table = build_price_table(
                kit.rate_card,
                gated_measures,
                generated=table_day,
            )
        for field, value in (
            *_gated_strings(kit, imported),
            *price_table_leak_strings(kit, computed_price_table),
        ):
            if canonical(value) in allowed:
                continue
            if field == "kit.inquiry.email" and canonical(value) in contact:
                continue
            if _flat(value) in flat:
                raise PdfLeakError(
                    f"the gated field {field} appears in the public PDF text; "
                    "nothing was written"
                )
        for field, value in _short_gated_strings(kit):
            if canonical(value) in allowed:
                continue
            if field == "kit.inquiry.email" and canonical(value) in contact:
                continue
            if _contains_exact(text, value):
                raise PdfLeakError(
                    f"the gated field {field} appears in the public PDF text; "
                    "nothing was written"
                )
        bare_engagement = _bare_engagement_counts(kit)
        if bare_engagement:
            public_corpus = _public_expected_corpus(
                kit,
                numbers,
                imported=imported,
                live_day=live_day,
                config=config,
                live_since_text=live_since_text,
                valid_as_of_text=valid_as_of_text,
            )
            for field, rendered in bare_engagement:
                actual = _count_numeric_exact(text, rendered)
                if actual > _count_numeric_exact(public_corpus, rendered):
                    raise PdfLeakError(
                        f"the gated field {field} appears in the public PDF text; "
                        "nothing was written"
                    )
    for phrase in GATE_PHRASES:
        if phrase in flat:
            raise PdfLeakError(
                "text from the gate form appears in the PDF; nothing was written"
            )
    dedup_days = tuple(dict.fromkeys(check_days))
    if not public:
        gated_measures = _measures(kit, numbers, config, False)
        sponsor_state = _sponsor_state(
            kit,
            gated_measures,
            config=config,
            days=dedup_days,
            sponsor_table=sponsor_table,
        )
        if sponsor_state is not None:
            table, view = sponsor_state
            if view["stale"] or view["empty"]:
                for where, value, numeric_end in _withheld_sponsor_strings(kit, table):
                    needle = _flat(value)
                    matched = (
                        re.search(re.escape(needle) + r"(?![0-9]|\.[0-9])", flat)
                        is not None
                        if numeric_end
                        else needle in flat
                    )
                    if matched:
                        raise PdfError(
                            f"withheld sponsorship pricing ({where}) appears in "
                            "the PDF text while the price table is stale or "
                            "empty; nothing was written. Rebuild the site first "
                            "(reach-around build --gated-out), then print the PDF"
                        )
    exact: list[tuple[str, str]] = []
    expected = _expected_text(
        kit,
        numbers,
        public=public,
        imported=imported,
        live_day=live_day,
        platform_counts=platform_counts,
        config=config,
        days=dedup_days,
        exact=exact,
        sponsor_table=sponsor_table,
    )
    if live_since_text is not None:
        expected.append(("the live-since line", live_since_text))
    if valid_as_of_text is not None:
        expected.append(("the valid-as-of line", valid_as_of_text))
    # Label words keep their case: "API" is not "Api", and a "(out of date)"
    # mark is not satisfied by other text (#626).
    exact_flat = _flat_exact(text)
    for where, value in exact:
        if _flat_exact(value) not in exact_flat:
            raise PdfError(
                f"{where} is missing from the PDF text with its label as written; "
                "the staged page may be out of date or the renderer lost it"
            )
    legend = [value for where, value in exact if where == LEGEND_SENTENCES_WHERE]
    for where, value in expected:
        if where == LEGEND_HEADING_WHERE:
            if not _legend_heading_precedes(text, legend):
                raise PdfError(
                    f"{where} is missing from the PDF text, altered, or after "
                    "the legend sentences; the staged page may be out of date "
                    "or the renderer lost it"
                )
            continue
        if _flat(value) not in flat:
            raise PdfError(
                f"{where} is missing from the PDF text; the staged page may be out "
                "of date (rebuild with reach-around build"
                f"{'' if public else ' --gated-out'}) or the renderer lost it"
            )


# --- the whole thing -----------------------------------------------------------------


def _check_sponsor_table(
    config: SiteConfig,
    kit: KitConfig,
    numbers: Numbers | None,
    *,
    gated_dir: Path,
    created: date,
    lock_fd: int,
) -> PriceTable | None:
    """Verify the staged sponsor price table matches ``kit.rate_card`` and the
    current audience measures, or is absent when no sponsor section is configured."""
    table_path = gated_dir / PRICE_TABLE_FILE
    if not has_sponsor_section(config) or kit.rate_card is None:
        try:
            require_absent(table_path, lock_fd)
        except AnchoredReadError as exc:
            raise PdfError(
                "the gated directory still holds a sponsor price table, "
                "but the current config has no sponsor rate card; nothing was "
                "written. Rebuild the site first "
                "(reach-around build --gated-out), then print the PDF"
            ) from exc
        return None
    try:
        staged_table = load_price_table(table_path, lock_fd=lock_fd)
    except PriceTableError as exc:
        raise PdfError(
            "the gated page has no valid sponsor price table; nothing was "
            "written. Rebuild the site first "
            "(reach-around build --gated-out), then print the PDF"
        ) from exc
    measures = _measures(kit, numbers, config, False)
    try:
        expected_table = build_price_table(
            kit.rate_card,
            measures,
            generated=staged_table.generated,
        )
    except PriceTableError as exc:
        raise PdfError(
            "the gated page's sponsor price table is out of date with the "
            "current audience figures; nothing was written. Rebuild the site "
            "first (reach-around build --gated-out), then print the PDF"
        ) from exc
    if staged_table != expected_table:
        raise PdfError(
            "the gated page was built from a different rate card or audience "
            "figures; nothing was written. Rebuild the site first "
            "(reach-around build --gated-out), then print the PDF"
        )
    build_state = _sponsor_staleness(staged_table, staged_table.generated)
    actual_day = max(created, utc_today())
    for day in (created, actual_day):
        if _sponsor_staleness(staged_table, day) != build_state:
            raise PdfError(
                "the gated page's sponsorship pricing staleness changed since the "
                "build; nothing was written. Rebuild the site first "
                "(reach-around build --gated-out), then print the PDF"
            )
    try:
        recorded = read_binding(gated_dir / BINDING_FILE, lock_fd)
        gated_bytes = read_anchored(gated_dir / GATED_FILE, MAX_PAGE_BYTES, lock_fd)
    except (ValueError, AnchoredReadError) as exc:
        raise PdfError(
            "the gated page has no valid build binding; nothing was written. "
            "Rebuild the site first (reach-around build --gated-out), then "
            "print the PDF"
        ) from exc
    if (
        recorded["policy"] != policy_fingerprint()
        or recorded["measures"] != rows_digest(measures)
        or recorded["gated_page"] != sha256_text(gated_bytes)
    ):
        raise PdfError(
            "the gated page does not match its build binding; nothing was "
            "written. Rebuild the site first "
            "(reach-around build --gated-out), then print the PDF"
        )
    return staged_table


def build_kit_pdf(
    config: SiteConfig,
    *,
    gated_dir: Path,
    site_dir: Path,
    out_dir: Path,
    name: str,
    created: date,
    chromium: Path | None = None,
    overwrite: bool = False,
    protect: Sequence[Path] = (),
    numbers: Numbers | None = None,
    imported: ImportedHistory | None = None,
) -> PdfResult:
    """Make the private PDF; see the module doc. ``protect`` lists more
    directories the output may not be in (the config's directory)."""
    kit = config.kit
    if kit is None or (
        not kit.has_gated_content
        and not has_sponsor_section(config)
        and not any(
            m.block == "derived" for m in _measures(kit, numbers, config, False)
        )
    ):
        raise PdfError(
            "the config has no gated media kit content (partners, case studies, "
            "packages, rates, sponsorship pricing, engagement, testimonials, "
            "demographics or a disclosure statement); there is nothing private to print"
        )
    enforce_display_policy(kit)
    check_policy_record(gated_dir / GATED_POLICY_FILE, "gated page")
    check_name(name)
    target_dir = confine_out_dir(out_dir, [gated_dir, site_dir, *protect])
    # a shared lock on the gated directory while the page and its policy record
    # are read, so a build cannot replace them in between, and a directory a
    # build left half replaced is refused
    try:
        with gated_lock(gated_dir, exclusive=False) as lock_fd:
            try:
                check_no_pending_commit(gated_dir, lock_fd)
            except ValueError as exc:
                raise PdfError(str(exc)) from exc
            check_policy_record(gated_dir / GATED_POLICY_FILE, "gated page", lock_fd)
            sponsor_table = _check_sponsor_table(
                config,
                kit,
                numbers,
                gated_dir=gated_dir,
                created=created,
                lock_fd=lock_fd,
            )
            staged = stage_page(gated_dir, site_dir)
    except GatedLockError as exc:
        raise PdfError(str(exc)) from exc
    return _print(
        config,
        kit,
        staged.html,
        target_dir=target_dir,
        name=name,
        created=created,
        renderer=chromium_renderer(chromium, isolation="netns"),
        overwrite=overwrite,
        numbers=numbers,
        imported=imported,
        public=False,
        forbidden=[gated_dir, site_dir, *protect],
        sponsor_table=sponsor_table,
    )


def build_public_kit_pdf(
    config: SiteConfig,
    *,
    site_dir: Path,
    out_dir: Path,
    name: str,
    created: date,
    renderer: Renderer,
    overwrite: bool = False,
    protect: Sequence[Path] = (),
    numbers: Numbers | None = None,
    imported: ImportedHistory | None = None,
) -> PdfResult:
    """Make the public-half PDF (``kit pdf --public``): the page the site
    publishes at ``/kit/``, with the gate form dropped and a "Valid as of" line
    for ``created``, through the same display policy, staging, renderer, scrub,
    text check and confined private write as the private PDF. The text check also
    fails if any gated or owner-report-only value is in the result."""
    kit = config.kit
    if kit is None:
        raise PdfError("the config has no media kit; there is nothing to print")
    enforce_display_policy(kit)
    check_policy_record(site_dir / POLICY_FILE, "public page")
    check_name(name)
    target_dir = confine_out_dir(out_dir, [site_dir, *protect])
    staged = stage_page(site_dir, site_dir, public=True, valid_as_of=created)
    return _print(
        config,
        kit,
        staged.html,
        target_dir=target_dir,
        name=name,
        created=created,
        renderer=renderer,
        overwrite=overwrite,
        numbers=numbers,
        imported=imported,
        public=True,
        forbidden=[site_dir, *protect],
    )


def _link_page_counts(
    config: SiteConfig, numbers: Numbers | None, created: date
) -> dict[str, list[int]]:
    """The link page's counts, resolved on both days the staged page may have
    used, so a group the page withheld is not expected in the text."""
    found: dict[str, list[int]] = {}
    for day in {utc_today(), created}:
        for platform, counts in platform_counts(config, numbers, day).items():
            found.setdefault(platform, []).extend(counts)
    return found


def _print(
    config: SiteConfig,
    kit: KitConfig,
    html: str,
    *,
    target_dir: Path,
    name: str,
    created: date,
    renderer: Renderer,
    overwrite: bool,
    numbers: Numbers | None,
    imported: ImportedHistory | None,
    public: bool,
    forbidden: Sequence[Path] = (),
    text_check: Callable[[str], None] | None = None,
    sponsor_table: PriceTable | None = None,
) -> PdfResult:
    """Render, scrub, check and write one staged page. Shared by both kinds."""
    with private_workdir() as work:
        raw = renderer(html, work)
        if len(raw) > MAX_PDF_BYTES:
            raise PdfError(f"the PDF is larger than {MAX_PDF_BYTES} bytes")
        final = scrub_pdf(raw, title=kit.title, created=created)
        for trace in (str(work), os.path.expanduser("~"), getpass.getuser()):
            if len(trace) >= 4 and trace.encode() in final:
                raise PdfError("the PDF holds a path or user name from this machine")
    try:
        pages = extract_pages(final)
    except PdfTextError as exc:
        raise PdfError(f"the PDF text could not be checked: {exc}") from exc
    if len(pages) > MAX_PAGES:
        raise PdfError(f"the PDF has {len(pages)} pages, more than {MAX_PAGES}")
    day = live_since(config, utc_today())
    if text_check is not None:
        text_check("\n".join(pages))
    else:
        check_text(
            kit,
            "\n".join(pages),
            numbers,
            None if day is None else cutover_label(day),
            public=public,
            valid_as_of_text=valid_as_of_text(created) if public else None,
            imported=imported,
            live_day=day,
            platform_counts=_link_page_counts(config, numbers, created),
            config=config,
            check_days=(utc_today(), created),
            sponsor_table=sponsor_table,
        )
    path = write_private(
        target_dir, name, final, overwrite=overwrite, forbidden=forbidden
    )
    return PdfResult(path=path, pages=len(pages), size=len(final))
