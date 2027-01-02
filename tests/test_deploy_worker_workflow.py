# SPDX-License-Identifier: Apache-2.0
"""The reusable Worker deploy (.github/workflows/deploy-worker.yml, issue #596).

Two kinds of test. The shell in the real steps is run with sample values: the
deploy config the reusable workflow renders must equal what the inline steps of
deploy-test.yml render (golden files, made from deploy-test.yml's own step), and
the quiet switches and the Worker name override are checked. The YAML itself is
guarded: pins, least-privilege permissions, no GitHub secret anywhere, no
placeholder id, id-token only on the job that fetches credentials.

deploy-test.yml does not call the reusable workflow yet: a same-repository
`uses: ./...` call fails zizmor 1.30.1 (self-repository) and `$/...` fails
actionlint 1.7.12, so a follow-up PR switches it to a commit-pinned call once
this one is merged. Until then both files carry the same Write deploy config
step and these tests hold them equal.

To regenerate the goldens after an intended change to the step, run
`UPDATE_WORKER_DEPLOY_GOLDEN=1 pytest tests/test_deploy_worker_workflow.py -k golden`
and review the diff: they are rewritten from deploy-test.yml's inline step."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
CALLEE = WORKFLOWS / "deploy-worker.yml"
CALLER = WORKFLOWS / "deploy-test.yml"
GOLDEN = ROOT / "tests" / "fixtures" / "worker_deploy"

PIN = re.compile(r"[\w./-]+@[0-9a-f]{40}")
COMMENT_PIN = re.compile(r"uses:\s+\S+@[0-9a-f]{40}\s+#\s+v\d+(\.\d+)*\s*$")

# The inputs deploy-test.yml passes for the test deploy. The golden file
# tests/fixtures/worker_deploy/test.active.toml was rendered by the step of the
# UNCHANGED deploy-test.yml (before issue #596) with exactly these values.
TEST_ENV = {
    "D1_DATABASE_ID": "11111111-2222-3333-4444-555555555555",
    "RATELIMIT_NAMESPACE_ID": "2001",
    "SITE_HOST": "links-test.example.test",
    "ZONE_NAME": "example.test",
    "LINK_IDS": '["example-one","example-two"]',
    "DESTINATION_KINDS": '{"example-one":"link","example-two":"link"}',
    "LEAD_RETENTION_DAYS": "30",
    "ALERTS_CONFIG": '{"analytics_health":true}',
    "LIVE_TWITCH_HANDLE": "n0tst",
    "LIVE_KICK_HANDLE": "n0tst-kick",
    "LIVE_KV_ID": "0123456789abcdef0123456789abcdef",
    "PAGE_VIEWS": "true",
    "PAGE_IDS": '["home","kit"]',
    "VIEW_LIMITER_NAMESPACE_ID": "2002",
    "VIEWS_PER_HOUR": "120",
    "BOT_VIEWS_PER_HOUR": "30",
    "ACCOUNT_VIEWS_PER_HOUR": "480",
    "ACCOUNT_BOT_VIEWS_PER_HOUR": "120",
    "ROUTE_BUDGET_GATE": "100",
    "MAX_LEADS": "500",
    "D1_DAILY_WRITE_QUOTA": "100000",
    "CLICK_DAILY_WRITE_CEILING": "20000",
    "BEACON_MODE": "observe",
    "MINT_LIMITER_NAMESPACE_ID": "2003",
}
# What an instance repository's staging deploy might pass.
STAGING_ENV = {
    "D1_DATABASE_ID": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    "RATELIMIT_NAMESPACE_ID": "3001",
    "SITE_HOST": "staging.example.test",
    "ZONE_NAME": "example.test",
    "LINK_IDS": '["alpha","beta"]',
    "DESTINATION_KINDS": '{"alpha":"link","beta":"link"}',
    "LEAD_RETENTION_DAYS": "90",
    "D1_DAILY_WRITE_QUOTA": "100000",
    "CLICK_DAILY_WRITE_CEILING": "20000",
}


def load(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data


def call_spec() -> dict[str, Any]:
    """The `on.workflow_call` block. YAML 1.1 reads the key `on` as True."""
    data: dict[Any, Any] = yaml.safe_load(CALLEE.read_text(encoding="utf-8"))
    spec: dict[str, Any] = data[True]["workflow_call"]
    return spec


def callee_steps() -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = load(CALLEE)["jobs"]["deploy"]["steps"]
    return result


def step(name: str, path: Path = CALLEE) -> dict[str, Any]:
    jobs: dict[str, Any] = load(path)["jobs"]
    # `deploy` first; the callee's `validate` job holds the pin and compare steps
    steps: list[dict[str, Any]] = [
        s for job in ("deploy", "validate") if job in jobs for s in jobs[job]["steps"]
    ]
    found = [s for s in steps if s.get("name") == name]
    assert len(found) == 1, name
    return found[0]


def render(
    tmp_path: Path, env: dict[str, str], path: Path = CALLEE
) -> subprocess.CompletedProcess[str]:
    """Run the real 'Write deploy config' script against worker/wrangler.toml."""
    (tmp_path / "wrangler.toml").write_text(
        (ROOT / "worker" / "wrangler.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return subprocess.run(  # noqa: S603 - fixed argv and sample values
        [
            "/bin/bash",
            "-c",
            step("Write deploy config", path)["run"].replace(
                "../.github/scripts/deploy-guard.py",
                str(ROOT / ".github/scripts/deploy-guard.py"),
            ),
        ],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        check=False,
    )


def active_lines(path: Path) -> list[str]:
    """The lines that do something: comments and blank lines dropped, so a
    comment edit in worker/wrangler.toml never moves the golden."""
    return [
        ln
        for ln in path.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]


# ---- the rendered config is what deploy-test.yml renders ----------------------


@pytest.mark.parametrize("path", [CALLER, CALLEE], ids=["inline", "reusable"])
@pytest.mark.parametrize(
    ("name", "env"), [("test", TEST_ENV), ("staging", STAGING_ENV)]
)
def test_the_rendered_config_matches_the_golden(
    tmp_path: Path, path: Path, name: str, env: dict[str, str]
) -> None:
    done = render(tmp_path, env, path)
    assert done.returncode == 0, done.stdout + done.stderr
    rendered = active_lines(tmp_path / "wrangler.deploy.toml")
    golden_file = GOLDEN / f"{name}.active.toml"
    if os.environ.get("UPDATE_WORKER_DEPLOY_GOLDEN") == "1" and path == CALLER:
        golden_file.write_text("\n".join(rendered) + "\n", encoding="utf-8")
    golden = active_lines(golden_file)
    assert golden, "the golden is empty; the comparison would be vacuous"
    assert rendered == golden


@pytest.mark.parametrize("page_views", [None, "false", "true"])
def test_mint_cap_is_written_independently_of_page_views(
    tmp_path: Path, page_views: str | None
) -> None:
    env = {
        **(TEST_ENV if page_views == "true" else STAGING_ENV),
        "MINT_CLAIMS_PER_HOUR": "123",
    }
    if page_views is not None:
        env["PAGE_VIEWS"] = page_views
    done = render(tmp_path, env)
    assert done.returncode == 0, done.stdout + done.stderr
    data = tomllib.loads((tmp_path / "wrangler.deploy.toml").read_text("utf-8"))
    assert data["vars"]["MINT_CLAIMS_PER_HOUR"] == "123"


@pytest.mark.parametrize("value", ["letters", "0", "100001", "1000000"])
def test_mint_cap_writer_rejects_invalid_values(tmp_path: Path, value: str) -> None:
    done = render(tmp_path, {**STAGING_ENV, "MINT_CLAIMS_PER_HOUR": value})
    assert done.returncode != 0
    assert "MINT_CLAIMS_PER_HOUR" in done.stdout + done.stderr


@pytest.mark.parametrize("page_views", [None, "false", "true"])
def test_mint_site_cap_is_written_independently_of_page_views(
    tmp_path: Path, page_views: str | None
) -> None:
    env = {
        **(TEST_ENV if page_views == "true" else STAGING_ENV),
        "MINT_CLAIMS_PER_SITE_HOUR": "123",
    }
    if page_views is not None:
        env["PAGE_VIEWS"] = page_views
    done = render(tmp_path, env)
    assert done.returncode == 0, done.stdout + done.stderr
    data = tomllib.loads((tmp_path / "wrangler.deploy.toml").read_text("utf-8"))
    assert data["vars"]["MINT_CLAIMS_PER_SITE_HOUR"] == "123"


@pytest.mark.parametrize("value", ["letters", "0", "100001", "1000000"])
def test_mint_site_cap_writer_rejects_invalid_values(
    tmp_path: Path, value: str
) -> None:
    done = render(tmp_path, {**STAGING_ENV, "MINT_CLAIMS_PER_SITE_HOUR": value})
    assert done.returncode != 0
    assert "MINT_CLAIMS_PER_SITE_HOUR" in done.stdout + done.stderr


def _destination_kinds(tmp_path: Path, env: dict[str, str], path: Path) -> str:
    done = render(tmp_path, env, path)
    assert done.returncode == 0, done.stdout + done.stderr
    data = tomllib.loads((tmp_path / "wrangler.deploy.toml").read_text("utf-8"))
    value: str = data["vars"]["DESTINATION_KINDS"]
    return value


@pytest.mark.parametrize("path", [CALLER, CALLEE], ids=["inline", "reusable"])
@pytest.mark.parametrize(
    "supplied",
    [
        '{"alpha":"link","beta":"social_icon"}',
        '{"only-one":"link"}',
    ],
)
def test_a_manifest_supplied_destination_kinds_is_deployed_as_valid_json(
    tmp_path: Path, path: Path, supplied: str
) -> None:
    # Issue #666: a default written inside the parameter expansion appended a
    # stray closing brace, so the Worker's JSON.parse refused the value.
    env = {**STAGING_ENV, "DESTINATION_KINDS": supplied}
    value = _destination_kinds(tmp_path, env, path)
    assert json.loads(value) == json.loads(supplied)
    assert value == supplied


@pytest.mark.parametrize("path", [CALLER, CALLEE], ids=["inline", "reusable"])
def test_an_unset_destination_kinds_falls_back_to_the_valid_example(
    tmp_path: Path, path: Path
) -> None:
    env = {k: v for k, v in STAGING_ENV.items() if k != "DESTINATION_KINDS"}
    value = _destination_kinds(tmp_path, env, path)
    assert json.loads(value) == {"example-one": "link", "example-two": "link"}


def test_the_golden_bites(tmp_path: Path) -> None:
    """A changed input changes the render, so the comparison above is not blind."""
    done = render(tmp_path, {**STAGING_ENV, "SITE_HOST": "other.example.test"})
    assert done.returncode == 0
    assert active_lines(tmp_path / "wrangler.deploy.toml") != active_lines(
        GOLDEN / "staging.active.toml"
    )


def test_the_golden_names_no_kill_switch_and_the_default_worker_name() -> None:
    # Kill switches are unset unless asked for, and the Worker name is not in
    # the file: it is passed with --name (see below).
    for name in ("test", "staging"):
        text = (GOLDEN / f"{name}.active.toml").read_text(encoding="utf-8")
        assert "KILL" not in text
        assert 'name = "reach-around-clicks"\n' in text


# ---- the kill switches and quiet ----------------------------------------------


def _kills(path: Path) -> set[str]:
    return {
        ln.split(" = ")[0]
        for ln in active_lines(path)
        if ln.split(" = ")[0] in {"CLICKS_KILL", "VIEWS_KILL", "SCHEDULED_KILL"}
    }


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, set()),
        ({"CLICKS_KILL": "false", "VIEWS_KILL": "false"}, set()),
        ({"CLICKS_KILL": "true"}, {"CLICKS_KILL"}),
        (
            {"SCHEDULED_KILL": "true", "VIEWS_KILL": "true"},
            {"SCHEDULED_KILL", "VIEWS_KILL"},
        ),
        (
            {"CLICKS_KILL": "true", "VIEWS_KILL": "true", "SCHEDULED_KILL": "true"},
            {"CLICKS_KILL", "VIEWS_KILL", "SCHEDULED_KILL"},
        ),
        # only the exact text true switches one on
        ({"CLICKS_KILL": "1", "VIEWS_KILL": "True", "SCHEDULED_KILL": "yes"}, set()),
    ],
)
def test_kill_switches_are_written_only_for_the_exact_text_true(
    tmp_path: Path, env: dict[str, str], expected: set[str]
) -> None:
    done = render(tmp_path, {**STAGING_ENV, **env})
    assert done.returncode == 0, done.stdout + done.stderr
    out = tmp_path / "wrangler.deploy.toml"
    assert _kills(out) == expected
    for name in expected:
        assert f'{name} = "1"' in active_lines(out)


def test_quiet_turns_all_three_switches_on_and_each_switch_can_be_set_alone() -> None:
    env = step("Write deploy config")["env"]
    for name, own in (
        ("CLICKS_KILL", "clicks_kill"),
        ("VIEWS_KILL", "views_kill"),
        ("SCHEDULED_KILL", "scheduled_kill"),
    ):
        assert env[name] == "${{ inputs.quiet || inputs." + own + " }}"


def test_a_quiet_deploy_does_not_migrate_and_a_normal_one_does() -> None:
    migrate = step("Apply D1 migrations")
    assert migrate["if"] == "${{ !inputs.quiet }}"
    assert "migrations apply DB --remote" in migrate["run"]
    # the Worker deploy itself always runs
    assert "if" not in step("Deploy the Worker")
    names = [s.get("name") for s in callee_steps()]
    # normal order: migrations, then the Worker (as deploy-test.yml always did)
    assert names.index("Apply D1 migrations") < names.index("Deploy the Worker")


# ---- the Worker name override ---------------------------------------------------


def test_the_worker_is_always_deployed_under_the_name_input() -> None:
    deploy = step("Deploy the Worker")
    assert deploy["env"]["WORKER_NAME"] == "${{ inputs.worker_name }}"
    assert '--name "$WORKER_NAME"' in deploy["run"]
    assert "--config wrangler.deploy.toml" in deploy["run"]
    spec = call_spec()["inputs"]["worker_name"]
    # required, with no default: omitting it can never fall back to the test Worker
    assert spec.get("required") is True and "default" not in spec


@pytest.mark.parametrize("bad", ["", "UPPER", "-lead", "a b", "a;b", "a" * 64, "x\ny"])
def test_a_bad_worker_name_is_refused(bad: str) -> None:
    done = _check({"WORKER_NAME": bad})
    assert done.returncode != 0, bad
    assert "WORKER_NAME" in done.stdout or "worker_name" in done.stdout


def test_a_good_worker_name_passes_the_same_check() -> None:
    assert _check({"WORKER_NAME": "reach-around-clicks-staging"}).returncode == 0


# ---- the plain-configuration check ----------------------------------------------

CHECK_BASE = {
    "CLOUDFLARE_ACCOUNT_ID": "acct",
    "WORKER_NAME": "reach-around-clicks-staging",
    "D1_DATABASE_ID": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    "RATELIMIT_NAMESPACE_ID": "3001",
    "SITE_HOST": "staging.example.test",
}


def _check(extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv and sample values
        [
            "/bin/bash",
            "-c",
            step("Check configuration")["run"].replace(
                "engine/.github/scripts/deploy-guard.py",
                str(ROOT / ".github/scripts/deploy-guard.py"),
            ),
        ],
        env={"PATH": "/usr/bin:/bin", **CHECK_BASE, **extra},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("extra", "needle"),
    [
        ({"D1_DATABASE_ID": "00000000-0000-0000-0000-000000000000"}, "placeholder"),
        ({"RATELIMIT_NAMESPACE_ID": "1001"}, "placeholder"),
        (
            {
                "PAGE_VIEWS": "true",
                "PAGE_IDS": '["home"]',
                "ZONE_NAME": "example.test",
                "VIEW_LIMITER_NAMESPACE_ID": "1002",
            },
            "placeholder",
        ),
        (
            {
                "BEACON_MODE": "observe",
                "MINT_LIMITER_NAMESPACE_ID": "1004",
            },
            "MINT_LIMITER_NAMESPACE_ID",
        ),
        (
            {
                "LIVE_TWITCH_HANDLE": "n0tst",
                "LIVE_KV_ID": "0" * 32,
            },
            "placeholder",
        ),
    ],
)
def test_placeholder_ids_from_wrangler_toml_are_refused(
    extra: dict[str, str], needle: str
) -> None:
    done = _check(extra)
    assert done.returncode != 0
    assert needle in done.stdout


def test_the_check_is_not_vacuous_a_good_set_passes() -> None:
    assert _check({}).returncode == 0
    assert (
        _check(
            {
                "PAGE_VIEWS": "true",
                "PAGE_IDS": '["home"]',
                "ZONE_NAME": "example.test",
                "VIEW_LIMITER_NAMESPACE_ID": "3002",
            }
        ).returncode
        == 0
    )


@pytest.mark.parametrize(
    "bad",
    ["[]", '"x"', "{", "{'a': 1}", '{"a": "b;c"}', '{"a":"$(x)"}', "x" * 7000],
)
def test_sites_must_be_one_json_object_of_plain_characters(bad: str) -> None:
    assert _check({"SITES": bad}).returncode != 0


def test_a_good_sites_value_passes_and_is_written(tmp_path: Path) -> None:
    sites = '{"links":{"hosts":["staging.example.test"],"mode":"beacon"}}'
    assert _check({"SITES": sites}).returncode == 0
    done = render(tmp_path, {**STAGING_ENV, "SITES": sites})
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"SITES = '{sites}'" in active_lines(tmp_path / "wrangler.deploy.toml")


ZONE = {"ZONE_NAME": "example.test"}
HOST = CHECK_BASE["SITE_HOST"]  # staging.example.test


@pytest.mark.parametrize("bad", ["a b/e/*", "x/e/*;rm", "Host/e/*", "nopath", "/e/*"])
def test_a_malformed_route_pattern_is_refused(bad: str) -> None:
    done = _check({**ZONE, "ROUTE_PATTERN": bad})
    assert done.returncode != 0
    assert "route_pattern" in done.stdout


@pytest.mark.parametrize(
    "route",
    [
        "*/*",
        "***/*",
        "*.*/*",
        "*/e/*",
        "*.example.test/e/*",
        "example.test/e/*",
        "victim.example.test/*",
        "victim.example.org/*",
        f"{HOST}.evil.test/e/*",
        f"x{HOST}/e/*",
    ],
)
def test_a_route_that_is_not_exactly_the_site_host_is_refused(route: str) -> None:
    done = _check({**ZONE, "ROUTE_PATTERN": route})
    assert done.returncode != 0, route
    assert "route_pattern" in done.stdout


def test_a_route_needs_the_zone_and_the_exact_host_passes() -> None:
    assert _check({"ROUTE_PATTERN": f"{HOST}/e/*"}).returncode != 0
    assert _check({**ZONE, "ROUTE_PATTERN": f"{HOST}/e/*"}).returncode == 0
    assert _check({**ZONE, "ROUTE_PATTERN": f"{HOST}/x/*"}).returncode != 0


@pytest.mark.parametrize(
    "zone", ["other.test", "ample.test", "test.example", "evil.com"]
)
def test_the_zone_must_be_the_site_host_or_a_parent_of_it(zone: str) -> None:
    done = _check({"ZONE_NAME": zone})
    assert done.returncode != 0
    assert "ZONE_NAME" in done.stdout


@pytest.mark.parametrize("zone", ["example.test", "staging.example.test", "test"])
def test_a_parent_zone_or_the_host_itself_passes(zone: str) -> None:
    # "test" is only 4 characters, still a plain hostname of 3 or more
    assert _check({"ZONE_NAME": zone}).returncode == 0


@pytest.mark.parametrize(
    "env",
    [
        {"ZONE_NAME": "other.test"},
        {"ZONE_NAME": "example.test", "ROUTE_PATTERN": "*.example.test/e/*"},
        {"ZONE_NAME": "example.test", "ROUTE_PATTERN": "***/*"},
        {"ZONE_NAME": "example.test", "ROUTE_PATTERN": "victim.example.test/*"},
        {"ROUTE_PATTERN": "staging.example.test/e/*"},
    ],
)
def test_the_write_step_locks_the_zone_and_the_route_again(
    tmp_path: Path, env: dict[str, str]
) -> None:
    # The second lock: the write step refuses these on its own, with no
    # Check configuration step in front of it.
    done = render(tmp_path, {**STAGING_ENV, "ZONE_NAME": "", **env})
    assert done.returncode != 0
    assert (
        not (tmp_path / "wrangler.deploy.toml").exists() or "::error::" in done.stdout
    )


@pytest.mark.parametrize(
    "ns", ["01001", "001001", "01002", "01004", "02001", "0", "00", "1e3", " 1", "1\n2"]
)
def test_namespace_ids_have_no_leading_zero_and_so_compare_numerically(ns: str) -> None:
    # 01001 is the placeholder 1001 spelled with a zero: refused, as a shape.
    assert _check({"RATELIMIT_NAMESPACE_ID": ns}).returncode != 0
    assert (
        _check(
            {
                "PAGE_VIEWS": "true",
                "PAGE_IDS": '["home"]',
                "ZONE_NAME": "example.test",
                "VIEW_LIMITER_NAMESPACE_ID": ns,
            }
        ).returncode
        != 0
    )
    assert (
        _check({"BEACON_MODE": "observe", "MINT_LIMITER_NAMESPACE_ID": ns}).returncode
        != 0
    )


def test_a_namespace_id_with_a_leading_zero_is_refused_by_the_write_step(
    tmp_path: Path,
) -> None:
    for name in ("RATELIMIT_NAMESPACE_ID",):
        done = render(tmp_path, {**STAGING_ENV, name: "03001"})
        assert done.returncode != 0
        assert "RATELIMIT_NAMESPACE_ID" in done.stdout


@pytest.mark.parametrize(
    "uuid",
    [
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeee",  # one short
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeeee",  # one long
        "-" * 36,
        "aaaaaaaabbbbccccddddeeeeeeeeeeeeeeee",
        "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\nx",
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeeg",
        "aaaa-aaaa-bbbb-cccc-dddd-eeeeeeeeeeee"[:36],
    ],
)
def test_the_d1_database_id_must_be_uuid_shaped(uuid: str) -> None:
    done = _check({"D1_DATABASE_ID": uuid})
    assert done.returncode != 0
    assert "D1_DATABASE_ID" in done.stdout


def test_the_write_step_locks_the_uuid_shape_again(tmp_path: Path) -> None:
    done = render(tmp_path, {**STAGING_ENV, "D1_DATABASE_ID": "-" * 36})
    assert done.returncode != 0
    assert "D1_DATABASE_ID" in done.stdout


def test_the_site_host_must_be_one_of_the_hosts_in_sites() -> None:
    other = '{"links":{"hosts":["other.example.test"],"mode":"beacon"}}'
    done = _check({"SITES": other})
    assert done.returncode != 0
    assert "SITES" in done.stdout
    assert _check({"SITES": '{"links":{"mode":"beacon"}}'}).returncode != 0
    both = f'{{"a":{{"hosts":["other.example.test"]}},"b":{{"hosts":["{HOST}"]}}}}'
    assert _check({"SITES": both}).returncode == 0


@pytest.mark.parametrize("value", ['["a"]\nzzz', 'zzz\n["a"]', '["A"]', "[]", '["a"] '])
def test_link_ids_is_tested_as_a_whole_value(value: str) -> None:
    done = _check({"LINK_IDS": value})
    assert done.returncode != 0
    assert "LINK_IDS" in done.stdout


@pytest.mark.parametrize("value", ['["a"]', '["a","b-1"]', '["a", "b"]'])
def test_a_good_link_ids_passes(value: str) -> None:
    assert _check({"LINK_IDS": value}).returncode == 0


def test_kit_kill_is_its_own_input_and_quiet_does_not_set_it(tmp_path: Path) -> None:
    env = step("Write deploy config")["env"]
    assert env["KIT_KILL"] == "${{ inputs.kit_kill }}"
    assert "quiet" not in env["KIT_KILL"]
    spec = call_spec()["inputs"]["kit_kill"]
    assert spec["type"] == "boolean" and spec["default"] is False
    done = render(tmp_path, {**STAGING_ENV, "KIT_KILL": "true"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert 'KIT_KILL = "1"' in active_lines(tmp_path / "wrangler.deploy.toml")
    done = render(tmp_path, {**STAGING_ENV, "KIT_KILL": "false"})
    assert 'KIT_KILL = "1"' not in active_lines(tmp_path / "wrangler.deploy.toml")


def test_a_route_pattern_overrides_the_default_route(tmp_path: Path) -> None:
    done = render(
        tmp_path, {**STAGING_ENV, "ROUTE_PATTERN": "staging.example.test/e/deploy-*"}
    )
    assert done.returncode == 0, done.stdout + done.stderr
    lines = active_lines(tmp_path / "wrangler.deploy.toml")
    assert 'pattern = "staging.example.test/e/deploy-*"' in lines
    assert 'pattern = "staging.example.test/e/*"' not in lines


# ---- the engine pin -------------------------------------------------------------


ENGINE = "ChiefGyk3D/Reach-Around"
SHA = "0123456789abcdef" * 2 + "01234567"


def _pin(
    repo: str, ref: str, environment: str = "staging"
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv and sample values
        ["/bin/bash", "-c", step("Check the engine pin")["run"]],
        env={
            "PATH": "/usr/bin:/bin",
            "ENVIRONMENT": environment,
            "ENGINE_REPO": repo,
            "ENGINE_REF": ref,
        },
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "ref",
    ["main", "v0.2", "v0.2.0-rc1", "V0.2.0", "a" * 39, "A" * 40, "a" * 41, ""],
)
def test_the_engine_ref_must_be_a_commit_or_a_release_tag(ref: str) -> None:
    assert _pin(ENGINE, ref).returncode != 0


@pytest.mark.parametrize("ref", [SHA, "v0.2.0", "v10.20.30"])
def test_a_commit_or_release_tag_passes_the_shape_check(ref: str) -> None:
    assert _pin(ENGINE, ref).returncode == 0


@pytest.mark.parametrize(
    "repo",
    ["", "owner", "a/b/c", "o/n;x", "o/n n", "someone/Reach-Around", "ChiefGyk3D/fork"],
)
def test_only_the_engine_repository_is_accepted(repo: str) -> None:
    done = _pin(repo, SHA)
    assert done.returncode != 0
    assert "engine_repo" in done.stdout


@pytest.mark.parametrize(
    "environment",
    ["", "a", "Staging", "1abc", "-x", "a_b", "a" * 32, "a b", "ok\nbad", "a/b"],
)
def test_a_bad_environment_name_is_refused(environment: str) -> None:
    done = _pin(ENGINE, SHA, environment)
    assert done.returncode != 0
    assert "environment" in done.stdout


@pytest.mark.parametrize(
    "environment", ["test", "staging", "production", "a1", "a" * 31]
)
def test_a_plain_environment_name_passes(environment: str) -> None:
    assert _pin(ENGINE, SHA, environment).returncode == 0


def _compare(
    tmp_path: Path, reply: str, exit_code: int = 0, ref: str = SHA
) -> subprocess.CompletedProcess[str]:
    """Run the compare step with a fake `gh` that answers with `reply`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "gh"
    fake.write_text(
        '#!/bin/bash\necho "$@" > "$FAKE_GH_ARGS"\n'
        f"printf '%s\\n' '{reply}'\nexit {exit_code}\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    out = tmp_path / "github-output"
    out.write_text("", encoding="utf-8")
    return subprocess.run(  # noqa: S603 - fixed argv and sample values
        ["/bin/bash", "-c", step("Check the engine ref is on main")["run"]],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "FAKE_GH_ARGS": str(tmp_path / "args"),
            "GITHUB_OUTPUT": str(out),
            "GH_TOKEN": "fake",
            "ENGINE_REPO": ENGINE,
            "ENGINE_REF": ref,
        },
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("status", ["identical", "ahead"])
def test_a_ref_that_is_main_or_behind_main_passes_the_compare(
    tmp_path: Path, status: str
) -> None:
    done = _compare(tmp_path, f"{status} {SHA}")
    assert done.returncode == 0, done.stdout + done.stderr
    assert (tmp_path / "github-output").read_text() == f"engine_sha={SHA}\n"
    # base is the ref, head is main: `ahead` then means the ref is an ancestor
    args = (tmp_path / "args").read_text().split()
    assert args[:2] == ["api", f"repos/{ENGINE}/compare/{SHA}...main"]


@pytest.mark.parametrize("status", ["diverged", "behind", "", "Ahead", "ahead!"])
def test_a_ref_that_is_not_on_main_fails_the_compare(
    tmp_path: Path, status: str
) -> None:
    done = _compare(tmp_path, f"{status} {SHA}")
    assert done.returncode != 0
    assert "not on the engine's main" in done.stdout
    assert (tmp_path / "github-output").read_text() == ""


def test_a_failed_api_call_fails_closed(tmp_path: Path) -> None:
    # a ref that does not exist makes `gh api` exit non-zero
    done = _compare(tmp_path, "", exit_code=1)
    assert done.returncode != 0
    assert (tmp_path / "github-output").read_text() == ""


@pytest.mark.parametrize("sha", ["", "xyz", "A" * 40, "a" * 39])
def test_an_unresolvable_commit_fails_the_compare(tmp_path: Path, sha: str) -> None:
    done = _compare(tmp_path, f"ahead {sha}")
    assert done.returncode != 0
    assert (tmp_path / "github-output").read_text() == ""


def test_the_deploy_job_checks_out_the_commit_the_compare_resolved() -> None:
    data = load(CALLEE)
    checkout = next(
        s for s in callee_steps() if "actions/checkout@" in s.get("uses", "")
    )
    assert checkout["with"]["ref"] == "${{ needs.validate.outputs.engine_sha }}"
    # the repository is fixed too, not taken from an input
    assert checkout["with"]["repository"] == ENGINE
    assert data["jobs"]["deploy"]["needs"] == "validate"
    assert (
        data["jobs"]["validate"]["outputs"]["engine_sha"]
        == "${{ steps.compare.outputs.engine_sha }}"
    )


# ---- supply chain, permissions, secrets -----------------------------------------


def all_workflows() -> list[Path]:
    return sorted(WORKFLOWS.glob("*.yml"))


def unpinned(text: str) -> list[str]:
    """Every `uses:` that is not a full commit with a version comment, except a
    same-repository workflow call (checked by test_the_caller_...)."""
    bad = []
    for line in text.splitlines():
        m = re.match(r"\s*(?:-\s+)?uses:\s+(\S+)", line)
        if not m or m.group(1).startswith("./"):
            continue
        if not PIN.fullmatch(m.group(1)) or not COMMENT_PIN.search(line):
            bad.append(line.strip())
    return bad


def test_every_action_in_every_workflow_is_pinned_with_a_version_comment() -> None:
    files = all_workflows()
    assert CALLEE in files and CALLER in files, "the guard must see both files"
    total = 0
    for path in files:
        text = path.read_text(encoding="utf-8")
        total += len(re.findall(r"^\s*(?:-\s+)?uses:", text, flags=re.M))
        assert unpinned(text) == [], path.name
    assert total > 10


def test_the_pin_guard_bites() -> None:
    assert unpinned("      - uses: actions/checkout@main\n")
    assert unpinned("      - uses: actions/checkout@v4 # v4\n")
    assert unpinned(f"      - uses: actions/checkout@{'a' * 40}\n")  # no version
    assert unpinned(f"      - uses: actions/checkout@{'a' * 39}\n")
    assert not unpinned(f"      - uses: actions/checkout@{'a' * 40} # v7.0.1\n")
    assert not unpinned("    uses: ./.github/workflows/deploy-worker.yml\n")


def test_the_callee_pins_are_the_ones_deploy_test_already_used() -> None:
    callee = {s["uses"] for s in callee_steps() if "uses" in s}
    caller = {
        s["uses"]
        for job in load(CALLER)["jobs"].values()
        for s in job.get("steps", [])
        if "uses" in s
    }
    assert callee, "no action found; the comparison would be vacuous"
    assert callee <= caller, sorted(callee - caller)


def test_the_callee_has_one_job_with_least_privilege() -> None:
    data = load(CALLEE)
    assert data["permissions"] == {"contents": "read"}
    assert list(data["jobs"]) == ["validate", "deploy"]
    job = data["jobs"]["deploy"]
    # id-token only on the one job that fetches the credentials
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    assert any(s.get("id") == "cf_doppler" for s in job["steps"])
    assert job["if"] == "github.ref == 'refs/heads/main'"  # refuse any other ref
    assert job["environment"] == "${{ inputs.environment }}"  # the caller's gate
    assert "env" not in job  # no job-level env: the token is never job-wide
    assert "continue-on-error" not in CALLEE.read_text(encoding="utf-8")
    # the validate job: no environment, no id-token, nothing but a read-only token
    check = data["jobs"]["validate"]
    assert check["permissions"] == {"contents": "read"}
    assert "environment" not in check and "env" not in check
    assert check["if"] == "github.ref == 'refs/heads/main'"
    assert not any(s.get("id") == "cf_doppler" for s in check["steps"])
    assert load(CALLEE)["jobs"]["validate"]["steps"][0]["with"]["egress-policy"] == (
        "block"
    )


def test_one_deploy_at_a_time_per_trusted_environment() -> None:
    # Finding 2 of review round 2: the group is the environment (the job's own
    # environment input), never the caller-supplied worker_name, so two runs of one
    # environment serialize their snapshot, upload and restore of kit/v1.
    job = load(CALLEE)["jobs"]["deploy"]
    assert job["concurrency"] == {
        "group": "deploy-worker-env-${{ inputs.environment }}",
        "cancel-in-progress": False,
    }
    assert "worker_name" not in job["concurrency"]["group"]


def test_the_callee_reads_no_github_secret_and_takes_none() -> None:
    # comments aside: they may talk about Worker secrets
    text = "\n".join(
        ln
        for ln in CALLEE.read_text(encoding="utf-8").splitlines()
        if not ln.lstrip().startswith("#")
    )
    assert "secrets." not in text  # the Doppler output is `steps.<id>.outputs.secrets)`
    # require-token, read-live-version, migrate, deploy and rollback (issue #768)
    assert text.count("outputs.secrets") == 10, (
        "the ten token mappings include optional Pages publishing"
    )
    assert "secrets:" not in text
    assert "inherit" not in text
    spec = call_spec()
    assert "secrets" not in spec and "outputs" not in spec
    for name in spec["inputs"]:
        assert not re.search(r"token|secret|key|password", name), name
    # the one credential is the masked Doppler output, mapped into exactly the
    # steps that need it, never into GITHUB_ENV
    assert "GITHUB_ENV" not in text
    # GITHUB_OUTPUT is used once, by the validate job, for the engine commit
    assert text.count("GITHUB_OUTPUT") == 1
    deploy_text = yaml.safe_dump(load(CALLEE)["jobs"]["deploy"])
    assert "GITHUB_OUTPUT" not in deploy_text
    carriers = [
        s["name"] for s in callee_steps() if "CLOUDFLARE_API_TOKEN" in s.get("env", {})
    ]
    assert carriers == [
        "Require the Cloudflare token",
        "Read the live Worker version and deployment owners",
        "Confirm first deployment has no Worker",
        "Apply D1 migrations",
        "Apply leads D1 migrations",
        "Upload the gated kit page",
        "Deploy the Worker",
        "Publish the site to Pages",
        "Roll back the Worker after a failed probe",
        "Restore the gated kit page after a failed deploy",
    ]


def test_no_input_reaches_a_run_block_unquoted_through_the_expression_syntax() -> None:
    # Expression injection: nothing from ${{ }} may sit inside a run: script.
    runs = [str(s["run"]) for s in callee_steps() if "run" in s]
    assert len(runs) >= 8
    for run in runs:
        assert "${{" not in run, run[:80]


def test_the_credential_steps_come_after_every_install_and_check() -> None:
    names = [s.get("name") for s in callee_steps()]
    fetch = names.index("Fetch Cloudflare credentials from Doppler")
    for before in (
        "Check configuration",
        "Verify the build manifest",
        "Install Worker dependencies",
        "Check the page-view write budget",
        "Check the click write budget",
        "Write deploy config",
    ):
        assert names.index(before) < fetch, before
    fetch_step = step("Fetch Cloudflare credentials from Doppler")
    assert fetch_step["with"]["export"] == "outputs"
    assert fetch_step["with"]["names"] == "CLOUDFLARE_KEY_VALUE"
    assert fetch_step["with"]["required"] == "true"
    assert "token" not in fetch_step["with"]


def test_no_literal_placeholder_id_is_in_either_workflow() -> None:
    # Placeholders live only in worker/wrangler.toml; the workflows may name them
    # in a refusal, never as a value passed on.
    for path in (CALLEE, CALLER):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("#") or "::error::" in line:
                continue
            assert "00000000-0000-0000-0000-000000000000" not in line.replace(
                '!= "00000000-0000-0000-0000-000000000000"', ""
            ), (path.name, line)


# ---- no local call until the follow-up -------------------------------------------


def test_no_workflow_calls_a_reusable_workflow_by_a_local_path_yet() -> None:
    # `uses: ./...` fails zizmor 1.30.1 and `uses: $/...` fails actionlint
    # 1.7.12 (CI pins). The call is added in a follow-up as a commit-pinned
    # `uses: ChiefGyk3D/Reach-Around/.github/workflows/deploy-worker.yml@<sha>`.
    files = all_workflows()
    assert CALLER in files
    for path in files:
        for line in path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*uses:\s+(\S+)", line)
            if m:
                assert not m.group(1).startswith(("./", "$/")), (path.name, line)


def test_the_test_worker_name_is_the_one_in_wrangler_toml() -> None:
    # What deploy-test.yml will pass as worker_name once it calls the workflow.
    name = tomllib.loads((ROOT / "worker" / "wrangler.toml").read_text())["name"]
    assert name == "reach-around-clicks"


def test_the_inline_and_reusable_write_steps_have_the_same_script() -> None:
    inline = step("Write deploy config", CALLER)["run"]
    reusable = step("Write deploy config")["run"]
    # the reusable step only adds SITES, the route pattern and the kill switches
    for line in inline.splitlines():
        if "DESTINATION_KINDS" in line or "destination_kinds" in line:
            assert line in reusable.splitlines(), line


def test_the_docs_state_the_gating_and_kit_caveats_plainly() -> None:
    text = " ".join((ROOT / "docs" / "deploy.md").read_text(encoding="utf-8").split())
    for needle in (
        "must not run this from a `pull_request_target`",
        "CALLER's ref",
        "UNVERIFIED",
        "deployment branches limited to `main` and a required reviewer",
        ":environment:<exact environment>",
        "job_workflow_ref",
        "one identity per tier",
        "pass `kit_kill: true` on every call",
        "a fork keeps and calls its own copy",
        "cannot prove the environment exists",
    ):
        assert needle in text, needle


# ---- the deploy job keeps its hardening (reviewer reproduction: a sed on any of
# these used to leave every test green) ----------------------------------------


def test_the_deploy_job_keeps_its_hardening() -> None:
    jobs = load(CALLEE)["jobs"]
    for name in ("validate", "deploy"):
        first = jobs[name]["steps"][0]
        assert first["uses"].startswith("step-security/harden-runner@"), name
        assert first["with"]["egress-policy"] == "block", name
        hosts = str(first["with"]["allowed-endpoints"]).split()
        # The caller's own site host, for the post-deploy probe, is the one
        # expression allowed in the list (issue #768).
        probe_host = "${{inputs.site_host}}:443" if name == "deploy" else None
        assert hosts and all(
            re.fullmatch(r"[a-z0-9.-]+:443", h) or h == probe_host for h in hosts
        ), name
    install = step("Install Worker dependencies")
    assert install["run"].strip() == "npm ci --ignore-scripts"
    checkouts = [
        s
        for job in jobs.values()
        for s in job["steps"]
        if str(s.get("uses", "")).startswith("actions/checkout@")
    ]
    assert checkouts, "no checkout found; the rule would be vacuous"
    for checkout in checkouts:
        assert checkout["with"]["persist-credentials"] is False


# ---- the second locks of the write step, reached with no check in front --------

PV = {
    "PAGE_VIEWS": "true",
    "PAGE_IDS": '["home"]',
    "ZONE_NAME": "example.test",
    "VIEW_LIMITER_NAMESPACE_ID": "3002",
}
MINT = {"BEACON_MODE": "observe", "MINT_LIMITER_NAMESPACE_ID": "3003"}


@pytest.mark.parametrize(
    ("extra", "needle"),
    [
        ({**PV, "VIEW_LIMITER_NAMESPACE_ID": "03002"}, "VIEW_LIMITER_NAMESPACE_ID"),
        ({**PV, "VIEW_LIMITER_NAMESPACE_ID": "01002"}, "VIEW_LIMITER_NAMESPACE_ID"),
        ({**PV, "VIEW_LIMITER_NAMESPACE_ID": "3001"}, "VIEW_LIMITER_NAMESPACE_ID"),
        (MINT | {"MINT_LIMITER_NAMESPACE_ID": "03003"}, "MINT_LIMITER_NAMESPACE_ID"),
        (MINT | {"MINT_LIMITER_NAMESPACE_ID": "01004"}, "MINT_LIMITER_NAMESPACE_ID"),
        (MINT | {"MINT_LIMITER_NAMESPACE_ID": "3001"}, "MINT_LIMITER_NAMESPACE_ID"),
        (
            {**PV, **MINT, "MINT_LIMITER_NAMESPACE_ID": "3002"},
            "MINT_LIMITER_NAMESPACE_ID",
        ),
        ({"ZONE_NAME": "ample.test"}, "ZONE_NAME"),
        ({"ZONE_NAME": "evil-example.test"}, "ZONE_NAME"),
    ],
)
def test_the_write_step_refuses_these_on_its_own(
    tmp_path: Path, extra: dict[str, str], needle: str
) -> None:
    done = render(tmp_path, {**STAGING_ENV, **extra})
    assert done.returncode != 0
    assert needle in done.stdout


def test_the_write_step_second_locks_are_not_vacuous(tmp_path: Path) -> None:
    done = render(tmp_path, {**STAGING_ENV, **PV, **MINT})
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize(
    "sites",
    [
        '{"links":{"hosts":{"k":"staging.example.test"}}}',
        '{"links":{"hosts":"staging.example.test"}}',
        '{"links":{"hosts":[["staging.example.test"]]}}',
    ],
)
def test_sites_hosts_must_be_an_array_of_the_site_host(sites: str) -> None:
    done = _check({"SITES": sites})
    assert done.returncode != 0
    assert "SITE_HOST" in done.stdout
    ok = '{"links":{"hosts":["staging.example.test"]}}'
    assert _check({"SITES": ok}).returncode == 0


def test_the_docs_say_how_concurrency_really_behaves() -> None:
    text = " ".join((ROOT / "docs" / "deploy.md").read_text(encoding="utf-8").split())
    assert "at most one pending run per group" in text
    assert "cancels an older pending one" in text
    assert "serialize their own calls" in text
    forks = " ".join(
        (ROOT / "docs" / "instance-repos.md").read_text(encoding="utf-8").split()
    )
    assert "calls its own copy of `deploy-worker.yml`" in forks


# ---- the docs example matches the instance template it is written for ----------

TEMPLATE = ROOT / "examples" / "instance-repo" / ".github" / "workflows" / "deploy.yml"


def _docs_example_with() -> dict[str, Any]:
    text = (ROOT / "docs" / "deploy.md").read_text(encoding="utf-8")
    section = text[text.index("## Deploying the Worker from an instance repo") :]
    block = section[section.index("```yaml\n") + 8 :]
    block = block[: block.index("```")]
    data = yaml.safe_load(block)
    with_: dict[str, Any] = data["worker"]["with"]
    return with_


def _template_uploads() -> dict[str, str]:
    """upload-artifact name -> path, for every upload step of the template."""
    jobs: dict[str, Any] = load(TEMPLATE)["jobs"]
    return {
        str(s["with"]["name"]): str(s["with"]["path"])
        for job in jobs.values()
        # a job that calls a reusable workflow has no steps
        for s in job.get("steps", [])
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    }


def test_the_docs_example_uses_the_names_the_template_uploads() -> None:
    example = _docs_example_with()
    uploads = _template_uploads()
    assert uploads, "no upload step found in the template; the check would be vacuous"
    # the artifacts exist in the template ...
    assert example["site_artifact"] in uploads
    assert example["manifest_artifact"] in uploads
    # ... and the manifest file is the one the template uploads into it
    assert uploads[example["manifest_artifact"]].endswith(
        "/" + example["manifest_file"]
    )
    # the example only names inputs the workflow has
    assert set(example) <= set(call_spec()["inputs"])


def test_the_docs_say_the_template_calls_the_reusable_deploy() -> None:
    text = " ".join((ROOT / "docs" / "deploy.md").read_text(encoding="utf-8").split())
    assert "The instance template calls it" in text
    assert "#694" in text
    # the old "not migrated yet" wording is gone
    assert "does NOT get the OIDC-only reusable deploy" not in text
    assert "does not call it yet" not in text
    # and the template really does call it, twice, pinned
    calls = [
        job
        for job in load(TEMPLATE)["jobs"].values()
        if str(job.get("uses", "")).startswith(
            "ChiefGyk3D/Reach-Around/.github/workflows/deploy-worker.yml@"
        )
    ]
    assert len(calls) == 2


# ---- the gated media kit (issue #987) ----------------------------------------------
# A caller that has a gated kit passes the artifact name and four ids. The workflow
# binds the KIT namespace and the three kit limiters, uploads kit.html to kit/v1
# (as docs/examples/deploy-private.sh does) and refuses a half-supplied kit.

KIT_ENV = {
    "LIVE_TWITCH_HANDLE": "",
    "LIVE_KICK_HANDLE": "",
    "LIVE_KV_ID": "",
    "PUB_KV_ID": "d" * 32,
    "PUB_KV_INPUT": "",
    "STAGING_LIVE_KV_ID": "",
    "PRODUCTION_LIVE_KV_ID": "",
    "ENVIRONMENT": "staging",
    "DOPPLER_CONFIG": "dev",
    "CLOUDFLARE_ACCOUNT_ID": "b" * 32,
    "TRUSTED_ACCOUNT_ID": "b" * 32,
    "WORKER_NAME": CHECK_BASE["WORKER_NAME"],
    "STAGING_WORKER_NAME": CHECK_BASE["WORKER_NAME"],
    "PRODUCTION_WORKER_NAME": "worker-production",
    "STAGING_KIT_KV_ID": "abcdef0123456789abcdef0123456789",
    "PRODUCTION_KIT_KV_ID": "c" * 32,
    "KIT_ARTIFACT": "gated-out",
    "KIT_KV_ID": "abcdef0123456789abcdef0123456789",
    # the environment variable the caller's id is compared with (review round 1)
    "KIT_KV_NAMESPACE_ID": "abcdef0123456789abcdef0123456789",
    "GATE_LIMITER_NAMESPACE_ID": "4001",
    "KIT_VIEW_LIMITER_NAMESPACE_ID": "4002",
    "GATE_CHECK_LIMITER_NAMESPACE_ID": "4003",
}
KIT_INPUTS = {
    "kit_artifact": "KIT_ARTIFACT",
    "kit_kv_id": "KIT_KV_ID",
    "gate_limiter_namespace_id": "GATE_LIMITER_NAMESPACE_ID",
    "kit_view_limiter_namespace_id": "KIT_VIEW_LIMITER_NAMESPACE_ID",
    "gate_check_limiter_namespace_id": "GATE_CHECK_LIMITER_NAMESPACE_ID",
}


def _toml(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
    return data


def test_the_kit_inputs_are_optional_strings_with_empty_defaults() -> None:
    inputs = call_spec()["inputs"]
    for name in KIT_INPUTS:
        assert name in inputs, name
        assert inputs[name]["type"] == "string", name
        assert inputs[name]["default"] == "", name


def test_the_kit_inputs_reach_the_write_and_check_steps_through_env() -> None:
    for name in ("Write deploy config", "Check configuration"):
        env = step(name)["env"]
        for input_name, env_name in KIT_INPUTS.items():
            assert env[env_name] == "${{ inputs." + input_name + " }}", (name, env_name)


def test_the_kit_bindings_are_written_with_the_documented_limits(
    tmp_path: Path,
) -> None:
    done = render(tmp_path, {**STAGING_ENV, **KIT_ENV})
    assert done.returncode == 0, done.stdout + done.stderr
    data = _toml(tmp_path / "wrangler.deploy.toml")
    kv = {ns["binding"]: ns["id"] for ns in data.get("kv_namespaces", [])}
    assert kv["KIT"] == KIT_ENV["KIT_KV_ID"]
    limits = {
        r["name"]: (r["namespace_id"], r["simple"]["limit"], r["simple"]["period"])
        for r in data.get("ratelimits", [])
    }
    # the limits documented for each kit limiter (worker/wrangler.toml, docs/kit.md)
    assert limits["GATE_LIMITER"] == ("4001", 1, 60)
    assert limits["KIT_VIEW_LIMITER"] == ("4002", 4, 60)
    assert limits["GATE_CHECK_LIMITER"] == ("4003", 20, 60)


def test_no_kit_binding_is_written_without_a_supplied_kit(tmp_path: Path) -> None:
    done = render(tmp_path, STAGING_ENV)
    assert done.returncode == 0, done.stdout + done.stderr
    data = _toml(tmp_path / "wrangler.deploy.toml")
    assert "KIT" not in {ns["binding"] for ns in data.get("kv_namespaces", [])}
    names = {r["name"] for r in data.get("ratelimits", [])}
    assert not names & {"GATE_LIMITER", "KIT_VIEW_LIMITER", "GATE_CHECK_LIMITER"}


KIT_REFUSALS = [
    ({"KIT_KV_ID": ""}, "KIT_KV_ID"),
    ({"KIT_KV_ID": "0" * 32}, "placeholder"),
    ({"KIT_KV_ID": "ABCDEF0123456789abcdef0123456789"}, "KIT_KV_ID"),
    ({"GATE_LIMITER_NAMESPACE_ID": ""}, "GATE_LIMITER_NAMESPACE_ID"),
    ({"GATE_LIMITER_NAMESPACE_ID": "1004"}, "placeholder"),
    ({"KIT_VIEW_LIMITER_NAMESPACE_ID": "1007"}, "placeholder"),
    ({"GATE_CHECK_LIMITER_NAMESPACE_ID": "1005"}, "placeholder"),
    ({"GATE_LIMITER_NAMESPACE_ID": "3001"}, "must differ"),  # RATELIMIT_NAMESPACE_ID
    ({"KIT_VIEW_LIMITER_NAMESPACE_ID": "4001"}, "must differ"),
    ({"GATE_CHECK_LIMITER_NAMESPACE_ID": "04003"}, "GATE_CHECK_LIMITER_NAMESPACE_ID"),
    ({"KIT_ARTIFACT": "../x"}, "kit_artifact"),
]


@pytest.mark.parametrize(("extra", "needle"), KIT_REFUSALS)
def test_a_bad_kit_is_refused_by_the_check_step(
    extra: dict[str, str], needle: str
) -> None:
    done = _check({**KIT_ENV, **extra})
    assert done.returncode != 0, extra
    assert needle in done.stdout, done.stdout


@pytest.mark.parametrize(("extra", "needle"), KIT_REFUSALS)
def test_a_bad_kit_is_refused_by_the_write_step_on_its_own(
    tmp_path: Path, extra: dict[str, str], needle: str
) -> None:
    done = render(tmp_path, {**STAGING_ENV, **KIT_ENV, **extra})
    assert done.returncode != 0, extra
    assert needle in done.stdout, done.stdout


def test_kit_ids_without_a_kit_artifact_are_refused(tmp_path: Path) -> None:
    # a half-set kit must not deploy silently with no page and no bindings
    no_artifact = {**KIT_ENV, "KIT_ARTIFACT": ""}
    assert _check(no_artifact).returncode != 0
    assert "kit_artifact" in _check(no_artifact).stdout
    done = render(tmp_path, {**STAGING_ENV, **no_artifact})
    assert done.returncode != 0
    assert "kit_artifact" in done.stdout


def test_a_good_kit_passes_the_check_step() -> None:
    assert _check(KIT_ENV).returncode == 0


def test_the_kit_page_is_downloaded_and_must_hold_only_kit_html() -> None:
    download = step("Download the gated kit")
    assert download["if"] == "${{ inputs.kit_artifact != '' }}"
    assert download["with"]["name"] == "${{ inputs.kit_artifact }}"
    verify = step("Verify the gated kit")
    assert verify["if"] == "${{ inputs.kit_artifact != '' }}"
    # only kit.html is uploaded (as deploy-private.sh does); the directory may hold
    # the build's other gated records, which are never sent
    assert "kit-in/kit.html" in verify["run"]
    assert "-L kit-in/kit.html" in verify["run"]  # refuses a symbolic link


def test_the_kit_upload_runs_after_the_migrations_and_before_the_worker_deploy() -> (
    None
):
    upload = step("Upload the gated kit page")
    # review round 1: a quiet deploy uploads the page only with kit_kill
    assert upload["if"] == (
        "${{ inputs.kit_artifact != '' && (!inputs.quiet || inputs.kit_kill) }}"
    )
    assert upload["id"] == "kit_upload"
    assert "kv key put --binding KIT kit/v1" in upload["run"]
    assert "--remote" in upload["run"]
    assert "--config wrangler.deploy.toml" in upload["run"]
    # the one token is the masked Doppler output, and only this step's env carries it
    assert "CLOUDFLARE_API_TOKEN" in upload["env"]
    assert "fromJSON(steps.cf_doppler.outputs.secrets).CLOUDFLARE_KEY_VALUE" in str(
        upload["env"]
    )
    names = [s.get("name") for s in callee_steps()]
    assert (
        names.index("Apply D1 migrations")
        < names.index("Upload the gated kit page")
        < names.index("Deploy the Worker")
    )


# ---- review round 1 (issue #987): the namespace, the atomic kit and the quiet deploy -
# The upload and restore steps are run for real, through bash, with a stub `npx` on
# PATH that stands in for `wrangler` (no network, no Cloudflare call). The stub keeps
# kit/v1 in one file and logs argv only; the page and the token must never reach it.

UPLOAD = "Upload the gated kit page"
RESTORE = "Restore the gated kit page after a failed deploy"
SKIP = "Skip the gated kit upload (quiet deploy without kit_kill)"

_IF_TOKEN = re.compile(
    r"\s*('[^']*'|\(|\)|!=|==|&&|\|\||!|[A-Za-z_][A-Za-z0-9_.]*\(\)|[A-Za-z_][A-Za-z0-9_.]*)"
)


def _gh_if(
    expr: str,
    *,
    quiet: bool = False,
    kit_kill: bool = False,
    kit: str = "",
    job_failed: bool = False,
    job_cancelled: bool = False,
    kit_outcome: str = "success",
) -> bool:
    """Evaluate the `if:` grammar of the kit steps: quoted strings, the inputs they
    use, success(), steps.kit_upload.outcome, !, ==, !=, &&, || and parentheses.
    Any other text fails the test. No eval: a small recursive-descent reader."""
    assert expr.startswith("${{") and expr.endswith("}}"), expr
    body = expr[3:-2].strip()
    tokens: list[str] = []
    pos = 0
    while pos < len(body):
        match = _IF_TOKEN.match(body, pos)
        assert match is not None, f"unreadable if expression: {expr!r}"
        tokens.append(match.group(1))
        pos = match.end()
    names: dict[str, object] = {
        "inputs.quiet": quiet,
        "inputs.kit_kill": kit_kill,
        "inputs.kit_artifact": kit,
        "success()": not (job_failed or job_cancelled),
        "failure()": job_failed,
        "cancelled()": job_cancelled,
        "steps.kit_upload.outcome": kit_outcome,
    }
    index = 0

    def take() -> str:
        nonlocal index
        assert index < len(tokens), f"unfinished if expression: {expr!r}"
        index += 1
        return tokens[index - 1]

    def peek() -> str | None:
        return tokens[index] if index < len(tokens) else None

    def primary() -> object:
        item = take()
        if item == "(":
            value = disjunction()
            assert take() == ")", expr
            return value
        if item.startswith("'"):
            return item[1:-1]
        assert item in names, f"unknown name in if expression: {item!r}"
        return names[item]

    def unary() -> object:
        if peek() == "!":
            take()
            return not unary()
        return primary()

    def comparison() -> object:
        left = unary()
        if peek() in ("!=", "=="):
            op = take()
            right = unary()
            return (left != right) if op == "!=" else (left == right)
        return left

    def conjunction() -> object:
        value = comparison()
        while peek() == "&&":
            take()
            right = comparison()
            value = bool(value) and bool(right)
        return value

    def disjunction() -> object:
        value = conjunction()
        while peek() == "||":
            take()
            right = conjunction()
            value = bool(value) or bool(right)
        return value

    result = disjunction()
    assert index == len(tokens), f"trailing text in if expression: {expr!r}"
    return bool(result)


def test_the_if_reader_reads_the_kit_conditions_and_bites() -> None:
    upload_if = step(UPLOAD)["if"]
    assert _gh_if(upload_if, kit="gated-out") is True
    assert _gh_if(upload_if, kit="") is False
    assert _gh_if(upload_if, kit="gated-out", quiet=True) is False
    assert _gh_if(upload_if, kit="gated-out", quiet=True, kit_kill=True) is True
    assert _gh_if(step(RESTORE)["if"], job_failed=True) is True
    assert _gh_if(step(RESTORE)["if"]) is False
    assert (
        _gh_if(
            "${{ !success() && steps.kit_upload.outcome != 'skipped' }}",
            job_failed=True,
            kit_outcome="skipped",
        )
        is False
    )


@pytest.mark.parametrize("kit", ["", "gated-out"])
@pytest.mark.parametrize("quiet", [False, True])
@pytest.mark.parametrize("kit_kill", [False, True])
def test_the_upload_on_a_quiet_deploy_needs_kit_kill_and_a_skip_is_named(
    kit: str, quiet: bool, kit_kill: bool
) -> None:
    upload = _gh_if(step(UPLOAD)["if"], quiet=quiet, kit_kill=kit_kill, kit=kit)
    assert upload is (kit != "" and (not quiet or kit_kill))
    skip = _gh_if(step(SKIP)["if"], quiet=quiet, kit_kill=kit_kill, kit=kit)
    assert skip is (kit != "" and quiet and not kit_kill)
    assert not (upload and skip), "exactly one of the upload and the skip runs"


@pytest.mark.parametrize("value", ["", "ffff0123456789abcdef0123456789ff", None])
def test_the_kit_namespace_must_be_the_environment_variable_and_is_not_printed(
    tmp_path: Path, value: str | None
) -> None:
    env = {k: v for k, v in KIT_ENV.items() if k != "KIT_KV_NAMESPACE_ID"}
    if value is not None:
        env["KIT_KV_NAMESPACE_ID"] = value
    done = _check(env)
    assert done.returncode != 0
    assert "KIT_KV_NAMESPACE_ID" in done.stdout
    write = render(tmp_path, {**STAGING_ENV, **env})
    assert write.returncode != 0
    assert "KIT_KV_NAMESPACE_ID" in write.stdout
    for text in (done.stdout + done.stderr, write.stdout + write.stderr):
        assert KIT_ENV["KIT_KV_ID"] not in text
        if value:
            assert value not in text


def test_the_namespace_variable_is_read_in_the_deploy_job_environment() -> None:
    assert load(CALLEE)["jobs"]["deploy"]["environment"] == "${{ inputs.environment }}"
    for name in ("Check configuration", "Write deploy config"):
        env = step(name)["env"]
        assert env["KIT_KV_NAMESPACE_ID"] == "${{ vars.KIT_KV_NAMESPACE_ID }}", name


def test_the_upload_snapshots_the_previous_page_before_it_replaces_it() -> None:
    run = step(UPLOAD)["run"]
    # the state is written only after the snapshot is read, and the snapshot goes
    # to a file (never to the log): the order is the guard
    assert run.index("kv key get") < run.index("kv key put")
    assert 'echo present > "$state"' in run
    assert 'echo absent > "$state"' in run
    assert '> "$RUNNER_TEMP/kit-previous.html"' in run
    assert "${{" not in run


def test_the_restore_puts_back_the_snapshot_or_deletes_a_new_key() -> None:
    restore = step(RESTORE)
    assert _gh_if(restore["if"], job_failed=True, kit_outcome="success") is True
    assert _gh_if(restore["if"], kit_outcome="success") is False
    assert _gh_if(restore["if"], job_failed=True, kit_outcome="skipped") is False
    run = restore["run"]
    assert "present)" in run and "absent)" in run
    assert (
        'kv key put --binding KIT kit/v1 --path "$RUNNER_TEMP/kit-previous.html"' in run
    )
    assert "kv key delete kit/v1 --binding KIT" in run
    # the restore is the last step of the job, after the rollback
    names = [s.get("name") for s in callee_steps()]
    assert names[-1] == RESTORE
    assert names.index("Roll back the Worker after a failed probe") < names.index(
        RESTORE
    )


@pytest.mark.parametrize(
    ("failed", "cancelled", "outcome", "expected"),
    [
        (True, False, "success", True),  # a later step failed after the upload
        (True, False, "failure", True),  # the upload itself failed part way
        (False, True, "cancelled", True),  # cancelled during or after the upload
        (False, True, "success", True),  # cancelled after the upload finished
        (False, False, "success", False),  # a good deploy keeps the new page
        (True, False, "", False),  # the upload never ran: nothing to restore
        (False, True, "", False),  # cancelled before the upload ran
        (True, False, "skipped", False),  # the upload was skipped (quiet, no kit)
    ],
)
def test_the_restore_runs_on_failure_or_cancel_only_once_the_upload_ran(
    failed: bool, cancelled: bool, outcome: str, expected: bool
) -> None:
    restore = step(RESTORE)["if"]
    got = _gh_if(
        restore, job_failed=failed, job_cancelled=cancelled, kit_outcome=outcome
    )
    assert got is expected


def test_the_restore_names_cancellation_explicitly_and_not_success() -> None:
    # Finding 2: `!success()` also skips a cancelled run; the condition says cancelled()
    condition = step(RESTORE)["if"]
    assert "failure()" in condition and "cancelled()" in condition
    assert "success()" not in condition
    assert "steps.kit_upload.outcome == 'success'" in condition
    assert "steps.kit_upload.outcome == 'cancelled'" in condition


# ---- review (Copilot, PR #1013): every ACTIVE limiter is distinct from the kit's ----
# With a kit, the namespace check covers the click limiter, the kit's three limiters
# and every other limiter the deploy writes: the page-view limiter when page views
# are on, the beacon mint limiter when BEACON_MODE is observe.

ACTIVE_CLASHES = [
    (
        {**KIT_ENV, **PV, "VIEW_LIMITER_NAMESPACE_ID": "4001"},
        "VIEW_LIMITER_NAMESPACE_ID",
    ),
    (
        {**KIT_ENV, **PV, "VIEW_LIMITER_NAMESPACE_ID": "4003"},
        "VIEW_LIMITER_NAMESPACE_ID",
    ),
    (
        {**KIT_ENV, **MINT, "MINT_LIMITER_NAMESPACE_ID": "4002"},
        "MINT_LIMITER_NAMESPACE_ID",
    ),
    (
        {**KIT_ENV, **MINT, "MINT_LIMITER_NAMESPACE_ID": "4001"},
        "MINT_LIMITER_NAMESPACE_ID",
    ),
]


@pytest.mark.parametrize(("extra", "needle"), ACTIVE_CLASHES)
def test_an_active_limiter_may_not_share_a_namespace_with_a_kit_limiter(
    tmp_path: Path, extra: dict[str, str], needle: str
) -> None:
    done = _check(extra)
    assert done.returncode != 0, extra
    assert needle in done.stdout and "must differ" in done.stdout, done.stdout
    write = render(tmp_path, {**STAGING_ENV, **extra})
    assert write.returncode != 0, extra
    assert needle in write.stdout and "must differ" in write.stdout, write.stdout


def test_an_inactive_limiter_is_not_compared_with_the_kit() -> None:
    # page views and beacon off: neither limiter is written, so neither id is compared
    no_view = {**KIT_ENV, "VIEW_LIMITER_NAMESPACE_ID": "4001"}
    assert _check(no_view).returncode == 0
    assert _check({**KIT_ENV, "MINT_LIMITER_NAMESPACE_ID": "4001"}).returncode == 0


def test_active_limiters_with_their_own_namespaces_pass(tmp_path: Path) -> None:
    extra = {
        **KIT_ENV,
        **PV,
        **MINT,
        "VIEW_LIMITER_NAMESPACE_ID": "5001",
        "MINT_LIMITER_NAMESPACE_ID": "5002",
    }
    assert _check(extra).returncode == 0
    assert render(tmp_path, {**STAGING_ENV, **extra}).returncode == 0


@pytest.mark.parametrize("path", [CALLER, CALLEE], ids=["inline", "reusable"])
@pytest.mark.parametrize(
    "analytics_id",
    ["aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"],
)
@pytest.mark.parametrize("step_name", ["Check configuration", "Write deploy config"])
def test_leads_database_cannot_equal_analytics(
    tmp_path: Path, path: Path, analytics_id: str, step_name: str
) -> None:
    env = {
        **CHECK_BASE,
        **TEST_ENV,
        "D1_DATABASE_ID": analytics_id,
        "LEADS_DATABASE_ID": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    }
    if step_name == "Write deploy config":
        done = render(tmp_path, env, path)
    else:
        done = subprocess.run(  # noqa: S603 - fixed argv and sample values
            ["/bin/bash", "-c", step(step_name, path)["run"]],
            env={"PATH": "/usr/bin:/bin", **env},
            capture_output=True,
            text=True,
            check=False,
        )
    assert done.returncode != 0
    assert "::error::LEADS_DATABASE_ID must differ from D1_DATABASE_ID" in done.stdout
    assert "D1_DATABASE_ID" in step(step_name, path)["env"]


@pytest.mark.parametrize("path", [CALLER, CALLEE], ids=["inline", "reusable"])
def test_leads_database_binding_is_optional_and_separate(
    tmp_path: Path, path: Path
) -> None:
    leads_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    done = render(tmp_path, {**TEST_ENV, "LEADS_DATABASE_ID": leads_id}, path)
    assert done.returncode == 0, done.stdout + done.stderr
    data = tomllib.loads((tmp_path / "wrangler.deploy.toml").read_text("utf-8"))
    databases = {db["binding"]: db for db in data["d1_databases"]}
    assert databases["LEADS_DB"] == {
        "binding": "LEADS_DB",
        "database_name": "reach-around-leads",
        "database_id": leads_id,
        "migrations_dir": "leads-migrations",
    }
    assert databases["DB"]["database_id"] == TEST_ENV["D1_DATABASE_ID"]


@pytest.mark.parametrize("path", [CALLER, CALLEE], ids=["inline", "reusable"])
@pytest.mark.parametrize(
    "bad",
    [
        "invalid",
        "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
        "00000000-0000-0000-0000-000000000000",
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\nextra",
    ],
)
def test_bad_leads_database_id_is_refused(tmp_path: Path, path: Path, bad: str) -> None:
    done = render(tmp_path, {**TEST_ENV, "LEADS_DATABASE_ID": bad}, path)
    assert done.returncode != 0
    assert bad not in done.stdout + done.stderr


@pytest.mark.parametrize("path", [CALLER, CALLEE], ids=["inline", "reusable"])
def test_leads_migrations_are_separate_and_conditional(path: Path) -> None:
    analytics = step("Apply D1 migrations", path)
    leads = step("Apply leads D1 migrations", path)
    assert "migrations apply DB --remote" in analytics["run"]
    assert "LEADS_DB" not in analytics["run"]
    assert "migrations apply LEADS_DB --remote" in leads["run"]
    assert "leads" in leads["if"].lower()
    if path == CALLEE:
        assert "!inputs.quiet" in leads["if"]
    else:
        assert leads["if"]


@pytest.mark.parametrize("path", [CALLER, CALLEE])
@pytest.mark.parametrize("value", ["", "none", "turnstile"])
def test_bot_check_render(tmp_path: Path, path: Path, value: str) -> None:
    done = render(tmp_path, {**TEST_ENV, "BEACON_BOT_CHECK": value}, path)
    assert done.returncode == 0, done.stdout + done.stderr
    variables = tomllib.loads((tmp_path / "wrangler.deploy.toml").read_text())["vars"]
    assert variables.get("BEACON_BOT_CHECK") == (
        "turnstile" if value == "turnstile" else None
    )


def test_bot_check_workflow_inputs_and_validation() -> None:
    assert call_spec()["inputs"]["beacon_bot_check"]["default"] == ""
    for path, expression in [
        (CALLER, "${{ vars.BEACON_BOT_CHECK }}"),
        (CALLEE, "${{ inputs.beacon_bot_check }}"),
    ]:
        for name in ["Check configuration", "Write deploy config"]:
            assert step(name, path)["env"]["BEACON_BOT_CHECK"] == expression
        script = step("Check configuration", path)["run"]
        for value, mode, expected in [
            ("none", "", 0),
            ("", "", 0),
            ("turnstile", "observe", 0),
            ("turnstile", "off", 1),
            ("turnstile", "", 1),
            ("Turnstile", "observe", 1),
            (" none", "observe", 1),
        ]:
            env = {
                **CHECK_BASE,
                "PAGES_PROJECT": "proj",
                "SITE_ARTIFACT": "site-out",
                "KIT_ARTIFACT": "",
                "BEACON_BOT_CHECK": value,
                "BEACON_MODE": mode,
                "MINT_LIMITER_NAMESPACE_ID": "3003",
            }
            result = subprocess.run(  # noqa: S603 - fixed argv and workflow script
                ["/bin/bash", "-c", script],
                env={"PATH": "/usr/bin:/bin", **env},
                capture_output=True,
                text=True,
                check=False,
            )
            assert (result.returncode == 0) == (expected == 0), (
                result.stdout + result.stderr
            )
            if expected:
                assert "::error::" in result.stdout


@pytest.mark.parametrize(
    "override",
    [
        {"ENVIRONMENT": ""},
        {"ENVIRONMENT": "production"},
        {"ENVIRONMENT": "preview"},
        {"STAGING_KIT_KV_ID": ""},
        {"STAGING_KIT_KV_ID": "e" * 32},
        {"PRODUCTION_KIT_KV_ID": "0" * 32},
        {"PRODUCTION_KIT_KV_ID": "bad"},
        {"PRODUCTION_KIT_KV_ID": ""},
        {"PUB_KV_ID": ""},
        {"PUB_KV_ID": "0" * 32},
        {"PUB_KV_ID": "bad"},
        {"PUB_KV_ID": KIT_ENV["KIT_KV_ID"]},
        {"PUB_KV_INPUT": KIT_ENV["KIT_KV_ID"]},
        {"PRODUCTION_KIT_KV_ID": KIT_ENV["KIT_KV_ID"]},
        {"LIVE_KV_ID": KIT_ENV["KIT_KV_ID"]},
        {"STAGING_LIVE_KV_ID": KIT_ENV["KIT_KV_ID"]},
        {"PRODUCTION_LIVE_KV_ID": KIT_ENV["KIT_KV_ID"]},
        {"WORKER_NAME": KIT_ENV["PRODUCTION_WORKER_NAME"]},
        {"STAGING_WORKER_NAME": ""},
        {"PRODUCTION_WORKER_NAME": KIT_ENV["WORKER_NAME"]},
        {"DOPPLER_CONFIG": "prd"},
        {"TRUSTED_ACCOUNT_ID": "a" * 32},
    ],
)
def test_kit_target_checked_before_credentials_and_in_render(
    tmp_path: Path, override: dict[str, str]
) -> None:
    env = {**STAGING_ENV, **KIT_ENV, **override}
    for result in (_check(env), render(tmp_path, env)):
        assert result.returncode != 0
        assert "::error::" in result.stdout
        assert KIT_ENV["KIT_KV_ID"] not in result.stdout + result.stderr


def test_kit_production_target(tmp_path: Path) -> None:
    env = {
        **STAGING_ENV,
        **KIT_ENV,
        "ENVIRONMENT": "production",
        "DOPPLER_CONFIG": "prd",
        "WORKER_NAME": KIT_ENV["PRODUCTION_WORKER_NAME"],
        "KIT_KV_ID": KIT_ENV["PRODUCTION_KIT_KV_ID"],
        "KIT_KV_NAMESPACE_ID": KIT_ENV["PRODUCTION_KIT_KV_ID"],
        "SITE_ARTIFACT": "site-out",
        "STAGING_PAGES_PROJECT": "links-stage",
        "PRODUCTION_PAGES_PROJECT": "links",
        "PAGES_PROJECT": "links",
    }
    assert _check({**env, "PAGES_PROJECT": "links-stage"}).returncode != 0
    assert _check(env).returncode == 0
    assert render(tmp_path, env).returncode == 0


@pytest.mark.parametrize(
    ("tier", "global_id", "allowed"),
    [("staging", "", True), ("test", "", False), ("production", "c" * 32, False)],
)
def test_kit_requires_environment_only_id(
    tier: str, global_id: str, allowed: bool
) -> None:
    pin = step("Check the engine pin")
    assert pin["env"]["GLOBAL_KIT_ID"] == "${{ vars.KIT_KV_NAMESPACE_ID }}"
    result = subprocess.run(  # noqa: S603 - local workflow, fixed inputs
        ["/bin/bash", "-c", pin["run"]],
        env={
            "PATH": "/usr/bin:/bin",
            "ENGINE_REPO": ENGINE,
            "ENGINE_REF": SHA,
            "ENVIRONMENT": tier,
            "GLOBAL_KIT_ID": global_id,
            "KIT_ARTIFACT": "gated",
        },
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) == allowed


def test_kit_target_sources_are_consistent_at_each_step() -> None:
    trusted = {
        name: "${{ vars." + name + " }}"
        for name in KIT_ENV
        if name.startswith(("STAGING_", "PRODUCTION_")) or name == "KIT_KV_NAMESPACE_ID"
    }
    trusted["PUB_KV_ID"] = "${{ vars.PUB_KV_ID }}"
    trusted["PUB_KV_INPUT"] = "${{ inputs.pub_kv_id }}"
    trusted["TRUSTED_ACCOUNT_ID"] = "${{ vars.CLOUDFLARE_ACCOUNT_ID }}"
    for name in (
        "ENVIRONMENT",
        "WORKER_NAME",
        "CLOUDFLARE_ACCOUNT_ID",
        "KIT_KV_ID",
        "LIVE_KV_ID",
        "DOPPLER_CONFIG",
    ):
        trusted[name] = "${{ inputs." + name.lower() + " }}"
    for label in (
        "Check configuration",
        "Write deploy config",
        UPLOAD,
        RESTORE,
        "Deploy the Worker",
    ):
        assert trusted.items() <= step(label)["env"].items()
    for job in load(CALLEE)["jobs"].values():
        for action in job["steps"]:
            run = action.get("run", "")
            assert "${{" not in run and "|| true" not in run
            assert "continue-on-error" not in action
            if "uses" in action:
                assert PIN.fullmatch(action["uses"])


def test_pages_publish_is_optional_and_inside_kit_recovery() -> None:
    spec = call_spec()["inputs"]["pages_project"]
    assert spec["type"] == "string" and spec["default"] == ""
    assert not spec.get("required", False)
    steps = callee_steps()
    names = [s.get("name") for s in steps]
    publish = step("Publish the site to Pages")
    assert names.index("Deploy the Worker") + 1 == names.index(publish["name"])
    assert names.index(publish["name"]) < names.index(RESTORE)
    assert publish["if"] == "${{ inputs.pages_project != '' }}"
    assert publish["env"]["PAGES_PROJECT"] == "${{ inputs.pages_project }}"
    assert (
        publish["env"]["CLOUDFLARE_API_TOKEN"]
        == step(UPLOAD)["env"]["CLOUDFLARE_API_TOKEN"]
    )
    assert not any("upload-artifact@" in s.get("uses", "") for s in steps)
    site = next(s for s in steps if s.get("with", {}).get("path") == "site-out")
    assert site["with"]["name"] == "${{ inputs.site_artifact }}"
    assert (
        site["if"] == "${{ inputs.page_views == 'true' || inputs.pages_project != '' }}"
    )


def test_pages_project_is_validated_before_credentials() -> None:
    env = {
        **KIT_ENV,
        "SITE_ARTIFACT": "site-out",
        "PAGES_PROJECT": "links-stage",
        "STAGING_PAGES_PROJECT": "links-stage",
        "PRODUCTION_PAGES_PROJECT": "links",
    }
    assert _check(env).returncode == 0
    for bad in ("links", "other", "-bad", "x" * 59, "a/b", "a\nb"):
        assert _check({**env, "PAGES_PROJECT": bad}).returncode != 0
    for bad in ("-bad", "x" * 59, "a/b", "a\nb", "Upper"):
        assert (
            _check(
                {"PAGES_PROJECT": bad, "SITE_ARTIFACT": "site-out", "KIT_ARTIFACT": ""}
            ).returncode
            != 0
        )
    assert _check({**env, "SITE_ARTIFACT": env["KIT_ARTIFACT"]}).returncode != 0
    assert _check({**env, "PRODUCTION_PAGES_PROJECT": "links-stage"}).returncode != 0


def test_pages_requires_a_site_artifact_even_without_a_kit() -> None:
    for extra in ({}, {"SITE_ARTIFACT": ""}):
        result = _check({"PAGES_PROJECT": "links-stage", **extra})
        assert result.returncode != 0
        assert "Pages requires a separate public site artifact" in result.stdout


def test_quote_retention_and_quote_limiter_inputs_are_wired(tmp_path: Path) -> None:
    inputs = call_spec()["inputs"]
    for name in ("quote_retention_days", "quote_limiter_namespace_id"):
        assert inputs[name]["type"] == "string"
        assert inputs[name]["default"] == ""

    assert (
        step("Verify the build manifest")["env"]["QUOTE_RETENTION_DAYS"]
        == "${{ inputs.quote_retention_days }}"
    )
    assert (
        step("Write deploy config")["env"]["QUOTE_RETENTION_DAYS"]
        == "${{ steps.manifest.outputs.quote_retention_days }}"
    )
    for name in ("Check configuration", "Write deploy config"):
        assert (
            step(name)["env"]["QUOTE_LIMITER_NAMESPACE_ID"]
            == "${{ inputs.quote_limiter_namespace_id }}"
        )

    # Valid quote retention + quote limiter + sponsor-price-table.json
    table_file = tmp_path / "sponsor-price-table.json"
    sample_table = {
        "schema_version": 1,
        "kind": "reach-around-sponsor-price-table",
        "currency": "USD",
        "lines": [],
        "modifiers": [],
    }
    table_file.write_text(json.dumps(sample_table, indent=2), encoding="utf-8")
    done = render(
        tmp_path,
        {
            **STAGING_ENV,
            **KIT_ENV,
            "QUOTE_RETENTION_DAYS": "45",
            "QUOTE_LIMITER_NAMESPACE_ID": "4008",
            "SPONSOR_PRICE_TABLE_FILE": str(table_file),
        },
    )
    assert done.returncode == 0, done.stdout + done.stderr
    data = _toml(tmp_path / "wrangler.deploy.toml")
    assert data["vars"]["QUOTE_RETENTION_DAYS"] == "45"
    assert json.loads(data["vars"]["SPONSOR_PRICE_TABLE"]) == sample_table
    limits = {
        r["name"]: (r["namespace_id"], r["simple"]["limit"], r["simple"]["period"])
        for r in data.get("ratelimits", [])
    }
    assert limits["QUOTE_LIMITER"] == ("4008", 3, 60)

    # Without sponsor-price-table.json, SPONSOR_PRICE_TABLE is omitted (fail-closed)
    missing_table = tmp_path / "absent.json"
    done_no_table = render(
        tmp_path,
        {
            **STAGING_ENV,
            **KIT_ENV,
            "QUOTE_LIMITER_NAMESPACE_ID": "4008",
            "SPONSOR_PRICE_TABLE_FILE": str(missing_table),
        },
    )
    assert done_no_table.returncode == 0, done_no_table.stdout + done_no_table.stderr
    data_no_table = _toml(tmp_path / "wrangler.deploy.toml")
    assert "SPONSOR_PRICE_TABLE" not in data_no_table["vars"]

    # Refusals: placeholder, collision, missing kit_artifact, bad retention
    assert _check({**KIT_ENV, "QUOTE_LIMITER_NAMESPACE_ID": "1008"}).returncode != 0
    assert _check({**KIT_ENV, "QUOTE_LIMITER_NAMESPACE_ID": "4001"}).returncode != 0
    assert (
        _check({"KIT_ARTIFACT": "", "QUOTE_LIMITER_NAMESPACE_ID": "4008"}).returncode
        != 0
    )
    assert (
        render(tmp_path, {**STAGING_ENV, "QUOTE_RETENTION_DAYS": "91"}).returncode != 0
    )
