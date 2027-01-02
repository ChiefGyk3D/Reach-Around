# SPDX-License-Identifier: Apache-2.0
"""Run the private deploy script against a synthetic build and a local KV stub."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "docs" / "examples" / "deploy-private.sh"
MISSING = object()

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="needs bash and jq",
)

# A stand-in for `reach-around build`: it writes the manifest the test chose to
# the --manifest path, like the real CLI.
FAKE_BUILD = """#!/bin/sh
out=""; gated_out=""; manifest=""
while [ $# -gt 0 ]; do
  case "$1" in
    --out) out="$2"; shift 2 ;;
    --gated-out) gated_out="$2"; shift 2 ;;
    --manifest) manifest="$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$out"
[ "${FAKE_GATED:-0}" = 0 ] || {
  [ -n "$gated_out" ] || exit 23
  mkdir -p "$gated_out"
  printf 'private kit' > "$gated_out/kit.html"
  [ -z "${FAKE_PRICE_TABLE:-}" ] || \
    cp "$FAKE_PRICE_TABLE" "$gated_out/sponsor-price-table.json"
}
[ -n "$manifest" ] || manifest="$out.manifest.json"
cp "$FAKE_MANIFEST" "$manifest"
"""


def _run(
    tmp_path: Path,
    retention: Any,
    variable: str | None = None,
    *,
    gated: bool = False,
    settings_extra: str = "",
    deploy: bool = False,
    failure: str = "",
    public_binding: str = "",
    price_table: dict[str, Any] | None = None,
) -> subprocess.CompletedProcess[str]:
    repo = tmp_path / "repo"
    (repo / "worker").mkdir(parents=True)
    shutil.copy(ROOT / "worker" / "wrangler.toml", repo / "worker" / "wrangler.toml")
    if public_binding:
        with (repo / "worker/wrangler.toml").open("a") as config:
            config.write(
                f'\n[[kv_namespaces]]\nbinding = "PUB"\nid = "{public_binding}"\n'
            )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "reach-around"
    fake.write_text(FAKE_BUILD, encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    for name, script in (("doppler", DOPPLER), ("npx", WRANGLER)):
        stub = bindir / name
        stub.write_text(script, encoding="utf-8")
        stub.chmod(0o700)
    body: dict[str, Any] = {"links": {"alpha": "https://example.invalid/a"}}
    if retention is not MISSING:
        body["lead_retention_days"] = retention
    manifest = tmp_path / "fake-manifest.json"
    manifest.write_text(json.dumps(body), encoding="utf-8")
    (tmp_path / "site.yaml").write_text("version: 1\n", encoding="utf-8")
    settings = tmp_path / "settings"
    lines = [
        f"REPO_DIR={repo}",
        f"INSTANCE_CONFIG={tmp_path / 'site.yaml'}",
        f"PRIVATE_DIR={tmp_path / 'private'}",
        f"CLOUDFLARE_ACCOUNT_ID={'0' * 32}",
        "PAGES_PROJECT=example",
        "D1_DATABASE_ID=11111111-2222-3333-4444-555555555555",
        "RATELIMIT_NAMESPACE_ID=4242",
        "SITE_HOST=links.example.invalid",
    ]
    if variable is not None:
        lines.append(f"LEAD_RETENTION_DAYS='{variable}'")
    if gated:
        lines.extend(
            [
                "DOPPLER_CONFIG=dev",
                f"KIT_KV_ID={DEV}",
                f"DEV_KIT_KV_ID={DEV}",
                f"STAGING_KIT_KV_ID={STG}",
                f"PRODUCTION_KIT_KV_ID={PRD}",
                f"PUB_KV_ID={PUB}",
            ]
        )
    lines.append(settings_extra)
    settings.write_text("\n".join(lines) + "\n", encoding="utf-8")
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "FAKE_MANIFEST": str(manifest),
        "FAKE_GATED": "1" if gated else "0",
        "HOME": str(tmp_path),
        "FAILURE": failure,
        "DEV_KIT_KV_ID": DEV,
        "TEST_EXPECTED_KIT": DEV,
        "DOPPLER_CONFIG": "dev",
    }
    if price_table is not None:
        table_file = tmp_path / "fake-price-table.json"
        table_file.write_text(json.dumps(price_table), encoding="utf-8")
        env["FAKE_PRICE_TABLE"] = str(table_file)
    return subprocess.run(  # noqa: S603 - fixed argv, synthetic input
        ["/bin/bash", str(SCRIPT), "--yes" if deploy else "--dry-run", str(settings)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _vars(tmp_path: Path) -> dict[str, Any]:
    text = (tmp_path / "private" / "wrangler.deploy.toml").read_text(encoding="utf-8")
    vars_: dict[str, Any] = tomllib.loads(text)["vars"]
    return vars_


def test_the_manifest_retention_lands_in_the_worker_vars(tmp_path: Path) -> None:
    done = _run(tmp_path, 45)
    assert done.returncode == 0, done.stderr
    assert _vars(tmp_path)["LEAD_RETENTION_DAYS"] == "45"
    assert "45" in done.stdout


def test_a_matching_variable_passes(tmp_path: Path) -> None:
    done = _run(tmp_path, 45, "45")
    assert done.returncode == 0, done.stderr
    assert _vars(tmp_path)["LEAD_RETENTION_DAYS"] == "45"


def test_a_differing_variable_fails_naming_both(tmp_path: Path) -> None:
    done = _run(tmp_path, 45, "90")
    assert done.returncode == 1
    assert "90" in done.stderr and "45" in done.stderr
    assert "LEAD_RETENTION_DAYS" in done.stderr
    assert "privacy.lead_retention_days" in done.stderr


@pytest.mark.parametrize("var", ["0", "366", "abc", "045", "4 5", "-1"])
def test_a_malformed_variable_is_refused(tmp_path: Path, var: str) -> None:
    done = _run(tmp_path, 45, var)
    assert done.returncode == 1
    assert "LEAD_RETENTION_DAYS" in done.stderr


@pytest.mark.parametrize(
    "bad", [MISSING, 0, 366, -1, "30", True, False, 1.5, None, [30], 10**30]
)
def test_a_bad_manifest_retention_is_refused(tmp_path: Path, bad: Any) -> None:
    done = _run(tmp_path, bad)
    assert done.returncode == 1
    assert "lead_retention_days" in done.stderr
    assert not (tmp_path / "private" / "wrangler.deploy.toml").exists()


def test_the_script_does_not_read_the_retention_from_the_environment() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "jq -e" in text and "lead_retention_days" in text
    assert "--manifest" in text  # the manifest sits beside, never inside, the output


def test_a_gated_kit_is_built_outside_the_public_pages_output(tmp_path: Path) -> None:
    done = _run(tmp_path, 45, gated=True)
    assert done.returncode == 0, done.stderr
    private = tmp_path / "private"
    assert (private / "gated-out" / "kit.html").read_text() == "private kit"
    assert not list((private / "site-out").rglob("kit.html"))
    assert _vars(tmp_path)["LEAD_RETENTION_DAYS"] == "45"


DEV = "a" * 32
STG = "b" * 32
PRD = "c" * 32
PUB = "d" * 32

DOPPLER = """#!/bin/sh
set -eu
echo doppler >> "$HOME/calls"
while [ "$1" != -- ]; do shift; done
shift
exec "$@"
"""

WRANGLER = r"""#!/bin/sh
set -eu
echo "$*" >> "$HOME/calls"
[ "$1 $2" = "--no-install wrangler" ]
shift 2
case "$1" in
  d1) exit 0 ;;
  deploy)
    if [ "$FAILURE" = tamper ]; then
      for file in "$HOME"/private/.kit-previous.*; do echo changed > "$file"; done
      exit 43
    fi
    [ "$FAILURE" != worker ]; [ "$FAILURE" != restore ]; exit 0 ;;
  pages)
    [ "$2" = deploy ]
    case "$FAILURE" in
      pages*) [ "$(cat "$HOME/$TEST_EXPECTED_KIT")" = "private kit" ] || exit 44
              exit 45 ;;
    esac
    exit 0 ;;
  kv) ;;
  *) exit 31 ;;
esac
namespace="$(python3 -I - "$@" <<'PYTHON'
import sys, tomllib
from pathlib import Path

args = sys.argv[1:]
assert args[-5:-1] == ["--binding", "KIT", "--remote", "--config"]
assert args.count("--binding") == args.count("--config") == 1
assert "--namespace-id" not in args
bindings = tomllib.loads(Path(args[-1]).read_text())["kv_namespaces"]
[namespace] = [item["id"] for item in bindings if item["binding"] == "KIT"]
print(namespace)
PYTHON
)"
[ "$namespace" = "$TEST_EXPECTED_KIT" ]
key="$HOME/$namespace"
case "$3" in
  list)
    case "$FAILURE" in
      list) exit 33 ;;
      malformed) echo '{}' ;;
      wrong-prefix) echo '[{"name":"other"}]' ;;
      mixed-prefix) echo '[{"name":"kit/v10"},{"name":"other"}]' ;;
      *)
        if [ -f "$key" ]; then echo '[{"name":"kit/v1"}]'
        else echo '[{"name":"kit/v10"}]'; fi ;;
    esac ;;
  get)
    [ "$4" = kit/v1 ]
    [ "$FAILURE" != get ]
    cat "$key" ;;
  put)
    [ "$4" = kit/v1 ] && [ "$5" = --path ] || exit 34
    case "$6" in
      */kit.html)
        cp "$6" "$key"
        [ "$FAILURE" != upload ] ;;
      *)
        [ "$FAILURE" != restore ]
        [ "$FAILURE" != pages-rollback ]
        cp "$6" "$key" ;;
    esac ;;
  delete)
    [ "$4" = kit/v1 ]
    [ "$FAILURE" != pages-rollback ]
    rm -f "$key" ;;
  *) exit 35 ;;
esac
"""


@pytest.mark.parametrize(
    "extra",
    [
        "unset KIT_KV_ID",
        "unset DEV_KIT_KV_ID",
        f"DOPPLER_CONFIG=prd\nKIT_KV_ID={PRD}\nunset STAGING_KIT_KV_ID",
        f"DOPPLER_CONFIG=stg\nKIT_KV_ID={STG}\nunset PRODUCTION_KIT_KV_ID",
        "unset STAGING_KIT_KV_ID",
        "unset PRODUCTION_KIT_KV_ID",
        "unset PUB_KV_ID",
        f"PUB_KV_ID={DEV}",
        f"PUB_KV_ID={'0' * 32}",
        "PUB_KV_ID=bad",
        "unset DOPPLER_CONFIG",
        "DOPPLER_CONFIG=other",
        "DOPPLER_CONFIG=prd",
        f"KIT_KV_ID={PRD}",
        f"KIT_KV_ID={DEV}A",
        f"KIT_KV_ID='{DEV}\n{DEV}'",
        f"DEV_KIT_KV_ID={'0' * 32}",
        f"STAGING_KIT_KV_ID={DEV}",
        f"PRODUCTION_KIT_KV_ID={PRD}\nSTAGING_KIT_KV_ID={PRD}",
        "PRODUCTION_KIT_KV_ID=bad",
        f"LIVE_KV_ID={DEV}",
        f"PRODUCTION_LIVE_KV_ID={DEV.upper()}",
    ],
)
def test_refuses_untrusted_kit_target_before_doppler(
    tmp_path: Path, extra: str
) -> None:
    result = _run(tmp_path, 45, gated=True, settings_extra=extra, deploy=True)
    assert result.returncode != 0
    assert "error:" in result.stderr
    assert DEV not in result.stderr and PRD not in result.stderr
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("failure", ["worker", "pages", "upload", ""])
@pytest.mark.parametrize("present", [False, True])
def test_kit_transaction(tmp_path: Path, failure: str, present: bool) -> None:
    key = tmp_path / DEV
    previous = b"old private value\n\x00"
    if present:
        key.write_bytes(previous)
    result = _run(tmp_path, 45, gated=True, deploy=True, failure=failure)
    assert bool(result.returncode) == bool(failure), result.stderr
    if failure and not present:
        assert not key.exists()
    else:
        assert key.read_bytes() == (previous if failure else b"private kit")
    calls = (tmp_path / "calls").read_text()
    assert calls.index("kv key list") < calls.index("kv key put")
    if failure == "pages":
        assert result.returncode == 45
        before, after = calls.split("wrangler pages deploy")
        assert "kv key put kit/v1" in before
        assert "wrangler deploy" in before
        assert ("kv key put kit/v1" if present else "kv key delete kit/v1") in after
    for private in ("old private value", "private kit"):
        assert private not in result.stdout + result.stderr + calls
    assert not list((tmp_path / "private").glob(".kit-previous.*"))


@pytest.mark.parametrize(
    "failure", ["malformed", "wrong-prefix", "mixed-prefix", "list", "get"]
)
def test_snapshot_failure_stops_before_upload(tmp_path: Path, failure: str) -> None:
    key = tmp_path / DEV
    key.write_text("previous")
    result = _run(tmp_path, 45, gated=True, deploy=True, failure=failure)
    assert result.returncode != 0 and result.stderr
    assert key.read_text() == "previous"
    calls = (tmp_path / "calls").read_text()
    assert "kv key list --prefix kit/v1" in calls
    assert "kv key put" not in calls
    assert "kv key delete" not in calls


@pytest.mark.parametrize("failure", ["restore", "tamper"])
def test_failed_restore_is_reported(tmp_path: Path, failure: str) -> None:
    (tmp_path / DEV).write_text("previous")
    result = _run(tmp_path, 45, gated=True, deploy=True, failure=failure)
    assert result.returncode != 0
    assert "restore failed" in result.stderr
    assert (tmp_path / DEV).read_text() == "private kit"
    assert len(list((tmp_path / "private").glob(".kit-previous.*"))) == 1


@pytest.mark.parametrize(("config", "target"), [("stg", STG), ("prd", PRD)])
def test_selected_tier_is_bound(tmp_path: Path, config: str, target: str) -> None:
    extra = f"DOPPLER_CONFIG={config}\nKIT_KV_ID={target}\nunset DEV_KIT_KV_ID"
    result = _run(tmp_path, 45, gated=True, settings_extra=extra)
    assert result.returncode == 0, result.stderr
    toml = (tmp_path / "private" / "wrangler.deploy.toml").read_text()
    assert tomllib.loads(toml)["kv_namespaces"] == [{"binding": "KIT", "id": target}]
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("present", [False, True])
def test_pages_failure_reports_failed_rollback(tmp_path: Path, present: bool) -> None:
    key = tmp_path / DEV
    if present:
        key.write_bytes(b"previous")
    result = _run(tmp_path, 45, gated=True, deploy=True, failure="pages-rollback")
    assert result.returncode != 0
    assert "kit/v1 restore failed" in result.stderr
    before, after = (tmp_path / "calls").read_text().split("wrangler pages deploy")
    assert "kv key put kit/v1" in before
    assert ("kv key put kit/v1" if present else "kv key delete kit/v1") in after
    assert key.read_bytes() == b"private kit"


@pytest.mark.parametrize("binding", [DEV, "e" * 32, PUB])
def test_private_public_binding(tmp_path: Path, binding: str) -> None:
    result = _run(tmp_path, 45, gated=True, deploy=True, public_binding=binding)
    if binding == PUB:
        assert result.returncode == 0, result.stderr
        assert (tmp_path / DEV).read_bytes() == b"private kit"
    else:
        assert result.returncode != 0
        assert not (tmp_path / "calls").exists()


def test_sponsor_price_table_enforces_0600_mode_on_existing_wrangler_toml(
    tmp_path: Path,
) -> None:
    private = tmp_path / "private"
    private.mkdir()
    wrangler_toml = private / "wrangler.deploy.toml"
    wrangler_toml.write_text("stale = true\n", encoding="utf-8")
    wrangler_toml.chmod(0o644)
    assert stat.S_IMODE(wrangler_toml.stat().st_mode) == 0o644

    price_table = {
        "schema_version": 1,
        "kind": "reach-around-sponsor-price-table",
        "currency": "USD",
        "deliverables": [],
    }
    done = _run(
        tmp_path,
        45,
        gated=True,
        settings_extra="QUOTE_LIMITER_NAMESPACE_ID=4343",
        price_table=price_table,
    )
    assert done.returncode == 0, done.stderr
    assert stat.S_IMODE(wrangler_toml.stat().st_mode) == 0o600
    assert json.loads(_vars(tmp_path)["SPONSOR_PRICE_TABLE"]) == price_table
    assert not list(private.glob(".wrangler.deploy.toml.*"))


def test_wrangler_config_symlink_is_refused(tmp_path: Path) -> None:
    private = tmp_path / "private"
    private.mkdir()
    outside = tmp_path / "outside.toml"
    outside.write_text("original\n", encoding="utf-8")
    (private / "wrangler.deploy.toml").symlink_to(outside)

    price_table = {
        "schema_version": 1,
        "kind": "reach-around-sponsor-price-table",
        "currency": "USD",
        "deliverables": [],
    }
    done = _run(
        tmp_path,
        45,
        gated=True,
        settings_extra="QUOTE_LIMITER_NAMESPACE_ID=4343",
        price_table=price_table,
    )
    assert done.returncode != 0
    assert "symlink" in done.stderr
    assert outside.read_text(encoding="utf-8") == "original\n"
