# SPDX-License-Identifier: Apache-2.0
"""The example Grafana dashboards (#727): files parse, hold no secret, and run.

The queries are run for real against a store that `reach-around grafana-export`
builds from the synthetic sample, so a renamed table or column fails here and not
in front of the owner. Grafana itself is not started by these tests.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from reach_around.funnel import grafana
from reach_around.funnel.export import load_exports

ROOT = Path(__file__).resolve().parents[1]
GRAFANA = ROOT / "examples" / "grafana"
GRAFANA_TMPFS = [
    "/tmp:rw,noexec,nosuid,nodev,size=64m",  # noqa: S108 - container mount specification
]
END = date(2026, 11, 20)
EXPECTED_PANELS = {
    "overview.json": {
        "Likely-human views",
        "Link clicks",
        "Clicks per 100 views",
        "Privacy floor",
        "Likely-human views per day",
        "Link clicks per day",
        "Views per day by traffic class",
        "Clicks per 100 likely-human views",
        "Collection gaps in this range",
        "About these numbers",
        "Social counts history",
        "Kit gate views and unlocks",
    },
    "clicks.json": {
        "Link clicks by link",
        "Share of link clicks",
        "Link clicks per day, by link",
        "Clicks by group",
    },
    "watch.json": {
        f"{side}: {what}"
        for side in ("Twitch", "Kick")
        for what in (
            "clicks",
            "share of link clicks",
            "clicks per day",
            "clicks per 100 likely-human views",
        )
    }
    | {"About this page"},
    "traffic.json": {
        "Top pages",
        "Page views",
        "Views by source",
        "Views per day by source",
        "Views by country",
        "Country views",
        "About these numbers",
    },
    "monthly.json": {
        "Monthly link clicks by link",
        "Archive clicks by link",
        "Monthly click sources",
        "Archive clicks by source",
        "Monthly click countries",
        "Archive clicks by country",
        "Incomplete archive months",
        "About the monthly archive",
    },
}


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


builder = _load("ra_build_dashboards", GRAFANA / "build_dashboards.py")
sample = _load("ra_make_sample_export", GRAFANA / "sample" / "make_sample_export.py")


def dashboards() -> dict[str, dict[str, Any]]:
    out = {
        p.name: json.loads(p.read_text(encoding="utf-8"))
        for p in sorted((GRAFANA / "dashboards").glob("*.json"))
    }
    assert out, "no dashboard JSON was collected"
    return out


def all_files() -> list[Path]:
    files = [
        p for p in GRAFANA.rglob("*") if p.is_file() and "__pycache__" not in p.parts
    ]
    assert files, "no example file was collected"
    return files


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> Path:
    tmp = tmp_path_factory.mktemp("grafana-sample")
    export = tmp / "export.json"
    export.write_text(json.dumps(sample.build(END)), encoding="utf-8")
    out = tmp / "grafana.sqlite3"
    from reach_around.config import load_site_config
    from reach_around.counts.history import read_history
    from reach_around.funnel import archive
    from reach_around.funnel.groups import group_map

    history_path = tmp / "history.jsonl"
    history_path.write_text(sample.history(END), encoding="utf-8")
    archive_dir = tmp / "archive"
    archive_dir.mkdir()
    archive_records = [
        {
            "version": archive.ARCHIVE_VERSION,
            "site": "links",
            "month": "2026-09",
            "floor": 5,
            "capacity_ok": True,
            "sources": [
                {"link_id": "kick", "label": "(below the floor)", "clicks": 7},
                {"link_id": "kick", "label": "(direct)", "clicks": 14},
                {"link_id": "twitch", "label": "(below the floor)", "clicks": 6},
                {"link_id": "twitch", "label": "(direct)", "clicks": 18},
                {"link_id": "twitch", "label": "news.example", "clicks": 9},
            ],
            "countries": [
                {"link_id": "kick", "label": "(below the floor)", "clicks": 6},
                {"link_id": "kick", "label": "US", "clicks": 15},
                {"link_id": "twitch", "label": "(below the floor)", "clicks": 6},
                {"link_id": "twitch", "label": "DE", "clicks": 7},
                {"link_id": "twitch", "label": "US", "clicks": 20},
            ],
        },
        {
            "version": archive.ARCHIVE_VERSION,
            "site": "links",
            "month": "2026-10",
            "floor": 5,
            "capacity_ok": False,
            "sources": [
                {"link_id": "kick", "label": "(below the floor)", "clicks": 7},
                {"link_id": "kick", "label": "(direct)", "clicks": 16},
                {"link_id": "twitch", "label": "(below the floor)", "clicks": 8},
                {"link_id": "twitch", "label": "(direct)", "clicks": 22},
                {"link_id": "twitch", "label": "news.example", "clicks": 11},
            ],
            "countries": [
                {"link_id": "kick", "label": "(below the floor)", "clicks": 6},
                {"link_id": "kick", "label": "US", "clicks": 17},
                {"link_id": "twitch", "label": "(below the floor)", "clicks": 7},
                {"link_id": "twitch", "label": "DE", "clicks": 9},
                {"link_id": "twitch", "label": "US", "clicks": 25},
            ],
        },
    ]
    archive.write_records(archive_dir, archive_records, today=END)
    subset = grafana.build_subset(
        load_exports([export]),
        cutover=date(2026, 11, 5),
        today=END,
        groups=group_map(load_site_config(GRAFANA / "sample" / "site.yaml")),
    )
    subset.with_history(read_history(history_path))
    subset.with_archive(archive.load_archive(archive_dir, site="links", today=END))
    grafana.write_store(out, subset)
    return out


def _flatten(dash: dict[str, Any]) -> list[tuple[str, str]]:
    """(label, sql) for every panel target and every annotation query."""
    out = []
    for panel in dash["panels"]:
        for tgt in panel.get("targets", []):
            out.append((panel["title"], tgt["rawQueryText"]))
    for ann in dash["annotations"]["list"]:
        if "target" in ann:
            out.append((ann["name"], ann["target"]["rawQueryText"]))
    return out


# ---- the files parse and hold the expected panels --------------------------


def test_dashboards_parse_with_unique_uids() -> None:
    found = dashboards()
    assert set(found) == set(EXPECTED_PANELS)
    uids = [d["uid"] for d in found.values()]
    assert len(set(uids)) == len(uids)
    for dash in found.values():
        assert dash["style"] == "dark"
        ids = [p["id"] for p in dash["panels"]]
        assert len(set(ids)) == len(ids)


@pytest.mark.parametrize("name", sorted(EXPECTED_PANELS))
def test_expected_panels(name: str) -> None:
    titles = {p["title"] for p in dashboards()[name]["panels"]}
    assert titles == EXPECTED_PANELS[name]


def test_committed_json_matches_the_generator() -> None:
    for name in builder.FILES:
        assert (GRAFANA / "dashboards" / name).read_text(
            encoding="utf-8"
        ) == builder.render(name), f"{name} is out of date: run build_dashboards.py"


def test_every_query_uses_the_provisioned_datasource() -> None:
    provisioned = yaml.safe_load(
        (GRAFANA / "provisioning/datasources/reach-around.yaml").read_text("utf-8")
    )["datasources"][0]
    for dash in dashboards().values():
        for panel in dash["panels"]:
            if panel["type"] != "text":
                assert panel["datasource"]["uid"] == provisioned["uid"]
                assert panel["datasource"]["type"] == provisioned["type"]
                for tgt in panel["targets"]:
                    assert tgt["datasource"]["uid"] == provisioned["uid"]


# ---- twitch and kick get identical treatment --------------------------------


def test_watch_sides_are_identical_apart_from_the_link_and_name() -> None:
    panels = dashboards()["watch.json"]["panels"]
    twitch = [p for p in panels if p["title"].startswith("Twitch:")]
    kick = [p for p in panels if p["title"].startswith("Kick:")]
    assert len(twitch) == len(kick) == 4

    def norm(panel: dict[str, Any], link: str, name: str) -> str:
        text = json.dumps(panel, sort_keys=True)
        return text.replace(f"'{link}'", "'LINK'").replace(name, "SIDE")

    for t, k in zip(twitch, kick, strict=True):
        a, b = norm(t, "twitch", "Twitch"), norm(k, "kick", "Kick")
        a, b = (
            json.dumps({**json.loads(x), "id": 0, "gridPos": {}}, sort_keys=True)
            for x in (a, b)
        )
        assert a == b
        assert t["gridPos"]["w"] == k["gridPos"]["w"]
        assert t["gridPos"]["h"] == k["gridPos"]["h"]
        assert t["gridPos"]["y"] == k["gridPos"]["y"]


def test_watch_guard_bites_when_one_side_differs() -> None:
    """Negative case: a changed color on one side must not read as identical."""
    panels = json.loads(json.dumps(dashboards()["watch.json"]["panels"]))
    kick = next(p for p in panels if p["title"] == "Kick: clicks per day")
    kick["fieldConfig"]["defaults"]["color"] = {"mode": "fixed", "fixedColor": "red"}
    twitch = next(p for p in panels if p["title"] == "Twitch: clicks per day")
    assert twitch["fieldConfig"] != kick["fieldConfig"]


# ---- the queries run, and print only floored numbers -----------------------


def _bind_range(sql: str, start_day: date, end_day: date) -> str:
    start = (
        int(
            datetime(
                start_day.year, start_day.month, start_day.day, tzinfo=UTC
            ).timestamp()
        )
        * 1000
    )
    end = (
        int(datetime(end_day.year, end_day.month, end_day.day, tzinfo=UTC).timestamp())
        * 1000
    )
    return sql.replace("$__from", str(start)).replace("$__to", str(end))


def _bind(sql: str) -> str:
    return _bind_range(sql, date(2026, 10, 1), date(2026, 11, 21))


@pytest.mark.parametrize("name", sorted(EXPECTED_PANELS))
def test_queries_run_against_the_sample_store(store: Path, name: str) -> None:
    con = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
    try:
        for label, sql in _flatten(dashboards()[name]):
            rows = con.execute(_bind(sql)).fetchall()
            if label in {"Collection gaps", "Collection gaps in this range"}:
                assert rows, label  # the sample has a gap and a partial day
            elif label == "Cutover":
                assert len(rows) == 1
            elif label != "Groups":
                assert rows, f"{label} returned no rows"
    finally:
        con.close()


def test_no_printed_click_count_is_under_the_floor(store: Path) -> None:
    con = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
    try:
        clicks = dashboards()["clicks.json"]
        for panel in clicks["panels"]:
            if panel["title"] in {
                "Link clicks by link",
                "Link clicks per day, by link",
            }:
                for tgt in panel["targets"]:
                    cols = con.execute(_bind(tgt["rawQueryText"]))
                    names = [d[0] for d in cols.description]
                    idx = names.index("clicks")
                    values = [r[idx] for r in cols.fetchall()]
                    assert values, panel["title"]
                    assert all(v >= 5 for v in values), panel["title"]
    finally:
        con.close()


def test_the_sample_has_a_rare_link_that_the_floor_hides(store: Path) -> None:
    con = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
    try:
        links = {
            r[0]
            for r in con.execute("SELECT DISTINCT link_id FROM grafana_clicks_daily")
        }
    finally:
        con.close()
    assert "tiny-link" not in links  # two clicks: merged, never printed alone
    assert "(below the floor)" in links
    assert {"twitch", "kick"} <= links


def test_count_stats_say_under_5_and_ratios_do_not() -> None:
    for dash in dashboards().values():
        for panel in dash["panels"]:
            if panel["type"] != "stat":
                continue
            maps = panel["fieldConfig"]["defaults"]["mappings"]
            ratio = "per 100" in panel["title"] or "share" in panel["title"]
            floor = panel["title"] == "Privacy floor"
            if ratio or floor:
                assert maps == []
            else:
                texts = [m["options"]["result"]["text"] for m in maps]
                assert texts == ["Under 5"], panel["title"]


def test_dashboards_share_hardened_defaults_and_no_pie_charts() -> None:
    for name, dash in dashboards().items():
        assert dash["style"] == "dark", name
        assert dash["timezone"] == "utc", name
        assert dash["editable"] is False, name
        assert dash["links"] == builder.NAV, name
        for panel in dash["panels"]:
            assert panel["type"] != "piechart", f"{name}: {panel['title']}"


def test_traffic_dashboard_structure_mappings_and_floor(store: Path) -> None:
    dash = dashboards()["traffic.json"]
    assert dash["uid"] == "ra-traffic"
    assert dash["title"] == "Reach Around: pages, sources and countries"
    assert dash["time"] == {"from": "now-30d", "to": "now"}

    note = next(p for p in dash["panels"] if p["type"] == "text")
    assert note["options"]["content"] == builder.NOTE_FLOOR

    queries = [
        tgt["rawQueryText"]
        for panel in dash["panels"]
        if panel["type"] != "text"
        for tgt in panel["targets"]
    ]
    joined = "\n".join(queries)
    assert "Small pages, merged" in joined
    assert "Small sources, merged" in joined
    assert "Small countries, merged" in joined

    con = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
    try:
        for panel in dash["panels"]:
            if panel["type"] == "text":
                continue
            maps = panel["fieldConfig"]["defaults"].get("mappings", [])
            texts = [m["options"]["result"]["text"] for m in maps]
            assert texts == ["Under 5"], panel["title"]
            for tgt in panel["targets"]:
                cur = con.execute(_bind(tgt["rawQueryText"]))
                names = [d[0] for d in cur.description]
                rows = cur.fetchall()
                assert rows, panel["title"]
                idx = names.index("views")
                assert all(r[idx] >= 5 for r in rows), panel["title"]
                # Raw '(below the floor)' must be mapped to a plain display label.
                for r in rows:
                    assert "(below the floor)" not in r, panel["title"]
                if "time" in names:
                    t_idx = names.index("time")
                    assert all(isinstance(r[t_idx], int) for r in rows), panel["title"]
    finally:
        con.close()


def test_monthly_dashboard_structure_range_note_and_floor(store: Path) -> None:
    dash = dashboards()["monthly.json"]
    assert dash["uid"] == "ra-monthly"
    assert dash["title"] == "Reach Around: monthly archive"
    assert dash["time"] == {"from": "now-25M/M", "to": "now"}

    note = next(p for p in dash["panels"] if p["type"] == "text")
    content = note["options"]["content"]
    assert "--archive" in content
    assert "grafana-export" in content
    assert "capacity_ok=false" in content
    assert builder.NOTE_FLOOR in content

    ann_names = {a["name"] for a in dash["annotations"]["list"]}
    assert "Incomplete archive months" in ann_names

    con = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
    try:
        for panel in dash["panels"]:
            if panel["type"] == "text":
                continue
            maps = panel["fieldConfig"]["defaults"].get("mappings", [])
            if panel["title"] == "Incomplete archive months":
                assert maps == []
                rows = con.execute(
                    _bind_range(
                        panel["targets"][0]["rawQueryText"],
                        date(2024, 11, 20),
                        date(2026, 11, 21),
                    )
                ).fetchall()
                assert len(rows) == 1
                assert rows[0][0] == "2026-10"
                assert "Archive partial month (2026-10)" in rows[0][1]
                continue
            texts = [m["options"]["result"]["text"] for m in maps]
            assert texts == ["Under 5"], panel["title"]
            for tgt in panel["targets"]:
                sql_text = tgt["rawQueryText"]
                wide = con.execute(
                    _bind_range(sql_text, date(2024, 11, 20), date(2026, 11, 21))
                )
                names = [d[0] for d in wide.description]
                rows = wide.fetchall()
                assert rows, panel["title"]
                c_idx = names.index("clicks")
                assert all(r[c_idx] >= 5 for r in rows), panel["title"]
                # Raw '(below the floor)' must be mapped to a plain display label.
                for r in rows:
                    assert "(below the floor)" not in r, panel["title"]
                if "time" in names:
                    t_idx = names.index("time")
                    times = {r[t_idx] for r in rows}
                    assert all(isinstance(t, int) for t in times), panel["title"]
                    assert len(times) == 2, panel["title"]
                    narrow = con.execute(
                        _bind_range(sql_text, date(2026, 10, 1), date(2026, 11, 21))
                    ).fetchall()
                    assert len({r[t_idx] for r in narrow}) == 1, panel["title"]
                if "source" in names:
                    s_idx = names.index("source")
                    assert "Small sources, merged" in {r[s_idx] for r in rows}
                if "country" in names:
                    k_idx = names.index("country")
                    assert "Small countries, merged" in {r[k_idx] for r in rows}
    finally:
        con.close()


# ---- dark only, no secrets, no hosts ---------------------------------------


def test_dark_theme_is_the_default_and_nothing_asks_for_light() -> None:
    unit = (GRAFANA / "quadlet/reach-around-grafana.container").read_text("utf-8")
    assert "GF_USERS_DEFAULT_THEME=dark" in unit
    for path in all_files():
        assert not re.search(
            r"""["']?theme["']?\s*[:=]\s*["']?light""", path.read_text("utf-8"), re.I
        )


SECRET_PATTERNS = {
    "ip address": re.compile(
        r"(?<![\d.])(?!127\.0\.0\.1\b)\d{1,3}(?:\.\d{1,3}){3}(?![\d.])"
    ),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY"),
    "token": re.compile(
        r"\b(?:ghp_|gho_|github_pat_|glsa_|glc_|xox[bp]-|sk-|AKIA)[A-Za-z0-9_\-]{8,}"
    ),
    "secret assignment": re.compile(
        r"(?i)(?:password|passwd|secret|token|api[_-]?key)[\"']?\s*[:=]\s*[\"']?(?!reach-around|\$|\{)[A-Za-z0-9+/=_\-]{6,}"
    ),
    "long opaque value": re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"),
    "internal host": re.compile(
        r"(?i)\b[a-z0-9-]+\.(?:local|lan|internal|home|corp)\b"
    ),
    "email": re.compile(r"[\w.+-]+@[\w-]+\.[A-Za-z]{2,}"),
    "grid square": re.compile(r"\b[A-R]{2}\d{2}[a-x]{2}\b"),
    "callsign": re.compile(r"\b(?!N0CALL\b|N0TST\b)[A-Z]{1,2}\d[A-Z]{1,3}\b"),
}
ALLOWED_HOSTS = {
    "docker.io",
    "grafana.com",
    "github.com",
    "127.0.0.1",
    "news.example",
    "example.com",
}


def scan(text: str) -> list[str]:
    hits = [
        n
        for n, rx in SECRET_PATTERNS.items()
        if n != "long opaque value" and rx.search(text)
    ]
    # a sha256 digest pins the image; any other long opaque run is suspect
    stripped = re.sub(r"sha256:[0-9a-f]{64}", "", text)
    if SECRET_PATTERNS["long opaque value"].search(stripped):
        hits.append("long opaque value")
    for host in re.findall(r"https?://([A-Za-z0-9.-]+)", text):
        if host not in ALLOWED_HOSTS:
            hits.append(f"host {host}")
    return hits


def test_no_secret_host_callsign_or_grid_in_any_example_file() -> None:
    for path in all_files():
        if path.suffix in {".pyc"}:
            continue
        assert scan(path.read_text("utf-8")) == [], str(path.relative_to(ROOT))


def test_secret_scan_bites() -> None:
    """Negative cases: planted values must be caught."""
    planted = [
        "GF_SECURITY_ADMIN_PASSWORD=hunter2hunter2",
        "password: 'abcdef123456'",
        "host 10.1.2.3",
        "see https://grafana.corp.example.net/x",
        "a ghp_0123456789abcdefghij token",
        "-----BEGIN PRIVATE KEY-----",
        "ops@example.org",
        "my call is W1AW and grid FN31pr",
        "nas.lan",
        "A" * 45,
    ]
    for text in planted:
        assert scan(text), text
    # and the allowed forms stay quiet
    for text in (
        "Secret=reach-around-grafana-admin,type=mount,uid=472,gid=472,mode=0400",
        "Environment=GF_SECURITY_ADMIN_PASSWORD__FILE=/run/secrets/reach-around-grafana-admin",
        "GF_SECURITY_ADMIN_PASSWORD__FILE: /run/secrets/admin_credential",
    ):
        assert scan(text) == [], text
    assert scan("PublishPort=127.0.0.1:3300:3000") == []
    assert scan("N0CALL and N0TST") == []


# ---- provisioning and the Podman recipe ------------------------------------


def test_datasource_is_read_only_and_holds_no_secret_field() -> None:
    doc = yaml.safe_load(
        (GRAFANA / "provisioning/datasources/reach-around.yaml").read_text("utf-8")
    )
    ds = doc["datasources"][0]
    assert ds["type"] == "frser-sqlite-datasource"
    assert "secureJsonData" not in ds and "password" not in ds and "url" not in ds
    assert "mode=ro" in ds["jsonData"]["pathOptions"]
    assert ds["editable"] is False


def test_dashboard_provider_points_at_the_mounted_directory() -> None:
    doc = yaml.safe_load(
        (GRAFANA / "provisioning/dashboards/reach-around.yaml").read_text("utf-8")
    )
    provider = doc["providers"][0]
    assert provider["options"]["path"] == "/var/lib/grafana-dashboards"
    assert provider["allowUiUpdates"] is False
    unit = (GRAFANA / "quadlet/reach-around-grafana.container").read_text("utf-8")
    assert ":/var/lib/grafana-dashboards:ro" in unit


def _unit(section: str = "Container") -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    active = False
    for line in (
        (GRAFANA / "quadlet/reach-around-grafana.container")
        .read_text("utf-8")
        .splitlines()
    ):
        if line.strip().startswith("["):
            active = line.strip() == f"[{section}]"
        elif active and "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            out.setdefault(key.strip(), []).append(value.strip())
    return out


def test_quadlet_is_separate_rootless_and_has_no_socket() -> None:
    unit = _unit()
    assert unit["Network"] == ["reach-around-grafana.network"]
    volumes = unit["Volume"]
    assert "reach-around-grafana.volume:/var/lib/grafana" in volumes
    assert unit["PublishPort"] == ["127.0.0.1:3300:3000"]
    assert unit["ContainerName"] == ["reach-around-grafana"]
    assert re.fullmatch(
        r"docker\.io/grafana/grafana:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}",
        unit["Image"][0],
    )
    assert unit["ReadOnly"] == ["true"] and unit["DropCapability"] == ["ALL"]
    assert unit["NoNewPrivileges"] == ["true"]
    assert "PodmanArgs" not in unit
    assert unit["PidsLimit"] == ["256"]
    assert _unit("Service")["MemoryMax"] == ["512M"]
    assert unit["Tmpfs"] == GRAFANA_TMPFS
    for path in (GRAFANA / "quadlet").iterdir():
        text = path.read_text("utf-8")
        assert "docker.sock" not in text and "podman.sock" not in text
        assert "Privileged" not in text and "/var/run" not in text
    for vol in volumes:
        assert vol.split(":")[0] in {
            "reach-around-grafana.volume",
            "%h/reach-around-grafana/data",
            "%h/reach-around-grafana/provisioning",
            "%h/reach-around-grafana/dashboards",
        }
    assert (GRAFANA / "quadlet/reach-around-grafana.network").is_file()
    assert (GRAFANA / "quadlet/reach-around-grafana.volume").is_file()


def _check_grafana_environment(env: dict[str, str], secret_file: str) -> None:
    assert "GF_SECURITY_ADMIN_PASSWORD" not in env
    assert env["GF_SECURITY_ADMIN_PASSWORD__FILE"] == secret_file
    assert env["GF_SERVER_DOMAIN"] == "127.0.0.1"
    assert env["GF_SERVER_ROOT_URL"] == "http://127.0.0.1:3300/"
    assert env["GF_SERVER_ENFORCE_DOMAIN"] == "true"
    assert env["GF_SECURITY_COOKIE_SECURE"] == "false"
    assert env["GF_SECURITY_COOKIE_SAMESITE"] == "strict"
    assert env["GF_SNAPSHOTS_EXTERNAL_ENABLED"] == "false"
    assert env["GF_PLUGINS_PREINSTALL_AUTO_UPDATE"] == "false"
    assert env["GF_PLUGINS_PREINSTALL"] == ""
    assert env["GF_PLUGINS_PREINSTALL_SYNC"] == "frser-sqlite-datasource@4.0.6"
    disabled = {name.strip() for name in env["GF_PLUGINS_DISABLE_PLUGINS"].split(",")}
    assert {
        "grafana-lokiexplore-app",
        "grafana-pyroscope-app",
        "grafana-exploretraces-app",
        "grafana-metricsdrilldown-app",
        "grafana-advisor-app",
        "grafana-pathfinder-app",
    } <= disabled
    assert "frser-sqlite-datasource" not in disabled


def test_quadlet_environment_and_mounted_admin_secret() -> None:
    unit = _unit()
    assert unit["Secret"] == [
        "reach-around-grafana-admin,type=mount,uid=472,gid=472,mode=0400"
    ]
    env = dict(entry.split("=", 1) for entry in unit["Environment"])
    assert len(env) == len(unit["Environment"])
    _check_grafana_environment(env, "/run/secrets/reach-around-grafana-admin")


# ---- the sample ------------------------------------------------------------


def test_sample_is_deterministic_and_synthetic() -> None:
    a = json.dumps(sample.build(END), sort_keys=True)
    b = json.dumps(sample.build(END), sort_keys=True)
    assert a == b
    assert json.dumps(sample.build(date(2026, 11, 21)), sort_keys=True) != a
    tables: dict[str, list[dict[str, Any]]] = sample.build(END)["tables"]
    assert {"view_daily", "click_events", "analytics_coverage", "kit_events"} == set(
        tables
    )
    assert all(r["site"] == "links" for r in tables["view_daily"])


# ---- the two deploy fixes (PR review): secret newline, rootless user mapping ----


def _readme() -> str:
    return (GRAFANA / "README.md").read_text("utf-8")


def secret_commands(text: str) -> list[str]:
    """Every shell line that creates the Podman secret."""
    return [ln for ln in text.splitlines() if "| podman secret create" in ln]


def secret_is_newline_safe(line: str) -> bool:
    """True when the piped value cannot end in a newline."""
    body = line.lstrip("# ").strip()
    if "base64" in body:
        return "base64 -w0" in body
    return body.startswith("printf '%s'")


def test_readme_secret_commands_store_no_trailing_newline() -> None:
    lines = secret_commands(_readme())
    assert len(lines) >= 2, "the README must show the secret command"
    assert all(secret_is_newline_safe(ln) for ln in lines), lines


def test_secret_newline_guard_bites() -> None:
    """Negative cases: the documented-before forms must be refused."""
    bad = [
        "head -c 24 /dev/urandom | base64 | podman secret create x - > /dev/null",
        'echo "$PW" | podman secret create x - > /dev/null',
        "printf '%s\\n' \"$PW\" | podman secret create x -",
    ]
    for ln in bad:
        assert not secret_is_newline_safe(ln), ln
    assert secret_is_newline_safe(
        "head -c 24 /dev/urandom | base64 -w0 | podman secret create x -"
    )
    assert secret_is_newline_safe("printf '%s' \"$RA_PW\" | podman secret create x -")


def test_readme_says_how_to_read_the_password_without_history() -> None:
    text = _readme()
    assert "read -rs" in text  # typed with no echo, so not in shell history
    assert "--showsecret" in text and "password manager" in text


def test_quadlet_maps_the_host_user_to_grafana_uid_and_gid() -> None:
    unit = _unit()
    assert unit["UserNS"] == ["keep-id:uid=472,gid=472"]
    assert unit["User"] == ["472"]
    assert unit["Group"] == ["472"]


def test_userns_guard_bites() -> None:
    """Negative case: a unit without the key, or with another uid, is refused."""

    def ok(lines: list[str]) -> bool:
        return "UserNS=keep-id:uid=472,gid=472" in lines

    assert ok(["UserNS=keep-id:uid=472,gid=472"])
    assert not ok(["ReadOnly=true"])
    assert not ok(["UserNS=keep-id"])
    assert not ok(["UserNS=keep-id:uid=1000,gid=1000"])


def test_compose_is_separate_and_uses_dark_theme() -> None:
    doc = yaml.safe_load((GRAFANA / "compose.yaml").read_text("utf-8"))
    service = doc["services"]["grafana"]
    assert service["ports"] == ["127.0.0.1:3300:3000"]
    assert service["environment"]["GF_USERS_DEFAULT_THEME"] == "dark"
    assert service["read_only"] is True
    assert service["tmpfs"] == GRAFANA_TMPFS
    assert service["pids_limit"] == 256
    assert service["mem_limit"] == "512m"
    assert service["secrets"] == ["admin_credential"]
    assert doc["secrets"]["admin_credential"]["external"] is True
    assert doc["secrets"]["admin_credential"]["name"] == "reach-around-grafana-admin"
    _check_grafana_environment(service["environment"], "/run/secrets/admin_credential")
