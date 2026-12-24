# SPDX-License-Identifier: Apache-2.0
"""Check the rootless deployment without a running user manager."""

import re
from configparser import ConfigParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UNITS = ROOT / "deploy/podman"
SYSTEMD_UNITS = ROOT / "deploy/systemd"
BUILD = "reach-around"
EXPORT = "reach-around-grafana-export"
GRAFANA = "reach-around-grafana"
JOBS = (BUILD, EXPORT)
CONTAINERS = (*JOBS, GRAFANA)


class UnitParser(ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr


def read_unit(name: str) -> ConfigParser:
    text = (UNITS / name).read_text("utf-8")
    assert text.startswith("# SPDX-License-Identifier: Apache-2.0\n")
    assert ".sock" not in text.lower()
    assert not re.search(
        r"(?i)(password|token|secret|api_key)\s*=(?!reach-around-grafana-admin,)", text
    )
    # Allow the pinned registry and known file/unit suffixes only.
    domains = re.findall(r"\b[a-z0-9-]+\.[a-z]{2,}\b", text, re.I)
    assert set(domains) <= {
        "docker.io",
        "site.yaml",
        "manifest.json",
        "assets.json",
        "export.json",
        "default.target",
        "network-online.target",
        "timers.target",
        "reach-around-pull.service",
        *(f"{job}.service" for job in JOBS),
    }
    # Preserve repeated Quadlet directives without hiding duplicate scalars.
    lines = []
    for index, line in enumerate(text.splitlines()):
        key, _, value = line.partition("=")
        if key in {"Volume", "Environment"}:
            line = f"{key}.{index}={value}"
        lines.append(line)
    unit = UnitParser(interpolation=None, delimiters=("=",))
    unit.read_string("\n".join(lines))
    assert not unit.defaults()
    if name == f"{GRAFANA}.container":
        expected_unit_keys = {"Description", "After", "Wants"}
    elif name == f"{EXPORT}.container":
        expected_unit_keys = {"Description", "After", "Requires"}
    else:
        expected_unit_keys = {"Description"}
    assert set(unit["Unit"]) == expected_unit_keys
    if name == f"{GRAFANA}.container":
        assert unit["Unit"]["After"] == "network-online.target"
        assert unit["Unit"]["Wants"] == "network-online.target"
    elif name == f"{EXPORT}.container":
        assert unit["Unit"]["After"] == "reach-around-pull.service"
        assert unit["Unit"]["Requires"] == "reach-around-pull.service"
    return unit


def test_complete_unit_set() -> None:
    assert {p.name for p in UNITS.iterdir()} == {
        *(f"{name}.container" for name in CONTAINERS),
        *(f"{job}.timer" for job in JOBS),
    }


@pytest.mark.parametrize("name", CONTAINERS)
def test_rootless_container(name: str) -> None:
    unit = read_unit(f"{name}.container")
    sections = {"Unit", "Container", "Service"}
    if name == GRAFANA:
        sections.add("Install")
    assert set(unit.sections()) == sections
    c = unit["Container"]
    uid = "472" if name == GRAFANA else "10001"
    assert c["User"] == c["Group"] == uid
    assert c["UserNS"] == f"keep-id:uid={uid},gid={uid}"
    assert c["ReadOnly"] == c["NoNewPrivileges"] == "true"
    assert c["DropCapability"] == "ALL"
    assert c["PidsLimit"] == "256"
    assert c["Tmpfs"] == "/tmp:rw,noexec,nosuid,nodev,size=64m"  # noqa: S108
    assert c["ContainerName"] == name
    keys = {key.split(".")[0] for key in c}
    common = {
        "User",
        "Group",
        "UserNS",
        "ReadOnly",
        "NoNewPrivileges",
        "DropCapability",
        "PidsLimit",
        "Tmpfs",
        "ContainerName",
        "Image",
        "Volume",
    }
    volumes = [v for k, v in c.items() if k.startswith("Volume.")]
    if name == GRAFANA:
        assert keys == common | {"PublishPort", "Environment", "Secret"}
        assert c["PublishPort"] == "127.0.0.1:3000:3000"
        assert volumes == [
            "%h/reach-around/sqlite:/data:ro,z",
            "%h/reach-around/provisioning:/etc/grafana/provisioning:ro,Z",
            "%h/reach-around/dashboards:/var/lib/grafana-dashboards:ro,Z",
            "%h/reach-around/grafana:/var/lib/grafana:Z",
        ]
        assert dict(unit["Service"]) == {
            "MemoryMax": "512M",
            "Restart": "on-failure",
            "RestartSec": "10",
            "TimeoutStartSec": "300",
        }
        assert dict(unit["Install"]) == {"WantedBy": "default.target"}
    else:
        assert keys == common | {"Exec", "Network"}
        assert c["Network"] == "none"
        assert c["Image"] == "localhost/reach-around:local"
        assert dict(unit["Service"]) == {
            "Type": "oneshot",
            "RemainAfterExit": "no",
            "MemoryMax": "512M",
            "TimeoutStartSec": "10min",
        }
        if name == EXPORT:
            assert c["Exec"] == (
                "grafana-export --input /input/export.json "
                "--output /out/grafana.sqlite3"
            )
            assert volumes == [
                "%h/reach-around-grafana/input:/input:ro,Z",
                "%h/reach-around/sqlite:/out:z",
            ]
        else:
            assert c["Exec"] == (
                "build --config /config/site.yaml --out /out "
                "--manifest /tmp/manifest.json --assets-inventory /tmp/assets.json"
            )
            assert volumes == [
                "%h/reach-around/config:/config:ro,Z",
                "%h/reach-around/out:/out:Z",
            ]


def test_grafana_pins_and_secret_file() -> None:
    c = read_unit(f"{GRAFANA}.container")["Container"]
    example = ROOT / "examples/grafana/quadlet/reach-around-grafana.container"
    lines = example.read_text("utf-8").splitlines()
    assert f"Image={c['Image']}" in lines
    assert re.search(r"@sha256:[0-9a-f]{64}$", c["Image"])
    assert c["Secret"].split(",") == [
        "reach-around-grafana-admin",
        "type=mount",
        "uid=472",
        "gid=472",
        "mode=0400",
    ]
    plugin = next(
        s for s in lines if s.startswith("Environment=GF_PLUGINS_PREINSTALL_SYNC=")
    )
    pinned_plugin = "GF_PLUGINS_PREINSTALL_SYNC=frser-sqlite-datasource@4.0.6"
    assert plugin == f"Environment={pinned_plugin}"
    env_lines = [v for k, v in c.items() if k.startswith("Environment.")]
    assert len(env_lines) == len(set(env_lines))
    assert set(env_lines) == {
        "GF_SECURITY_ADMIN_PASSWORD__FILE=/run/secrets/reach-around-grafana-admin",
        "GF_USERS_ALLOW_SIGN_UP=false",
        "GF_AUTH_ANONYMOUS_ENABLED=false",
        "GF_SERVER_DOMAIN=127.0.0.1",
        "GF_SERVER_ROOT_URL=http://127.0.0.1:3000/",
        "GF_SERVER_ENFORCE_DOMAIN=true",
        "GF_SECURITY_COOKIE_SECURE=false",
        "GF_SECURITY_COOKIE_SAMESITE=strict",
        "GF_ANALYTICS_REPORTING_ENABLED=false",
        "GF_ANALYTICS_CHECK_FOR_UPDATES=false",
        "GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES=false",
        "GF_SNAPSHOTS_EXTERNAL_ENABLED=false",
        "GF_SECURITY_DISABLE_GRAVATAR=true",
        "GF_NEWS_NEWS_FEED_ENABLED=false",
        "GF_PLUGINS_PREINSTALL_AUTO_UPDATE=false",
        "GF_PLUGINS_PREINSTALL=",
        "GF_PLUGINS_DISABLE_PLUGINS=grafana-lokiexplore-app,grafana-pyroscope-app,"
        "grafana-exploretraces-app,grafana-metricsdrilldown-app,"
        "grafana-advisor-app,grafana-pathfinder-app",
        pinned_plugin,
    }


@pytest.mark.parametrize("job", JOBS)
def test_persistent_timer(job: str) -> None:
    unit = read_unit(f"{job}.timer")
    assert set(unit.sections()) == {"Unit", "Timer", "Install"}
    assert dict(unit["Install"]) == {"WantedBy": "timers.target"}
    minute = "00" if job == BUILD else "20"
    assert dict(unit["Timer"]) == {
        "Unit": f"{job}.service",
        "Persistent": "true",
        "OnCalendar": f"*-*-* *:{minute}:00",
        "RandomizedDelaySec": "5min",
    }


def _parse_hourly_minute(on_calendar: str) -> int:
    match = re.fullmatch(r"(?:\*-\*-\*\s+)?\*:(\d{2}):00", on_calendar.strip())
    assert match is not None, f"unexpected hourly OnCalendar: {on_calendar!r}"
    return int(match.group(1))


def _parse_timeout_minutes(raw: str) -> float:
    match = re.fullmatch(r"(\d+)(min|s)?", raw.strip())
    assert match is not None, f"unexpected TimeoutStartSec: {raw!r}"
    value = int(match.group(1))
    return float(value) if match.group(2) == "min" else value / 60.0


def test_pull_export_schedule_ordering_and_catchup_contract() -> None:
    pull_timer = UnitParser(interpolation=None, delimiters=("=",))
    pull_timer.read_string(
        (SYSTEMD_UNITS / "reach-around-pull.timer").read_text("utf-8")
    )
    pull_service = UnitParser(interpolation=None, delimiters=("=",))
    pull_service.read_string(
        (SYSTEMD_UNITS / "reach-around-pull.service").read_text("utf-8")
    )
    export_timer = read_unit(f"{EXPORT}.timer")
    export_container = read_unit(f"{EXPORT}.container")

    # Cross-unit schedule margin: pull start + pull timeout <= export start,
    # with no silent pull jitter widening the window.
    pull_minute = _parse_hourly_minute(pull_timer["Timer"]["OnCalendar"])
    pull_timeout_min = _parse_timeout_minutes(
        pull_service["Service"]["TimeoutStartSec"]
    )
    export_minute = _parse_hourly_minute(export_timer["Timer"]["OnCalendar"])
    assert "RandomizedDelaySec" not in pull_timer["Timer"]
    assert pull_minute + pull_timeout_min <= export_minute

    # Missed-run catch-up ordering: both timers are persistent, pull orders before
    # export without a cycle, and export requires pull so boot catch-up cannot
    # publish stale aggregates if pull has not succeeded.
    assert pull_timer["Timer"]["Persistent"] == "true"
    assert export_timer["Timer"]["Persistent"] == "true"
    assert pull_service["Unit"]["Before"] == f"{EXPORT}.service"
    assert "Requires" not in pull_service["Unit"]
    assert "After" not in pull_service["Unit"]
    assert export_container["Unit"]["Requires"] == "reach-around-pull.service"
    assert export_container["Unit"]["After"] == "reach-around-pull.service"


def test_local_health_monitors_pull_and_input() -> None:
    health_service = UnitParser(interpolation=None, delimiters=("=",))
    health_service.read_string(
        (SYSTEMD_UNITS / "reach-around-local-health.service").read_text("utf-8")
    )
    exec_start = health_service["Service"]["ExecStart"]
    assert "--oneshot-unit reach-around-pull.service" in exec_start
    assert "--input-file %h/reach-around-grafana/input/export.json" in exec_start
    assert "--oneshot-unit reach-around-grafana-export.service" in exec_start
    assert "--export-file %h/reach-around/sqlite/grafana.sqlite3" in exec_start


def test_install_and_rollback_documented() -> None:
    docs = (ROOT / "docs/containers.md").read_text("utf-8")
    assert "\u2014" not in docs
    install, rollback = docs.split("### Rollback")
    for command in (
        'loginctl enable-linger "$USER"',
        'loginctl show-user "$USER" -p Linger',
        'if [ -e "$base/grafana/grafana.db" ]; then',
        "reach-around-grafana/input",
        "Requires=reach-around-pull.service",
        "TimeoutStartSec=10min",
        "check_storage()",
        "podman secret create --replace reach-around-grafana-admin -",
        "--password-from-stdin",
        "set -euo pipefail",
        "frser-sqlite-datasource@4.0.6",
        "GF_PLUGINS_DISABLE_PLUGINS",
        "GF_PLUGINS_PREINSTALL_DISABLED=true",
        "systemctl --user daemon-reload",
        "systemctl --user list-timers",
        f"systemctl --user start {GRAFANA}.service",
        f"systemctl --user enable --now {BUILD}.timer {EXPORT}.timer",
    ):
        assert command in install
    assert f"systemctl --user disable --now {BUILD}.timer {EXPORT}.timer" in rollback
    assert f"systemctl --user stop {GRAFANA}.service" in rollback
    assert 'loginctl disable-linger "$USER"' in rollback


def test_grafana_docs_aligned_with_deployed_units() -> None:
    grafana_doc = (ROOT / "docs/grafana.md").read_text("utf-8")
    assert "\u2014" not in grafana_doc
    verify_section = grafana_doc.split("**Verify before scheduling.**", 1)[1].split(
        "**Rollback.**", 1
    )[0]
    assert "install -d -m 0700 ~/reach-around/sqlite" in verify_section
    assert "--output ~/reach-around/sqlite/grafana.sqlite3" in verify_section
    assert "--output ~/reach-around-grafana/data/grafana.sqlite3" not in verify_section
    assert "This checkout has no" not in grafana_doc
    assert "Requires=reach-around-pull.service" in grafana_doc
    assert "scripts/local-health.py" in grafana_doc
    assert "deploy/podman/reach-around-grafana-export.container" in grafana_doc
