# SPDX-License-Identifier: Apache-2.0
"""Hostname and address checks, and a pinned HTTPS transport (standard library).

The transport resolves the name itself, requires EVERY answer to be a public
address, then connects to the checked address while keeping the original name
for the Host header and the TLS server name. Nothing here reads proxy
variables. Errors carry the host as configured and a reason, never an address.
"""

from __future__ import annotations

import http.client
import ipaddress
import itertools
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

Reason = Literal[
    "headers",
    "scheme",
    "port",
    "host_syntax",
    "non_public_address",
    "no_address",
    "resolution_failed",
    "resolution_timeout",
    "resolution_busy",
    "connect_failed",
    "tls_failed",
    "timeout",
]

_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain", ".home.arpa")


class EgressBlocked(Exception):
    """A request was refused before or while connecting."""

    def __init__(self, reason: Reason, host: str = "") -> None:
        self.reason: Reason = reason
        self.host = host[:253]
        super().__init__(f"{reason}: {self.host}" if self.host else reason)


_FORBIDDEN_HEADERS = frozenset(
    {
        "host",
        "connection",
        "transfer-encoding",
        "content-length",
        "proxy-authorization",
        "proxy-connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
    }
)


def reject_authority_headers(headers: Mapping[str, str], host: str = "") -> None:
    """Reject malformed, duplicate, authority and hop-by-hop fields."""
    seen: set[str] = set()
    for name, value in headers.items():
        if not isinstance(name, str) or not re.fullmatch(
            r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name
        ):
            raise EgressBlocked("headers", host)
        folded = name.casefold()
        if (
            folded in seen
            or folded in _FORBIDDEN_HEADERS
            or not isinstance(value, str)
            or any(c in value for c in "\r\n\x00")
        ):
            raise EgressBlocked("headers", host)
        seen.add(folded)


def validate_hostname(host: str) -> str:
    """Return the lowercase ASCII (IDNA) form of a public-looking host name.

    Refuses IP literals in any notation, single-label names, ``localhost`` and
    local suffixes, userinfo, ports, paths, whitespace, control characters,
    ``%``, empty labels and a trailing dot.
    """
    if not isinstance(host, str) or not host or len(host) > 253 * 4:
        raise EgressBlocked("host_syntax", str(host)[:80])
    if any(ch.isspace() or not ch.isprintable() for ch in host) or any(
        ch in host for ch in "@:/\\?#%[]"
    ):
        raise EgressBlocked("host_syntax", host[:80])
    try:
        ascii_host = host.lower().encode("idna").decode("ascii")
    except UnicodeError:
        raise EgressBlocked("host_syntax", host[:80]) from None
    ascii_host = ascii_host.lower()
    labels = ascii_host.split(".")
    if len(ascii_host) > 253 or len(labels) < 2:
        raise EgressBlocked("host_syntax", host[:80])
    if not all(_LABEL.match(label) for label in labels):
        raise EgressBlocked("host_syntax", host[:80])
    # 2130706433, 0x7f.1, 127.1 and friends: a real top-level label is never
    # purely numeric and never a hex or octal number
    tld = labels[-1]
    if tld.isdigit() or re.fullmatch(r"0x[0-9a-f]*", tld):
        raise EgressBlocked("host_syntax", host[:80])
    if ascii_host == "localhost" or ascii_host.endswith(_LOCAL_SUFFIXES):
        raise EgressBlocked("host_syntax", host[:80])
    return ascii_host


def is_public_address(
    value: str | ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """True only for globally routable unicast addresses.

    IPv4-mapped, NAT64 and 6to4 addresses are unwrapped and the embedded IPv4
    address is checked; Teredo is refused outright.
    """
    try:
        ip = ipaddress.ip_address(value) if isinstance(value, str) else value
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public_address(ip.ipv4_mapped)
        packed = ip.packed
        if ip in ipaddress.ip_network("64:ff9b::/96"):
            return is_public_address(ipaddress.IPv4Address(packed[12:]))
        if ip in ipaddress.ip_network("2002::/16"):
            return is_public_address(ipaddress.IPv4Address(packed[2:6]))
        if ip in ipaddress.ip_network("2001::/32"):
            return False
    return bool(ip.is_global) and not (
        ip.is_multicast
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_private
        or ip.is_reserved
        or ip.is_unspecified
    )


Resolver = Callable[[str, int], list[str]]


# Hard cap on lookup threads alive at once. getaddrinfo cannot be interrupted, so
# a timed-out lookup keeps its thread until the resolver answers; without a cap a
# run against a black-holed resolver would pile up threads. Callers asking for the
# same name while a lookup is in flight share that lookup instead of starting one.
MAX_RESOLVER_THREADS = 8
# At most this many distinct validated addresses are tried per fetch, so a
# hostile answer set cannot fan one request out into many connections.
MAX_CONNECT_ADDRESSES = 4
# At most this many resolver answers are kept, validated and considered; the
# rest are dropped. This bounds our own per-answer work (validation, dedupe,
# connection attempts). It does NOT bound what socket.getaddrinfo allocates
# or parses: that call builds its whole list before we see it, and the
# resolve time is bounded only by the request deadline.
MAX_DNS_ANSWERS = 32


class _Lookup:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.answers: list[str] | None = None
        self.failed = False


_lookups: dict[tuple[str, int], _Lookup] = {}
_lookups_lock = threading.Lock()


def _start_lookup(host: str, port: int) -> _Lookup:
    with _lookups_lock:
        existing = _lookups.get((host, port))
        if existing is not None:
            return existing
        if len(_lookups) >= MAX_RESOLVER_THREADS:
            raise EgressBlocked("resolution_busy", host)
        lookup = _Lookup()
        _lookups[(host, port)] = lookup

    def work() -> None:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            lookup.answers = [
                str(info[4][0]) for info in itertools.islice(infos, MAX_DNS_ANSWERS)
            ]
        except Exception:
            lookup.failed = True
        finally:
            _forget(host, port, lookup)
            lookup.done.set()

    worker = threading.Thread(target=work, daemon=True)
    try:
        worker.start()
    except Exception:
        # no thread, so no worker will ever clear this entry: do it here, and
        # release anyone already waiting on it
        lookup.failed = True
        _forget(host, port, lookup)
        lookup.done.set()
        raise EgressBlocked("resolution_failed", host) from None
    return lookup


def _forget(host: str, port: int, lookup: _Lookup) -> None:
    """Drop this exact lookup from the table (never a newer one for the name)."""
    with _lookups_lock:
        if _lookups.get((host, port)) is lookup:
            del _lookups[(host, port)]


def wait_for_idle_resolvers(timeout: float) -> bool:
    """Wait until no lookup thread is alive (for tests); True if none remain."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with _lookups_lock:
            if not _lookups:
                return True
        time.sleep(0.01)
    with _lookups_lock:
        return not _lookups


def system_resolver(host: str, port: int, *, timeout: float = 5.0) -> list[str]:
    """``getaddrinfo`` on a shared, capped worker thread; a stall cannot hang us."""
    lookup = _start_lookup(host, port)
    if not lookup.done.wait(timeout):
        raise EgressBlocked("resolution_timeout", host)
    if lookup.failed or lookup.answers is None:
        raise EgressBlocked("resolution_failed", host)
    return list(lookup.answers)


@dataclass(frozen=True)
class TransportRequest:
    host: str
    path: str  # path and query, already encoded
    headers: Mapping[str, str] = field(repr=False)
    method: str = "GET"
    body: bytes | None = None
    port: int = 443
    deadline: float = 0.0  # time.monotonic() value; 0 means "use the default"
    max_bytes: int = 262_144


@dataclass(frozen=True)
class RawResponse:
    status: int
    headers: Mapping[str, str]  # lower-case names
    body: bytes  # at most max_bytes + 1 bytes were read


Transport = Callable[[TransportRequest], RawResponse]
Connector = Callable[[str, int, float], socket.socket]
Wrapper = Callable[[socket.socket, str], socket.socket]


def _default_connector(address: str, port: int, timeout: float) -> socket.socket:
    return socket.create_connection((address, port), timeout=timeout)


def _default_wrapper(sock: socket.socket, server_hostname: str) -> socket.socket:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context.wrap_socket(sock, server_hostname=server_hostname)


class _Watchdog:
    """Closes every registered socket at an absolute deadline.

    Per-operation socket timeouts cannot bound the total: a server that drips
    one byte at a time never trips them. This timer shuts the connection down
    when the deadline passes, which wakes any blocked connect, TLS handshake,
    send or read from another thread.

    Every shutdown and close happens under one lock, and ``stop`` marks the
    watchdog stopped under that lock before it closes anything, so a timer
    callback that is running (or already queued) can never call ``shutdown`` on
    a descriptor number that has been closed and handed to someone else.
    """

    def __init__(self, seconds: float) -> None:
        self.fired = False
        self._stopped = False
        self._lock = threading.Lock()
        self._socks: list[socket.socket] = []
        self._timer = threading.Timer(max(seconds, 0.0), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def add(self, sock: socket.socket, host: str = "") -> None:
        """Watch the connection behind ``sock``; fail closed if that is impossible.

        Wrapping a socket in TLS detaches the raw object (its descriptor
        becomes -1), so holding the raw socket would cut nothing. A duplicate
        descriptor stays valid and refers to the same connection, and
        ``shutdown`` acts on the connection, so it reaches whatever object is
        really in use, including a handshake that is still running. If no
        duplicate can be made the connection would run without a deadline, so
        it is shut down and refused.
        """
        try:
            watched = sock.dup()
        except OSError:
            self._kill(sock)
            self._close(sock)
            raise EgressBlocked("timeout", host) from None
        with self._lock:
            if self._stopped:
                self._close(watched)
                return
            if self.fired:
                self._kill(watched)
            self._socks.append(watched)

    def _fire(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self.fired = True
            for sock in self._socks:
                self._kill(sock)

    @staticmethod
    def _kill(sock: socket.socket) -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except (OSError, ValueError):
            pass

    @staticmethod
    def _close(sock: socket.socket) -> None:
        try:
            sock.close()
        except OSError:
            pass

    def stop(self) -> None:
        self._timer.cancel()
        with self._lock:  # waits for a fire in progress
            self._stopped = True
            socks, self._socks = self._socks, []
            for sock in socks:
                self._close(sock)


class _PinnedConnection(http.client.HTTPSConnection):
    """HTTPS to a checked address; Host header and TLS name stay the host name."""

    def __init__(
        self,
        host: str,
        address: str,
        timeout: float,
        connector: Connector,
        wrapper: Wrapper,
        watchdog: _Watchdog,
    ) -> None:
        super().__init__(host, 443, timeout=timeout)
        self._address = address
        self._connector = connector
        self._wrapper = wrapper
        self._watchdog = watchdog

    def connect(self) -> None:
        sock = self._connector(self._address, 443, float(self.timeout or 10.0))
        self._watchdog.add(
            sock, self.host
        )  # before the handshake: a stalled one is cut
        self.sock = self._wrapper(sock, self.host)


class HttpsTransport:
    """The default ``Transport``: resolve, check every answer, connect pinned.

    One absolute deadline covers resolve, connect, TLS handshake, send, header
    parse and body read.
    """

    def __init__(
        self,
        *,
        resolver: Resolver | None = None,
        connector: Connector = _default_connector,
        wrapper: Wrapper = _default_wrapper,
        clock: Callable[[], float] = time.monotonic,
        total_timeout: float = 10.0,
    ) -> None:
        self._resolver = resolver
        self._connector = connector
        self._wrapper = wrapper
        self._clock = clock
        self._total = total_timeout

    def __call__(self, request: TransportRequest) -> RawResponse:
        host = validate_hostname(request.host)
        reject_authority_headers(request.headers, host)
        if request.port != 443:
            raise EgressBlocked("port", host)
        deadline = request.deadline or (self._clock() + self._total)
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise EgressBlocked("timeout", host)
        if self._resolver is None:
            answers = system_resolver(host, 443, timeout=remaining)
        else:
            answers = self._resolver(host, 443)
        # keep at most the cap, so validation and dedupe below do bounded work
        answers = list(itertools.islice(answers, MAX_DNS_ANSWERS))
        if not answers:
            raise EgressBlocked("no_address", host)
        # every answer must be public; a mixed set is refused whole
        if not all(is_public_address(answer) for answer in answers):
            raise EgressBlocked("non_public_address", host)
        # checked answers only, in order, capped (the deadline stays the other bound)
        addresses = list(dict.fromkeys(answers))[:MAX_CONNECT_ADDRESSES]
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise EgressBlocked("timeout", host)
        watchdog = _Watchdog(remaining)
        try:
            conn = self._connect_any(host, addresses, deadline, watchdog)
        except BaseException:
            watchdog.stop()
            raise
        try:
            try:
                conn.request(
                    request.method,
                    request.path,
                    body=request.body,
                    headers=dict(request.headers),
                )
                if conn.sock is not None:
                    conn.sock.settimeout(max(deadline - self._clock(), 0.001))
                response = conn.getresponse()
                body = self._read(conn, response, deadline, request.max_bytes + 1, host)
                headers = {key.lower(): value for key, value in response.getheaders()}
                if watchdog.fired:  # a cut connection can look like a short body
                    raise EgressBlocked("timeout", host)
                return RawResponse(response.status, headers, body)
            except EgressBlocked:
                raise
            except TimeoutError:
                raise EgressBlocked("timeout", host) from None
            except ssl.SSLError:
                raise EgressBlocked(
                    "timeout" if watchdog.fired else "tls_failed", host
                ) from None
            except (OSError, http.client.HTTPException, ValueError):
                raise EgressBlocked(
                    "timeout" if watchdog.fired else "connect_failed", host
                ) from None
        finally:
            watchdog.stop()
            conn.close()

    def _connect_any(
        self,
        host: str,
        addresses: list[str],
        deadline: float,
        watchdog: _Watchdog,
    ) -> _PinnedConnection:
        """Connect (and finish TLS) to the first checked address that answers.

        Only the connection step is retried: nothing has been sent yet, so a
        request is never replayed. Every address comes from the one validated
        answer set, and the one absolute deadline covers all attempts.
        """
        failure: EgressBlocked | None = None
        for index, address in enumerate(addresses):
            remaining = deadline - self._clock()
            if remaining <= 0 or watchdog.fired:
                raise EgressBlocked("timeout", host)
            share = remaining / (len(addresses) - index)
            conn = _PinnedConnection(
                host, address, share, self._connector, self._wrapper, watchdog
            )
            try:
                conn.connect()
            except TimeoutError:
                # The socket timeout is the remaining deadline, so it can expire
                # just before the watchdog thread runs: that is still the
                # deadline, not a refused connection.
                conn.close()
                if index == len(addresses) - 1 or self._clock() >= deadline:
                    raise EgressBlocked("timeout", host) from None
                failure = EgressBlocked("timeout", host)
            except ssl.SSLError:
                conn.close()
                failure = EgressBlocked("tls_failed", host)
            except (OSError, http.client.HTTPException, ValueError):
                conn.close()
                failure = EgressBlocked("connect_failed", host)
            else:
                conn.timeout = max(deadline - self._clock(), 0.001)
                return conn
        if watchdog.fired:
            raise EgressBlocked("timeout", host)
        raise failure or EgressBlocked("connect_failed", host)

    def _read(
        self,
        conn: http.client.HTTPSConnection,
        response: http.client.HTTPResponse,
        deadline: float,
        limit: int,
        host: str,
    ) -> bytes:
        chunks: list[bytes] = []
        size = 0
        while size < limit:
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise EgressBlocked("timeout", host)
            if conn.sock is not None:
                conn.sock.settimeout(remaining)
            chunk = response.read(min(8192, limit - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks)


def local_http(request: TransportRequest) -> RawResponse:
    """Send an owner-configured request to an IPv4 loopback endpoint only."""
    if request.host not in ("localhost", "127.0.0.1"):
        raise EgressBlocked("host_syntax")
    if not 1 <= request.port <= 65535:
        raise EgressBlocked("port")
    deadline = request.deadline or (time.monotonic() + 10.0)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise EgressBlocked("timeout")
    watchdog = _Watchdog(remaining)
    conn = http.client.HTTPConnection("127.0.0.1", request.port, timeout=remaining)
    try:
        conn.connect()
        if conn.sock is None:
            raise EgressBlocked("connect_failed")
        watchdog.add(conn.sock)
        conn.request(
            request.method,
            request.path,
            body=request.body,
            headers=dict(request.headers),
        )
        response = conn.getresponse()
        body = response.read(request.max_bytes + 1)
        if watchdog.fired or time.monotonic() >= deadline:
            raise EgressBlocked("timeout")
        return RawResponse(response.status, {}, body)
    except TimeoutError:
        raise EgressBlocked("timeout") from None
    except (OSError, http.client.HTTPException, ValueError):
        raise EgressBlocked("timeout" if watchdog.fired else "connect_failed") from None
    finally:
        watchdog.stop()
        conn.close()
