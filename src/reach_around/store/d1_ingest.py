# SPDX-License-Identifier: Apache-2.0
"""``D1IngestStore``: the ``Store`` that also sends snapshots to the Worker (#1219).

Collectors stay in Python and write through an authenticated ingest route, never
a D1 token (docs/design/storage-architecture.md, section 5.2). This store wraps
the local store, which stays the offline implementation and the read path (the
design keeps it as a cache for one release), and forwards what the local store
accepted to ``POST /i/snapshots``. Raw files go to ``POST /i/imports``.

Order of a write: every row is checked against the shared ingest rules first
(nothing is stored if one fails), then the local store writes, then the batch is
sent. A failed send raises ``StoreError`` after the local write; sending the same
batch again is safe because the route stores each key once.

Fail closed: no credentials, a bad host, a disabled route (204), a refused
credential or a refused batch all raise ``StoreError``. Messages carry a stable
code, never a row value or a credential.

The network goes only through ``reach_around.net.egress`` (public addresses,
HTTPS on 443, one deadline). ``kv_*`` stay local on purpose: the route is
write-only and a compare-and-set needs a read.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from reach_around.net.egress import (
    EgressBlocked,
    HttpsTransport,
    Transport,
    TransportRequest,
    validate_hostname,
)
from reach_around.store import ingest_wire as wire
from reach_around.store.base import Db, Store, purge_platform_history
from reach_around.store.migrate import MigrationStatus
from reach_around.store.models import (
    Access,
    Observation,
    Run,
    SeriesKey,
    StoreError,
    WriteResult,
    check_utc,
)

SNAPSHOTS_PATH = "/i/snapshots"
IMPORTS_PATH = "/i/imports"
_CREDENTIAL = re.compile(r"[A-Za-z0-9._-]{8,256}")
_MAX_ANSWER_BYTES = 65_536


class D1IngestStore:
    """A ``Store`` whose accepted snapshots are also sent to the ingest route."""

    def __init__(
        self,
        local: Store,
        *,
        host: str,
        client_id: str,
        client_secret: str,
        transport: Transport | None = None,
        owner_platforms: frozenset[str] = frozenset(),
    ) -> None:
        for credential in (client_id, client_secret):
            if not isinstance(credential, str) or not _CREDENTIAL.fullmatch(credential):
                raise StoreError("ingest_credentials_missing")
        try:
            self._host = validate_hostname(host)
        except EgressBlocked:
            raise StoreError("ingest_host_invalid") from None
        self._owner_platforms = owner_platforms
        self._local = local
        self._headers = {
            "CF-Access-Client-Id": client_id,
            "CF-Access-Client-Secret": client_secret,
            "User-Agent": "reach-around-ingest",
        }
        self._transport: Transport = (
            HttpsTransport() if transport is None else transport
        )
        self.db: Db = local.db

    # -- the local store stays the read path -----------------------------------

    def migrate(self) -> int:
        return self._local.migrate()

    def migration_status(self) -> MigrationStatus:
        return self._local.migration_status()

    def purge_expired(self, today: date) -> int:
        """Purges the local copy. The Worker's hourly job purges the cloud copy."""
        removed = purge_platform_history(
            self.db, wire.YOUTUBE_PLATFORM, today, wire.YOUTUBE_MAX_RETENTION_DAYS
        )
        # Match the observation cache's inclusive UTC cutoff day.
        before = today - timedelta(days=wire.YOUTUBE_MAX_RETENTION_DAYS - 1)
        removed += self.db.execute(
            "DELETE FROM runs WHERE platform = ? AND ts < ?",
            (wire.YOUTUBE_PLATFORM, before.isoformat()),
        )
        return removed + self._local.purge_expired(today)

    def series(self, key: SeriesKey, *, since: date | None = None) -> list[Observation]:
        return self._local.series(key, since=since)

    def latest(self, key: SeriesKey) -> Observation | None:
        return self._local.latest(key)

    def keys(self) -> list[SeriesKey]:
        return self._local.keys()

    def revisions(self, key: SeriesKey, day: date) -> list[Observation]:
        return self._local.revisions(key, day)

    def last_run(self, platform: str, account: str) -> Run | None:
        return self._local.last_run(platform, account)

    def last_ok(self, platform: str, account: str) -> datetime | None:
        return self._local.last_ok(platform, account)

    def stale_since(self, platform: str, account: str) -> date | None:
        return self._local.stale_since(platform, account)

    def kv_get(self, key: str) -> str | None:
        return self._local.kv_get(key)

    def kv_set(self, key: str, value: str) -> None:
        self._local.kv_set(key, value)

    def kv_cas(self, key: str, expected: str | None, new: str) -> bool:
        return self._local.kv_cas(key, expected, new)

    # -- writes ----------------------------------------------------------------

    def write(
        self,
        observations: Sequence[Observation],
        *,
        now: datetime,
        settle_days: int = wire.SETTLE_DAYS,
    ) -> WriteResult:
        check_utc(now)
        if settle_days != wire.SETTLE_DAYS:
            raise ValueError("D1IngestStore requires settle_days == 3")
        rows = [wire.encode_observation(obs) for obs in observations]
        for row in rows:
            code = wire.check_row(row, now)
            if code is not None:
                raise StoreError(f"ingest_rule:{code}")
        result = self._local.write(observations, now=now, settle_days=settle_days)
        accepted = [
            row
            for row in rows
            if wire.refusal(row, now, settle_days) is None
            and (row["access"] == "public" or row["platform"] in self._owner_platforms)
        ]
        for start in range(0, len(accepted), wire.MAX_ROWS):
            self._send_snapshots(accepted[start : start + wire.MAX_ROWS], [])
        return result

    def record_run(self, run: Run, *, access: Access | None = None) -> None:
        # Unclassified runs use owner rules for validation and stay local.
        payload = wire.encode_run(run, access=access or Access.OWNER)
        code = wire.check_run(payload, datetime.now(UTC))
        if code is not None:
            raise StoreError(f"ingest_rule:{code}")
        self._local.record_run(run)
        if access is Access.PUBLIC or (
            access is Access.OWNER and run.platform in self._owner_platforms
        ):
            self._send_snapshots([], [payload])

    def upload_import(
        self,
        platform: str,
        data: bytes,
        *,
        access: Access,
        expires_on: date,
        rows_imported: int,
        now: datetime,
    ) -> Literal["stored", "duplicate"]:
        """Send one raw file to the private bucket; the same bytes are stored once."""
        check_utc(now)
        if not isinstance(data, bytes) or not 0 < len(data) <= wire.MAX_IMPORT_BYTES:
            raise StoreError("ingest_rule:bad_size")
        digest = hashlib.sha256(data).hexdigest()
        code = wire.check_import(
            platform, access.value, digest, rows_imported, expires_on.isoformat(), now
        )
        if code is not None:
            raise StoreError(f"ingest_rule:{code}")
        if access is Access.OWNER and platform not in self._owner_platforms:
            raise StoreError("ingest_owner_platform_disabled")
        query = (
            f"platform={platform}&access={access.value}&sha256={digest}"
            f"&rows={int(rows_imported)}&expires_on={expires_on.isoformat()}"
        )
        answer = self._post(f"{IMPORTS_PATH}?{query}", data, "application/octet-stream")
        status = answer.get("status")
        if status not in ("stored", "duplicate"):
            raise StoreError("ingest_failed")
        return "stored" if status == "stored" else "duplicate"

    # -- the wire --------------------------------------------------------------

    def _send_snapshots(
        self,
        observations: Sequence[Mapping[str, object]],
        runs: Sequence[Mapping[str, object]],
    ) -> dict[str, object]:
        try:
            body = wire.encode_batch(observations, runs)
        except ValueError:
            raise StoreError("ingest_rule:bad_size") from None
        answer = self._post(SNAPSHOTS_PATH, body, "application/json")
        inserted = answer.get("inserted")
        unchanged = answer.get("unchanged")
        recorded = answer.get("runs")
        refused = answer.get("refused")
        if (
            type(inserted) is not int
            or type(unchanged) is not int
            or type(recorded) is not int
            or inserted < 0
            or unchanged < 0
            or inserted + unchanged != len(observations)
            or recorded != len(runs)
            or not isinstance(refused, list)
            or refused
        ):
            raise StoreError("ingest_mismatch")
        return answer

    def _post(self, path: str, body: bytes, content_type: str) -> dict[str, object]:
        request = TransportRequest(
            host=self._host,
            path=path,
            headers={**self._headers, "Content-Type": content_type},
            method="POST",
            body=body,
            max_bytes=_MAX_ANSWER_BYTES,
        )
        try:
            response = self._transport(request)
        except EgressBlocked as exc:
            raise StoreError(f"ingest_unreachable:{exc.reason}") from None
        if response.status == 204:
            raise StoreError("ingest_disabled")
        if response.status in (401, 403):
            raise StoreError("ingest_denied")
        if response.status in (400, 409, 413):
            raise StoreError("ingest_refused")
        if response.status == 503:
            raise StoreError("ingest_unavailable")
        if response.status != 200 or len(response.body) > _MAX_ANSWER_BYTES:
            raise StoreError("ingest_failed")
        try:
            answer = json.loads(response.body)
        except ValueError:
            raise StoreError("ingest_failed") from None
        if not isinstance(answer, dict):
            raise StoreError("ingest_failed")
        return answer
