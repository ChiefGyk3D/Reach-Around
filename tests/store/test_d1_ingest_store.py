# SPDX-License-Identifier: Apache-2.0
"""``D1IngestStore`` against the shared contracts and the shared ingest spec (#1219).

The "Worker" here is ``FakeIngest``: a stand-in for the ingest route that applies the
Python reference rules (``ingest_wire``) and keeps the public and owner destinations in
two separate dicts, so the wall can be asserted. The real route is covered by
``worker/test/snapshots_ingest.test.ts`` against the same ``snapshots_ingest.json``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from contract import NOW, StoreContract, agg, at, snap

from reach_around.net.egress import EgressBlocked, RawResponse, TransportRequest
from reach_around.store import (
    Access,
    D1IngestStore,
    Kind,
    Observation,
    Run,
    SeriesKey,
    Source,
    SqliteStore,
    Store,
    StoreError,
)
from reach_around.store import ingest_wire as wire
from reach_around.store.base import _refusal_reason

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "snapshots_ingest.json"
SPEC: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
SPEC_NOW = datetime.strptime(SPEC["now"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
CLIENT_ID = "client-id-example"
CLIENT_SECRET = secrets.token_hex(16)
HOST = "ingest.example.test"
OWNER_SENTINEL = "owner-sentinel-reach"
Key = tuple[str, str, str, str, str, str, str]
Table = dict[Key, dict[str, object]]
Build = Callable[..., D1IngestStore]
HEADERS = {"CF-Access-Client-Id": CLIENT_ID, "CF-Access-Client-Secret": CLIENT_SECRET}


class FakeIngest:
    """The ingest route as the tests need it. It is the transport of the store."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        clock: datetime | None = None,
        refuse_rows: bool = False,
    ) -> None:
        self.enabled = enabled
        self.clock = clock or NOW
        self.refuse_rows = refuse_rows
        self.public: Table = {}
        self.owner: Table = {}
        self.runs: dict[tuple[str, str, str], dict[str, object]] = {}
        self.manifest: dict[str, dict[str, dict[str, object]]] = {
            "public": {},
            "owner_authorized": {},
        }
        self.objects: dict[str, bytes] = {}
        self.requests: list[TransportRequest] = []
        self.answers: list[dict[str, object]] = []
        self.fail: EgressBlocked | None = None
        self.touched = 0  # rows, runs, manifests and objects ever written

    def __call__(self, request: TransportRequest) -> RawResponse:
        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        if request.method != "POST" or not self.enabled:
            return RawResponse(204, {}, b"")
        sent_id = request.headers.get("CF-Access-Client-Id", "")
        sent_secret = request.headers.get("CF-Access-Client-Secret", "")
        if not (
            hmac.compare_digest(sent_id, CLIENT_ID)
            and hmac.compare_digest(sent_secret, CLIENT_SECRET)
        ):
            return RawResponse(403, {}, b"")
        path, _, query = request.path.partition("?")
        body = request.body or b""
        if path == "/i/snapshots":
            return self._snapshots(body)
        if path == "/i/imports":
            return self._imports(query, body)
        return RawResponse(204, {}, b"")

    def _answer(self, status: int, payload: dict[str, object]) -> RawResponse:
        self.answers.append(payload)
        return RawResponse(status, {}, json.dumps(payload).encode())

    def _table(self, row: Mapping[str, object]) -> Table:
        return self.public if wire.route(row) == "public" else self.owner

    def _snapshots(self, body: bytes) -> RawResponse:
        if len(body) > wire.MAX_BODY_BYTES:
            return RawResponse(413, {}, b"")
        try:
            payload = json.loads(body)
        except ValueError:
            return RawResponse(400, {}, b"")
        observations = payload.get("observations", [])
        runs = payload.get("runs", [])
        if len(observations) > wire.MAX_ROWS or len(runs) > wire.MAX_ROWS:
            return RawResponse(413, {}, b"")
        for index, row in enumerate(observations):
            code = wire.check_row(row, self.clock)
            if code is not None:
                return self._answer(400, {"error": code, "index": index})
        for index, run in enumerate(runs):
            code = wire.check_run(run, self.clock)
            if code is not None:
                return self._answer(400, {"error": code, "index": index})
        refused: list[dict[str, object]] = []
        accepted: list[dict[str, object]] = []
        for index, row in enumerate(observations):
            reason = wire.refusal(row, self.clock) if self.refuse_rows else None
            if reason is None:
                accepted.append(row)
            else:
                refused.append({"index": index, "reason": reason})
        for row in accepted:
            for stored in self._table(row):
                same_series = stored[:3] == (
                    row["platform"],
                    row["account"],
                    row["metric"],
                )
                if same_series and stored[3] != row["kind"]:
                    return self._answer(409, {"error": "kind_mismatch"})
        inserted = unchanged = 0
        for row in accepted:
            key: Key = (
                str(row["platform"]),
                str(row["account"]),
                str(row["metric"]),
                str(row["kind"]),
                str(row["day"]),
                str(row["source"]),
                str(row["observed_at"]),
            )
            table = self._table(row)
            if key in table:
                unchanged += 1
                continue
            stored_row = dict(row)
            del stored_row["access"]
            if wire.route(row) == "public":
                del stored_row["expires_on"]
            table[key] = stored_row
            self.touched += 1
            inserted += 1
        for run in runs:
            run_key = (str(run["platform"]), str(run["account"]), str(run["ts"]))
            if run_key not in self.runs:
                self.runs[run_key] = dict(run)
                self.touched += 1
        return self._answer(
            200,
            {
                "inserted": inserted,
                "unchanged": unchanged,
                "refused": refused,
                "runs": len(runs),
            },
        )

    def _imports(self, query: str, body: bytes) -> RawResponse:
        if len(body) > wire.MAX_IMPORT_BYTES or not body:
            return RawResponse(413, {}, b"")
        params = {k: v for k, _, v in (p.partition("=") for p in query.split("&"))}
        rows = params.get("rows", "")
        code = wire.check_import(
            params.get("platform"),
            params.get("access"),
            params.get("sha256"),
            int(rows) if rows.isdigit() else None,
            params.get("expires_on"),
            self.clock,
        )
        if code is not None:
            return self._answer(400, {"error": code})
        digest = hashlib.sha256(body).hexdigest()
        if digest != params["sha256"]:
            return self._answer(400, {"error": "hash_mismatch"})
        manifest = self.manifest[params["access"]]
        if digest in manifest:
            return self._answer(200, {"status": "duplicate"})
        prefix = "public" if params["access"] == "public" else "owner"
        self.objects[f"imports/{prefix}/{params['platform']}/{digest}"] = body
        manifest[digest] = {"platform": params["platform"], "bytes": len(body)}
        self.touched += 2
        return self._answer(200, {"status": "stored"})


def forged(fake: FakeIngest, *rows: dict[str, object]) -> RawResponse:
    """Post rows straight to the route, as a client that skipped its own checks."""
    return fake(
        TransportRequest(
            host=HOST,
            path="/i/snapshots",
            headers=HEADERS,
            method="POST",
            body=wire.encode_batch(list(rows)),
        )
    )


@pytest.fixture
def fake() -> FakeIngest:
    return FakeIngest()


@pytest.fixture
def build(tmp_path: Path) -> Iterator[Build]:
    opened: list[SqliteStore] = []

    def make(transport: FakeIngest, **overrides: Any) -> D1IngestStore:
        local = SqliteStore(tmp_path / f"s{len(opened)}" / "s.db")
        local.migrate()
        opened.append(local)
        settings: dict[str, Any] = {
            "host": HOST,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "transport": transport,
            "owner_platforms": frozenset({"bluesky", "youtube"}),
        }
        settings.update(overrides)
        return D1IngestStore(local, **settings)

    yield make
    for local in opened:
        local.close()


@pytest.fixture
def store(build: Build, fake: FakeIngest) -> Store:
    return build(fake)


class TestD1IngestStoreContract(StoreContract):
    """Every backend-independent store test, through the ingest store."""

    def test_owner_row_without_expiry_is_kept(self, store: Store) -> None:
        # The one deliberate difference: the owner database has `expires_on NOT NULL`,
        # so an owner row with no expiry is refused loudly instead of kept forever.
        with pytest.raises(StoreError, match="owner_no_expiry"):
            store.write([snap(4, metric="reach", access=Access.OWNER)], now=NOW)
        assert store.purge_expired(date(2030, 1, 1)) == 0
        assert store.series(SeriesKey("bluesky", "example", "reach")) == []


# -- the shared spec ----------------------------------------------------------------


def _row(base: Mapping[str, Any], vector: Mapping[str, Any]) -> dict[str, Any]:
    row = {**base, **vector["set"]}
    for name in vector.get("drop", []):
        del row[name]
    return row


def test_python_constants_match_the_shared_spec() -> None:
    limits = SPEC["limits"]
    assert wire.MAX_ROWS == limits["max_rows"]
    assert wire.MAX_BODY_BYTES == limits["max_body_bytes"]
    assert wire.MAX_IMPORT_BYTES == limits["max_import_bytes"]
    assert wire.MAX_NOTE_CHARS == limits["max_note_chars"]
    assert wire.MAX_RUN_REASON_CHARS == limits["max_run_reason_chars"]
    assert wire.YOUTUBE_MAX_RETENTION_DAYS == limits["youtube_max_retention_days"] == 29
    assert wire.IMPORT_MAX_RETENTION_DAYS == limits["import_max_retention_days"]
    assert wire.MIN_YEAR == limits["min_year"]
    assert wire.SETTLE_DAYS == SPEC["settle_days"]
    patterns = SPEC["patterns"]
    assert (wire.SLUG, wire.ZONE, wire.DATE, wire.TIMESTAMP, wire.SHA256) == (
        patterns["slug"],
        patterns["zone"],
        patterns["date"],
        patterns["timestamp"],
        patterns["sha256"],
    )
    assert list(wire.FIELDS) == SPEC["fields"]
    enums = SPEC["enums"]
    assert list(wire.KINDS) == enums["kind"]
    assert list(wire.SOURCES) == enums["source"]
    assert list(wire.ACCESSES) == enums["access"]
    assert list(wire.COVERAGES) == enums["coverage"]


@pytest.mark.parametrize("vector", SPEC["vectors"], ids=lambda v: str(v["name"]))
def test_every_row_vector_gets_the_same_verdict_as_the_worker(
    vector: dict[str, Any],
) -> None:
    row = _row(SPEC["base"], vector)
    expect = vector["expect"]
    code = wire.check_row(row, SPEC_NOW)
    if "error" in expect:
        assert code == expect["error"]
        return
    assert code is None
    reason = wire.refusal(row, SPEC_NOW, SPEC["settle_days"])
    if "refused" in expect:
        assert reason == expect["refused"]
    else:
        assert reason is None
        assert wire.route(row) == expect["ok"]


@pytest.mark.parametrize("vector", SPEC["run_vectors"], ids=lambda v: str(v["name"]))
def test_every_run_vector_gets_the_same_verdict_as_the_worker(
    vector: dict[str, Any],
) -> None:
    code = wire.check_run(_row(SPEC["run_base"], vector), SPEC_NOW)
    assert code == vector["expect"].get("error")


@pytest.mark.parametrize("vector", SPEC["import_vectors"], ids=lambda v: str(v["name"]))
def test_every_import_vector_gets_the_same_verdict_as_the_worker(
    vector: dict[str, Any],
) -> None:
    params = _row(SPEC["import_base"], vector)
    code = wire.check_import(
        params["platform"],
        params["access"],
        params["sha256"],
        params["rows"],
        params["expires_on"],
        SPEC_NOW,
    )
    assert code == vector["expect"].get("error")


def test_the_wire_refusals_match_sqlstore_write_for_every_combination() -> None:
    nows = [
        at("2026-10-23T03:00:00Z"),
        at("2026-10-23T19:00:00Z"),
        at("2026-10-24T00:30:00Z"),
        at("2027-03-14T05:00:00Z"),
    ]
    checked = 0
    for zone in ("America/New_York", "UTC", "Asia/Tokyo"):
        for now in nows:
            for offset in range(-6, 3):
                for source in Source:
                    for kind in Kind:
                        try:
                            obs = Observation(
                                platform="bluesky",
                                account="example",
                                metric="m",
                                kind=kind,
                                day=now.date() + timedelta(days=offset),
                                day_tz=zone,
                                observed_at=now - timedelta(minutes=5),
                                value=1,
                                source=source,
                            )
                        except ValueError:
                            continue  # a fetched snapshot must sit on its own local day
                        row = wire.encode_observation(obs)
                        for settle in (0, 3):
                            expected = _refusal_reason(obs, now, settle)
                            assert wire.refusal(row, now, settle) == expected
                            checked += 1
    assert checked > 500


# -- the wall -----------------------------------------------------------------------


def test_rows_are_routed_by_access_and_the_public_row_carries_no_expiry(
    store: Store, fake: FakeIngest
) -> None:
    owner = snap(
        4, metric=OWNER_SENTINEL, access=Access.OWNER, expires_at=date(2026, 12, 1)
    )
    store.write([owner, snap(9)], now=NOW)
    assert [k[2] for k in fake.public] == ["followers"]
    assert [k[2] for k in fake.owner] == [OWNER_SENTINEL]
    for row in fake.public.values():
        assert "access" not in row and "expires_on" not in row
    for row in fake.owner.values():
        assert row["expires_on"] == "2026-12-01" and "access" not in row
    assert OWNER_SENTINEL not in json.dumps(list(fake.public.values()))
    assert "followers" not in json.dumps(list(fake.owner.values()))


def test_an_owner_sentinel_never_reaches_the_public_side_in_any_batch_shape(
    store: Store, fake: FakeIngest
) -> None:
    rows = [
        snap(
            i + 1,
            metric=f"{OWNER_SENTINEL}-{i}",
            access=Access.OWNER,
            expires_at=date(2026, 11, 1),
        )
        for i in range(5)
    ]
    store.write([*rows, snap(1)], now=NOW)
    assert isinstance(store, D1IngestStore)
    store.record_run(Run("bluesky", "example", NOW, True, None), access=Access.PUBLIC)
    public_side = json.dumps(list(fake.public.values()) + list(fake.runs.values()))
    assert OWNER_SENTINEL not in public_side
    assert len(fake.owner) == 5 and len(fake.public) == 1


def test_routing_follows_access_and_nothing_else() -> None:
    public = wire.encode_observation(snap(5))
    owner = wire.encode_observation(
        snap(5, access=Access.OWNER, expires_at=date(2026, 12, 1))
    )
    assert wire.route(public) == wire.destination_of(Access.PUBLIC) == "public"
    assert wire.route(owner) == wire.destination_of(Access.OWNER) == "owner_authorized"


# -- what the generic suite cannot see ------------------------------------------------


def test_the_local_store_stays_the_read_path(store: Store) -> None:
    store.write([snap(7)], now=NOW)
    latest = store.latest(SeriesKey("bluesky", "example", "followers"))
    assert latest is not None and latest.value == 7


def test_a_row_the_route_would_refuse_stops_the_whole_batch_before_anything_is_stored(
    store: Store, fake: FakeIngest
) -> None:
    good = snap(1)
    fine = snap(4, metric="reach", access=Access.OWNER, expires_at=date(2026, 12, 1))
    no_expiry = snap(4, metric="other", access=Access.OWNER)
    with pytest.raises(StoreError, match="owner_no_expiry"):
        store.write([good, fine, no_expiry], now=NOW)
    assert fake.requests == []
    assert store.keys() == []


def test_a_closed_day_is_skipped_locally_and_never_sent(
    store: Store, fake: FakeIngest
) -> None:
    now = at("2026-10-23T14:00:00Z")
    result = store.write([snap(5, "2026-10-22T14:00:00Z")], now=now)
    assert [r.reason for r in result.refused] == ["day_closed"]
    assert fake.requests == []


def test_the_route_skips_a_row_its_own_clock_refuses(build: Build) -> None:
    ahead = FakeIngest(clock=NOW + timedelta(days=1), refuse_rows=True)
    made = build(ahead)
    with pytest.raises(StoreError, match="ingest_mismatch"):
        made.write([snap(5), snap(6, metric="posts")], now=NOW)
    assert ahead.answers[-1]["refused"] == [
        {"index": 0, "reason": "day_closed"},
        {"index": 1, "reason": "day_closed"},
    ]
    assert ahead.public == {}


def test_a_metric_that_changes_kind_is_refused_by_the_route(
    store: Store, fake: FakeIngest
) -> None:
    store.write([snap(5, metric="thing")], now=NOW)
    clash = agg(5, "2026-10-22", "2026-10-23T14:00:00Z", metric="thing")
    response = forged(fake, wire.encode_observation(clash))
    assert response.status == 409
    assert len(fake.public) == 1


# -- idempotence, batching, failure ---------------------------------------------------


def test_sending_the_same_batch_twice_stores_each_key_once(
    store: Store, fake: FakeIngest
) -> None:
    store.write([snap(7)], now=NOW)
    store.write([snap(7)], now=NOW)
    assert len(fake.public) == 1
    assert [a["inserted"] for a in fake.answers] == [1, 0]
    assert fake.answers[-1]["unchanged"] == 1


def test_a_large_write_is_split_at_the_row_limit(
    store: Store, fake: FakeIngest
) -> None:
    rows = [snap(i, metric=f"metric-{i}", source=Source.TYPED) for i in range(250)]
    store.write(rows, now=NOW)
    assert len(fake.public) == 250
    assert len(fake.requests) == 3
    assert all(len(r.body or b"") <= wire.MAX_BODY_BYTES for r in fake.requests)


def test_a_failed_send_raises_after_the_local_write_and_a_retry_is_safe(
    build: Build,
) -> None:
    fake = FakeIngest()
    made = build(fake)
    fake.fail = EgressBlocked("timeout", HOST)
    with pytest.raises(StoreError, match="ingest_unreachable:timeout"):
        made.write([snap(3)], now=NOW)
    assert made.latest(SeriesKey("bluesky", "example", "followers")) is not None
    assert fake.public == {}
    fake.fail = None
    made.write([snap(3)], now=NOW)  # the local row is unchanged; the send is retried
    assert len(fake.public) == 1


@pytest.mark.parametrize("access", [Access.PUBLIC, Access.OWNER])
def test_classified_runs_forward_printable_reasons(
    build: Build, fake: FakeIngest, access: Access
) -> None:
    store = build(fake)
    run = Run("bluesky", "example", NOW, False, "http 500\x00 caf\u00e9")
    store.record_run(run, access=access)
    (stored,) = fake.runs.values()
    assert stored["reason"] == "http 500? caf?"
    assert stored["access"] == access.value
    assert store.last_run("bluesky", "example") == run


def test_unclassified_and_unapproved_runs_stay_local(
    build: Build, fake: FakeIngest
) -> None:
    store = build(fake, owner_platforms=frozenset())
    store.record_run(Run("bluesky", "a", NOW, True, None))
    store.record_run(Run("bluesky", "b", NOW, True, None), access=Access.OWNER)
    assert store.last_run("bluesky", "a")
    assert store.last_run("bluesky", "b")
    assert not fake.requests


@pytest.mark.parametrize("access", [None, Access.OWNER, Access.PUBLIC])
def test_future_run_rejected_before_local_or_remote_write(
    build: Build, fake: FakeIngest, access: Access | None
) -> None:
    store = build(fake, owner_platforms=frozenset())
    future = datetime.now(UTC) + timedelta(minutes=6)
    with pytest.raises(StoreError, match="ingest_rule:future_ts"):
        store.record_run(Run("bluesky", "example", future, True, None), access=access)
    assert store.last_run("bluesky", "example") is None
    assert not fake.requests


def test_forwarded_run_is_validated_before_local_write(
    build: Build, fake: FakeIngest
) -> None:
    store = build(fake)
    with pytest.raises(StoreError, match="ingest_rule:bad_slug"):
        store.record_run(
            Run("bluesky", "bad slug", NOW, True, None), access=Access.PUBLIC
        )
    assert store.last_run("bluesky", "bad slug") is None
    assert not fake.requests


def test_local_youtube_runs_expire_by_utc_day(store: Store) -> None:
    for platform in ("youtube", "bluesky"):
        store.record_run(Run(platform, "old", NOW, True, None))
    store.record_run(Run("youtube", "new", NOW + timedelta(days=1), True, None))
    assert store.purge_expired(NOW.date() + timedelta(days=29)) == 1
    assert store.last_run("youtube", "old") is None
    assert store.last_run("youtube", "new")
    assert store.last_run("bluesky", "old")


@pytest.mark.parametrize("days", [-1, 0, 2, 4])
def test_settlement_must_match_worker(
    store: Store, fake: FakeIngest, days: int
) -> None:
    with pytest.raises(ValueError, match="D1IngestStore requires settle_days == 3"):
        store.write([snap(5)], now=NOW, settle_days=days)
    assert not store.keys() and not fake.requests


@pytest.mark.parametrize(
    "change",
    [
        {"inserted": True},
        {"unchanged": False},
        {"runs": False},
        {"inserted": 1.0},
        {"inserted": -1, "unchanged": 2},
        {"inserted": 0},
        {"runs": 1},
        {"refused": {}},
        {"refused": [{"index": 0}]},
    ],
)
def test_inconsistent_success_is_an_error(
    build: Build, change: dict[str, object]
) -> None:
    def respond(request: TransportRequest) -> RawResponse:
        result = {"inserted": 1, "unchanged": 0, "runs": 0, "refused": [], **change}
        return RawResponse(200, {}, json.dumps(result).encode())

    with pytest.raises(StoreError, match="ingest_mismatch"):
        build(respond).write([snap(5)], now=NOW)


# -- fail closed ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"client_id": ""},
        {"client_secret": ""},
        {"client_id": "short"},
        {"client_secret": "has space in it"},
        {"client_secret": "line\nbreak-secret"},
    ],
)
def test_missing_or_malformed_credentials_refuse_to_build_the_store(
    build: Build, fake: FakeIngest, overrides: dict[str, str]
) -> None:
    with pytest.raises(StoreError, match="ingest_credentials_missing"):
        build(fake, **overrides)
    assert fake.requests == []


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "localhost", "ingest.internal", "a b.example", "x.example:80"]
)
def test_a_non_public_or_malformed_host_refuses_to_build_the_store(
    build: Build, fake: FakeIngest, host: str
) -> None:
    with pytest.raises(StoreError, match="ingest_host_invalid"):
        build(fake, host=host)


def test_a_disabled_route_is_an_error_not_a_silent_success(build: Build) -> None:
    off = FakeIngest(enabled=False)
    made = build(off)
    with pytest.raises(StoreError, match="ingest_disabled"):
        made.write([snap(3)], now=NOW)
    assert off.touched == 0 and off.public == {}


def test_a_wrong_credential_is_denied_and_stores_nothing(build: Build) -> None:
    fake = FakeIngest()
    wrong = secrets.token_hex(16)
    made = build(fake, client_secret=wrong)
    with pytest.raises(StoreError, match="ingest_denied") as caught:
        made.write([snap(3)], now=NOW)
    assert fake.touched == 0
    assert wrong not in str(caught.value)


def test_credentials_travel_only_as_headers(store: Store, fake: FakeIngest) -> None:
    store.write([snap(3)], now=NOW)
    (request,) = fake.requests
    assert request.headers["CF-Access-Client-Id"] == CLIENT_ID
    assert CLIENT_SECRET not in request.path
    assert CLIENT_SECRET.encode() not in (request.body or b"")
    assert request.method == "POST" and request.port == 443 and request.host == HOST


# -- YouTube: nothing from the API is kept for 30 days ------------------------


def _youtube(expires: date) -> Observation:
    base = snap(5, metric="subscribers", access=Access.OWNER, expires_at=expires)
    return Observation(
        platform="youtube",
        account=base.account,
        metric=base.metric,
        kind=base.kind,
        day=base.day,
        day_tz=base.day_tz,
        observed_at=base.observed_at,
        value=base.value,
        source=base.source,
        access=base.access,
        expires_at=base.expires_at,
    )


def test_youtube_owner_rows_are_capped_under_thirty_days(
    store: Store, fake: FakeIngest
) -> None:
    today = NOW.date()
    store.write([_youtube(today + timedelta(days=29))], now=NOW)
    assert len(fake.owner) == 1
    for days in (30, 31, 90, 3650):
        with pytest.raises(StoreError, match="youtube_retention"):
            store.write([_youtube(today + timedelta(days=days))], now=NOW)
    assert len(fake.owner) == 1


def test_a_youtube_row_over_the_cap_is_not_kept_locally_either(store: Store) -> None:
    with pytest.raises(StoreError, match="youtube_retention"):
        store.write([_youtube(NOW.date() + timedelta(days=30))], now=NOW)
    assert store.keys() == []


def test_the_route_refuses_a_youtube_row_over_the_cap_even_from_a_rogue_client(
    fake: FakeIngest,
) -> None:
    row = wire.encode_observation(_youtube(NOW.date() + timedelta(days=30)))
    response = forged(fake, row)
    assert response.status == 400
    assert json.loads(response.body)["error"] == "youtube_retention"
    assert fake.owner == {}


def test_youtube_imports_are_capped_under_thirty_days(
    store: Store, fake: FakeIngest
) -> None:
    assert isinstance(store, D1IngestStore)
    data = b"youtube export bytes"
    for days in (30, 90):
        with pytest.raises(StoreError, match="youtube_retention"):
            store.upload_import(
                "youtube",
                data,
                access=Access.OWNER,
                expires_on=NOW.date() + timedelta(days=days),
                rows_imported=1,
                now=NOW,
            )
    assert fake.requests == []
    stored = store.upload_import(
        "youtube",
        data,
        access=Access.OWNER,
        expires_on=NOW.date() + timedelta(days=29),
        rows_imported=1,
        now=NOW,
    )
    assert stored == "stored"


# -- imports --------------------------------------------------------------------------


def test_an_import_lands_in_the_private_bucket_with_a_manifest_and_dedupes_by_hash(
    store: Store, fake: FakeIngest
) -> None:
    assert isinstance(store, D1IngestStore)
    data = b"platform,day,value\nbluesky,2026-10-01,3\n" * 500
    digest = hashlib.sha256(data).hexdigest()
    args: dict[str, Any] = {
        "access": Access.OWNER,
        "expires_on": NOW.date() + timedelta(days=90),
        "rows_imported": 500,
        "now": NOW,
    }
    assert store.upload_import("bluesky", data, **args) == "stored"
    assert store.upload_import("bluesky", data, **args) == "duplicate"
    assert list(fake.objects) == [f"imports/owner/bluesky/{digest}"]
    assert list(fake.manifest["owner_authorized"]) == [digest]
    assert fake.manifest["public"] == {}
    args["access"] = Access.PUBLIC
    assert store.upload_import("bluesky", data, **args) == "stored"
    assert sorted(fake.objects) == [
        f"imports/owner/bluesky/{digest}",
        f"imports/public/bluesky/{digest}",
    ]


@pytest.mark.parametrize(
    ("platform", "data", "expires", "code"),
    [
        ("Bad Platform", b"x", 10, "bad_slug"),
        ("bluesky", b"", 10, "bad_size"),
        ("bluesky", b"x", -1, "bad_expiry"),
        ("bluesky", b"x", 366, "bad_expiry"),
    ],
)
def test_a_bad_import_is_refused_before_any_request(
    store: Store,
    fake: FakeIngest,
    platform: str,
    data: bytes,
    expires: int,
    code: str,
) -> None:
    assert isinstance(store, D1IngestStore)
    with pytest.raises(StoreError, match=code):
        store.upload_import(
            platform,
            data,
            access=Access.OWNER,
            expires_on=NOW.date() + timedelta(days=expires),
            rows_imported=1,
            now=NOW,
        )
    assert fake.requests == []


def test_error_messages_never_carry_a_row_value(store: Store) -> None:
    for obs in (
        snap(4, metric=OWNER_SENTINEL, access=Access.OWNER),
        _youtube(NOW.date() + timedelta(days=99)),
    ):
        with pytest.raises(StoreError) as caught:
            store.write([obs], now=NOW)
        assert OWNER_SENTINEL not in str(caught.value)
        assert "2026" not in str(caught.value)


def test_owner_cloud_storage_requires_platform_approval(build: Build) -> None:
    fake = FakeIngest()
    made = build(fake, owner_platforms=frozenset())
    expiry = NOW.date() + timedelta(days=29)
    made.write([_youtube(expiry), snap(2)], now=NOW)
    assert len(made.keys()) == 2
    assert len(fake.public) == 1 and not fake.owner
    with pytest.raises(StoreError, match="ingest_owner_platform_disabled"):
        made.upload_import(
            "youtube",
            b"data",
            access=Access.OWNER,
            expires_on=expiry,
            rows_imported=1,
            now=NOW,
        )
    assert not fake.objects
    assert made.purge_expired(expiry - timedelta(days=1)) == 0
    assert made.purge_expired(expiry) == 1
    assert len(made.keys()) == 1


def test_open_ingest_requires_credentials_and_migrates_local_cache(
    tmp_path: Path,
) -> None:
    from reach_around.config import StoreConfig
    from reach_around.store import open_store

    config = StoreConfig(kind="d1_ingest", path=str(tmp_path / "cache" / "s.db"))
    with pytest.raises(StoreError, match="ingest_credentials_missing"):
        open_store(config, {})
    store = open_store(
        config,
        {
            "SNAPSHOTS_INGEST_HOST": HOST,
            "CF_ACCESS_CLIENT_ID": CLIENT_ID,
            "CF_ACCESS_CLIENT_SECRET": CLIENT_SECRET,
        },
    )
    assert isinstance(store, D1IngestStore)
    assert store.keys() == []


@pytest.mark.parametrize("role", ["public", "owner"])
def test_snapshot_drain_plans_and_kind_guard(role: str) -> None:
    worker = FIXTURE.parents[2] / "worker"
    migration = worker / f"snapshots-{role}-migrations" / "0001_baseline.sql"
    cron = (worker / "src/snapshotcron.ts").read_text(encoding="utf-8")
    drain = cron.split("async function drainManifests(")[1].split("async function")[0]
    queries = re.findall(r"`(SELECT [^`]+)`", drain)
    plans = [
        ("import_files_platform_imported", ("youtube", SPEC["now"], 50)),
        ("import_files_expires", ("2026-10-23", 50)),
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(migration.read_text(encoding="utf-8"))
        for query, (index, params) in zip(queries, plans, strict=True):
            rows = db.execute("EXPLAIN QUERY PLAN " + query, params)
            plan = " ".join(row[3] for row in rows)
            assert index in plan and "SEARCH" in plan
            assert "TEMP B-TREE" not in plan

        claim = (
            "INSERT INTO series_kind VALUES ('youtube', 'a', 'views', ?) "
            "ON CONFLICT DO NOTHING"
        )
        insert = (
            "INSERT INTO observations VALUES ('youtube', 'a', 'views', ?1, "
            "'2026-10-23', 'UTC', ?2, 1, 'fetched', 'complete', NULL, ?2"
        )
        if role == "owner":
            insert += ", '2026-10-24'"
        insert += ") ON CONFLICT DO NOTHING"
        with pytest.raises(sqlite3.IntegrityError, match="kind_mismatch"):
            db.execute(insert, ("snapshot", SPEC["now"]))
        db.execute(claim, ("snapshot",))
        db.execute(insert, ("snapshot", SPEC["now"]))
        db.execute(claim, ("aggregate",))
        with pytest.raises(sqlite3.IntegrityError, match="kind_mismatch"):
            db.execute(insert, ("aggregate", SPEC["now"]))
        assert db.execute("SELECT kind FROM observations").fetchall() == [("snapshot",)]
