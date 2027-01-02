# SPDX-License-Identifier: Apache-2.0
"""The 'Write deploy config' step of deploy-test.yml, run against the real
worker/wrangler.toml with sample values."""

import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-test.yml"

D1_ID = "11111111-2222-3333-4444-555555555555"
NS_ID = "4242"
HOST = "links-test.example.invalid"
LINKS = '["alpha","beta"]'
ZONE = "example.invalid"


def _step(name: str, path: Path = WORKFLOW) -> dict[str, Any]:
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["deploy"]["steps"]
    found = [s for s in steps if s.get("name") == name]
    assert len(found) == 1, name
    step: dict[str, Any] = found[0]
    return step


def _run(tmp_path: Path, zone: str | None, extra: dict[str, str] | None = None) -> str:
    script = _step("Write deploy config")["run"]
    (tmp_path / "wrangler.toml").write_text(
        (ROOT / "worker" / "wrangler.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "D1_DATABASE_ID": D1_ID,
        "RATELIMIT_NAMESPACE_ID": NS_ID,
        "SITE_HOST": HOST,
        "LINK_IDS": LINKS,
        "LEAD_RETENTION_DAYS": "30",
    }
    if zone is not None:
        env["ZONE_NAME"] = zone
    env.update(extra or {})
    subprocess.run(  # noqa: S603 - fixed argv and sample values
        ["/bin/bash", "-c", script], cwd=tmp_path, env=env, check=True
    )
    return (tmp_path / "wrangler.deploy.toml").read_text(encoding="utf-8")


def test_lead_retention_from_the_manifest_output_lands_in_the_worker_vars(
    tmp_path: Path,
) -> None:
    data = tomllib.loads(_run(tmp_path, None, {"LEAD_RETENTION_DAYS": "45"}))
    assert data["vars"]["LEAD_RETENTION_DAYS"] == "45"


def test_the_write_step_reads_retention_from_the_manifest_step_output() -> None:
    step = _step("Write deploy config")
    assert (
        step["env"]["LEAD_RETENTION_DAYS"]
        == "${{ steps.manifest.outputs.lead_retention_days }}"
    )
    # never from the repository variable: that one is only compared
    assert "vars.LEAD_RETENTION_DAYS" not in str(step)
    verify = _step("Verify the build manifest")
    assert verify["env"]["LEAD_RETENTION_DAYS"] == "${{ vars.LEAD_RETENTION_DAYS }}"


@pytest.mark.parametrize("bad", ["", "0", "366", "abc", "4 5"])
def test_the_write_step_refuses_a_missing_or_bad_retention(
    tmp_path: Path, bad: str
) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        _run(tmp_path, None, {"LEAD_RETENTION_DAYS": bad})


def test_values_are_replaced(tmp_path: Path) -> None:
    data = tomllib.loads(_run(tmp_path, None))
    assert data["d1_databases"][0]["database_id"] == D1_ID
    assert data["ratelimits"][0]["namespace_id"] == NS_ID
    assert data["vars"]["SITE_HOST"] == HOST
    assert data["vars"]["LINK_IDS"] == LINKS
    assert "routes" not in data


@pytest.mark.parametrize("zone", [None, ""])
def test_no_zone_name_leaves_output_unchanged(tmp_path: Path, zone: str | None) -> None:
    out = _run(tmp_path, zone)
    assert "[[routes]]\npattern" not in out
    base = (ROOT / "worker" / "wrangler.toml").read_text(encoding="utf-8")
    # One added line (LEAD_RETENTION_DAYS), and only the four substituted lines
    # differ from the template otherwise.
    added = [ln for ln in out.splitlines() if ln.startswith("LEAD_RETENTION_DAYS =")]
    assert added == ['LEAD_RETENTION_DAYS = "30"']
    rest = [ln for ln in out.splitlines() if ln not in added]
    assert len(rest) == len(base.splitlines())
    pairs = zip(base.splitlines(), rest, strict=True)
    differing = [a for a, b in pairs if a != b]
    assert len(differing) == 4
    assert out.endswith("\n")


def test_zone_name_adds_route(tmp_path: Path) -> None:
    out = _run(tmp_path, ZONE)
    data = tomllib.loads(out)
    assert data["routes"] == [{"pattern": f"{HOST}/e/*", "zone_name": ZONE}]
    assert data["d1_databases"][0]["database_id"] == D1_ID


def test_zone_name_only_where_needed() -> None:
    for name in ("Check configuration", "Write deploy config"):
        assert "ZONE_NAME" in _step(name)["env"]
    for name in (
        "Apply D1 migrations",
        "Deploy the Worker",
        "Publish the site to Pages",
    ):
        assert "ZONE_NAME" not in _step(name)["env"]


def _uploads_and_downloads() -> tuple[list[str], list[str]]:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    up = [
        str(s["with"]["path"])
        for s in workflow["jobs"]["build"]["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact")
    ]
    down = [
        str(s["with"]["path"])
        for s in workflow["jobs"]["deploy"]["steps"]
        if str(s.get("uses", "")).startswith("actions/download-artifact")
    ]
    return up, down


def test_workflow_manifest_is_a_sibling_never_inside_the_published_dir() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    build = [
        s
        for s in workflow["jobs"]["build"]["steps"]
        if s.get("name") == "Build the site"
    ]
    assert len(build) == 1
    assert "--out site-out" in build[0]["run"]
    # the old location must be gone everywhere, including comments
    assert "site-out/manifest.json" not in text
    up, down = _uploads_and_downloads()
    assert "site-out" in up and "site-out.manifest.json" in up
    assert "site-out" in down  # collected something
    # the Pages upload publishes exactly the site directory
    publish = _step("Publish the site to Pages")["run"]
    assert "pages deploy ../site-out " in publish + " "


def test_doppler_fetch_comes_after_every_install_step() -> None:
    """Doppler exports every secret into the rest of the job, so no step that
    installs packages (and could run an install script) may follow the fetch."""
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["deploy"][
        "steps"
    ]
    names = [s.get("name") for s in steps]
    fetch = names.index("Fetch Cloudflare credentials from Doppler")
    installers = [
        i
        for i, s in enumerate(steps)
        if any(w in str(s.get("run", "")) for w in ("npm ci", "npm install", "pip "))
    ]
    assert installers, "no install step found; the ordering rule would be vacuous"
    assert max(installers) < fetch
    # the Doppler step is the only place the token enters the environment, and
    # the presence check follows it before any wrangler step
    assert fetch < names.index("Require the Cloudflare token")
    assert names.index("Require the Cloudflare token") < names.index(
        "Apply D1 migrations"
    )
    uses = steps[fetch]["uses"]
    assert uses.startswith("ChiefGyk3D/git-your-ship-together/")
    assert steps[fetch]["with"]["project"] == "reach-around"
    assert steps[fetch]["with"]["config"] == "dev"
    assert "vars.DOPPLER_IDENTITY_ID" in steps[fetch]["with"]["identity-id"]


def test_rotating_key_value_is_the_token_and_never_enters_the_environment() -> None:
    """The deploy uses the rotating key value (CLOUDFLARE_KEY_VALUE) as the
    Cloudflare API token. The Doppler step returns only that name as one masked
    output (nothing goes to GITHUB_ENV), and each wrangler step maps it into its
    own env, falling back to the GitHub secret."""
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["deploy"][
        "steps"
    ]
    fetch = _step("Fetch Cloudflare credentials from Doppler")
    assert fetch["with"]["export"] == "outputs"
    assert fetch["with"]["names"] == "CLOUDFLARE_KEY_VALUE"
    expected = (
        "${{ fromJSON(steps." + fetch["id"] + ".outputs.secrets).CLOUDFLARE_KEY_VALUE"
        " || secrets.CLOUDFLARE_API_TOKEN }}"
    )
    mapped = [
        s["name"]
        for s in steps
        if s.get("env", {}).get("CLOUDFLARE_API_TOKEN") == expected
    ]
    assert mapped == [
        "Require the Cloudflare token",
        "Read the live Worker version",
        "Confirm first deployment has no Worker",
        "Read the live Worker link ids",
        "Apply D1 migrations",
        "Apply leads D1 migrations",
        "Deploy the Worker",
        "Roll back the Worker after a failed probe",
        "Publish the site to Pages",
        "Narrow the Worker's link ids to the new list (phase 2)",
    ]
    # no step reads the token from the job environment, and none relies on it
    assert "env.CLOUDFLARE_API_TOKEN" not in WORKFLOW.read_text(encoding="utf-8")


def test_manifest_is_read_by_a_tokenless_isolated_step() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["deploy"]["steps"]
    downloads = [
        s
        for s in steps
        if str(s.get("uses", "")).startswith("actions/download-artifact")
        and s["with"]["name"] == "site-manifest"
    ]
    assert len(downloads) == 1
    # its own directory, never the working directory
    assert downloads[0]["with"]["path"] == "manifest-in"
    reader = _step("Verify the build manifest")
    run = reader["run"]
    assert "manifest-in/site-out.manifest.json" in run
    # Issue #206: the inline Python moved to a script so its ids can be
    # validated and tested; the step now only calls it, isolated (-I).
    assert "python3 -I .github/scripts/verify-manifest.py" in run
    script = (ROOT / ".github" / "scripts" / "verify-manifest.py").read_text(
        encoding="utf-8"
    )
    assert "secrets." not in script and "CLOUDFLARE" not in script
    assert "-mindepth 1" in run and "-L" in run  # one file, no symlink
    assert "secrets." not in str(reader)
    assert "CLOUDFLARE_API_TOKEN" not in str(reader)
    # the configuration check stays separate, runs no python, and runs before
    # the token exists (it is fetched from Doppler later), so it holds none
    check = _step("Check configuration")
    assert "CLOUDFLARE_API_TOKEN" not in check["env"]
    assert "manifest" not in check["run"] and "python" not in check["run"]
    require = _step("Require the Cloudflare token")
    assert "python" not in require["run"] and "manifest" not in require["run"]
    # The first-deploy check needs isolated Python for its guard, but it must
    # not run any other Python or read the untrusted manifest with the token.
    carrying = [s for s in steps if "CLOUDFLARE_API_TOKEN" in str(s.get("env", {}))]
    assert carrying
    for step in carrying:
        body = str(step.get("run", ""))
        if step["name"] == "Confirm first deployment has no Worker":
            guard = (
                "python3 -I .github/scripts/deploy-guard.py first-deploy-check "
                '"$status" "$RUNNER_TEMP/worker-settings.json"'
            )
            assert body.count(guard) == 1
            body = body.replace(guard, "")
        assert "python" not in body and "manifest-in" not in body


# --- the Live Worker (issue #314) ---------------------------------------------

KV_ID = "0123456789abcdef0123456789abcdef"
LIVE_ON = {"LIVE_TWITCH_HANDLE": "example_channel", "LIVE_KV_ID": KV_ID}
CHECK_BASE = {
    "CLOUDFLARE_ACCOUNT_ID": "acct",
    "PAGES_PROJECT": "proj",
    "SITE_ARTIFACT": "site-out",
    "D1_DATABASE_ID": D1_ID,
    "RATELIMIT_NAMESPACE_ID": NS_ID,
    "SITE_HOST": HOST,
    "LINK_IDS": LINKS,
}


def _check(
    extra: dict[str, str], path: Path = WORKFLOW
) -> subprocess.CompletedProcess[str]:
    """Run the real 'Check configuration' script with sample values."""
    script = _step("Check configuration", path)["run"]
    return subprocess.run(  # noqa: S603 - fixed argv and sample values
        ["/bin/bash", "-c", script],
        env={"PATH": "/usr/bin:/bin", **CHECK_BASE, **extra},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("page_views", [None, "false", "true"])
@pytest.mark.parametrize("value", ["", "1", "100000", "000001"])
def test_mint_cap_check_accepts_valid_values(
    page_views: str | None, value: str
) -> None:
    env = {"MINT_CLAIMS_PER_HOUR": value, "WORKER_NAME": "test-worker"}
    if page_views is not None:
        env["PAGE_VIEWS"] = page_views
    if page_views == "true":
        env.update(
            {
                "PAGE_IDS": '["home"]',
                "VIEW_LIMITER_NAMESPACE_ID": "2002",
                "ZONE_NAME": ZONE,
            }
        )
    done = _check(env, ROOT / ".github" / "workflows" / "deploy-worker.yml")
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("page_views", [None, "false", "true"])
@pytest.mark.parametrize("value", ["letters", "0", "100001", "1000000"])
def test_mint_cap_check_rejects_invalid_values(
    page_views: str | None, value: str
) -> None:
    env = {"MINT_CLAIMS_PER_HOUR": value, "WORKER_NAME": "test-worker"}
    if page_views is not None:
        env["PAGE_VIEWS"] = page_views
    if page_views == "true":
        env.update(
            {
                "PAGE_IDS": '["home"]',
                "VIEW_LIMITER_NAMESPACE_ID": "2002",
                "ZONE_NAME": ZONE,
            }
        )
    done = _check(env, ROOT / ".github" / "workflows" / "deploy-worker.yml")
    assert done.returncode != 0
    assert "MINT_CLAIMS_PER_HOUR" in done.stdout + done.stderr


@pytest.mark.parametrize("page_views", [None, "false", "true"])
@pytest.mark.parametrize("value", ["", "1", "100000", "000001"])
def test_mint_site_cap_check_accepts_valid_values(
    page_views: str | None, value: str
) -> None:
    env = {"MINT_CLAIMS_PER_SITE_HOUR": value, "WORKER_NAME": "test-worker"}
    if page_views is not None:
        env["PAGE_VIEWS"] = page_views
    if page_views == "true":
        env.update(
            {
                "PAGE_IDS": '["home"]',
                "VIEW_LIMITER_NAMESPACE_ID": "2002",
                "ZONE_NAME": ZONE,
            }
        )
    done = _check(env, ROOT / ".github" / "workflows" / "deploy-worker.yml")
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("page_views", [None, "false", "true"])
@pytest.mark.parametrize("value", ["letters", "0", "100001", "1000000"])
def test_mint_site_cap_check_rejects_invalid_values(
    page_views: str | None, value: str
) -> None:
    env = {"MINT_CLAIMS_PER_SITE_HOUR": value, "WORKER_NAME": "test-worker"}
    if page_views is not None:
        env["PAGE_VIEWS"] = page_views
    if page_views == "true":
        env.update(
            {
                "PAGE_IDS": '["home"]',
                "VIEW_LIMITER_NAMESPACE_ID": "2002",
                "ZONE_NAME": ZONE,
            }
        )
    done = _check(env, ROOT / ".github" / "workflows" / "deploy-worker.yml")
    assert done.returncode != 0
    assert "MINT_CLAIMS_PER_SITE_HOUR" in done.stdout + done.stderr


def test_live_off_changes_nothing_even_with_a_kv_id(tmp_path: Path) -> None:
    out = _run(tmp_path, None, {"LIVE_KV_ID": KV_ID})
    assert "kv_namespaces" not in tomllib.loads(out)
    assert KV_ID not in out
    assert _check({"LIVE_KV_ID": KV_ID}).returncode == 0


@pytest.mark.parametrize(
    "handles",
    [
        {"LIVE_TWITCH_HANDLE": "example_channel"},
        {"LIVE_KICK_HANDLE": "example-channel"},
        {
            "LIVE_TWITCH_HANDLE": "example_channel",
            "LIVE_KICK_HANDLE": "example-channel",
        },
    ],
)
def test_live_on_fills_the_kv_id_handles_and_cron(
    tmp_path: Path, handles: dict[str, str]
) -> None:
    out = _run(tmp_path, ZONE, {**handles, "LIVE_KV_ID": KV_ID})
    data = tomllib.loads(out)
    assert data["kv_namespaces"] == [{"binding": "LIVE_KV", "id": KV_ID}]
    assert data["triggers"]["crons"] == ["5 * * * *", "*/2 * * * *"]
    for name, value in handles.items():
        assert data["vars"][name] == value
    # the other substitutions and the route are still there
    assert data["d1_databases"][0]["database_id"] == D1_ID
    assert data["routes"] == [{"pattern": f"{HOST}/e/*", "zone_name": ZONE}]
    # no all-zero placeholder id on an active line
    active = [ln for ln in out.splitlines() if not ln.lstrip().startswith("#")]
    assert "0" * 32 not in "\n".join(active)
    assert _check({**handles, "LIVE_KV_ID": KV_ID}).returncode == 0


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "0" * 32,
        KV_ID[:-1],
        KV_ID + "0",
        KV_ID.upper(),
        "g" * 32,
        "../" + KV_ID[3:],
        KV_ID + "\nname = 'x'",
        f'{KV_ID[:-2]}"x',
        "11111111-2222-3333-4444-555555555555",
    ],
)
def test_live_on_with_an_empty_or_bad_kv_id_fails_closed(
    tmp_path: Path, bad: str
) -> None:
    extra = {"LIVE_TWITCH_HANDLE": "example_channel", "LIVE_KV_ID": bad}
    checked = _check(extra)
    assert checked.returncode != 0
    assert "LIVE_KV_ID" in checked.stdout + checked.stderr
    # the writer refuses on its own as well (second lock)
    with pytest.raises(subprocess.CalledProcessError):
        _run(tmp_path, None, extra)


def test_live_on_with_the_variable_unset_fails_closed(tmp_path: Path) -> None:
    checked = _check({"LIVE_KICK_HANDLE": "example-channel"})
    assert checked.returncode != 0
    assert "LIVE_KV_ID is not set" in checked.stdout + checked.stderr
    with pytest.raises(subprocess.CalledProcessError):
        _run(tmp_path, None, {"LIVE_KICK_HANDLE": "example-channel"})


@pytest.mark.parametrize(
    "extra",
    [
        {"LIVE_TWITCH_HANDLE": "bad handle"},
        {"LIVE_TWITCH_HANDLE": "x" * 26},
        {"LIVE_TWITCH_HANDLE": "a-b"},
        {"LIVE_KICK_HANDLE": "a.b"},
        {"LIVE_KICK_HANDLE": "x" * 41},
        {"LIVE_KICK_HANDLE": 'a"\n[vars]'},
    ],
)
def test_live_bad_handles_fail_closed(tmp_path: Path, extra: dict[str, str]) -> None:
    both = {**extra, "LIVE_KV_ID": KV_ID}
    assert _check(both).returncode != 0
    with pytest.raises(subprocess.CalledProcessError):
        _run(tmp_path, None, both)


def test_live_negative_cases_do_bite() -> None:
    """The guard is not vacuous: a good value passes the same check script."""
    assert _check(LIVE_ON).returncode == 0
    assert _check({**LIVE_ON, "LIVE_KV_ID": ""}).returncode != 0


def test_live_variables_are_plain_variables_in_two_steps_only() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "vars.LIVE_KV_ID" in text
    assert "secrets.LIVE_KV_ID" not in text
    for name in ("Check configuration", "Write deploy config"):
        env = _step(name)["env"]
        for var in ("LIVE_KV_ID", "LIVE_TWITCH_HANDLE", "LIVE_KICK_HANDLE"):
            assert env[var] == "${{ vars." + var + " }}"
    for name in (
        "Apply D1 migrations",
        "Deploy the Worker",
        "Publish the site to Pages",
    ):
        assert "LIVE_KV_ID" not in str(_step(name))
    # still no write to the runner's shared files
    assert "GITHUB_ENV" not in str(_step("Write deploy config"))
    assert "GITHUB_PATH" not in str(_step("Write deploy config"))


# --- the derived LINK_IDS (issue #319) ----------------------------------------


def test_check_configuration_does_not_need_the_link_ids_variable() -> None:
    env = {k: v for k, v in CHECK_BASE.items() if k != "LINK_IDS"}
    done = subprocess.run(  # noqa: S603 - fixed argv and sample values
        ["/bin/bash", "-c", _step("Check configuration")["run"]],
        env={"PATH": "/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_check_configuration_still_rejects_a_bad_link_ids_variable() -> None:
    done = _check({"LINK_IDS": '["ok","BAD ID"]'})
    assert done.returncode != 0
    assert "LINK_IDS" in done.stdout + done.stderr


def test_the_example_build_ids_survive_the_writer(tmp_path: Path) -> None:
    ids = '["example-cable","example-mic","example-stand","home-page"]'
    data = tomllib.loads(_run(tmp_path, None, {"LINK_IDS": ids}))
    assert data["vars"]["LINK_IDS"] == ids


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "[]",
        '["Bad"]',
        '["a b"]',
        '["a"],["b"]',
        "['a']",
        '["a"]\n[x]',
        '["a' + "'" + '"]',
        "[" + ",".join(f'"l{n}"' for n in range(201)) + "]",
    ],
)
def test_the_writer_refuses_a_missing_or_invalid_derived_list(
    tmp_path: Path, bad: str
) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        _run(tmp_path, None, {"LINK_IDS": bad})
    assert not (tmp_path / "wrangler.deploy.toml").exists()


# ---- owner alerts (#252): the config value reaches the Worker's vars --------

ALERTS = (
    '{"channels":["discord","matrix"],"events":["kit_unlocked"],'
    '"matrix":{"allowed_hosts":["matrix.example.org"]},'
    '"max_per_minute":5,"visitor_email":"full"}'
)


def test_alerts_config_from_the_manifest_output_lands_in_the_worker_vars(
    tmp_path: Path,
) -> None:
    data = tomllib.loads(_run(tmp_path, None, {"ALERTS_CONFIG": ALERTS}))
    assert data["vars"]["ALERTS_CONFIG"] == ALERTS


def test_alerts_off_writes_nothing(tmp_path: Path) -> None:
    for extra in ({}, {"ALERTS_CONFIG": ""}):
        assert "ALERTS_CONFIG" not in tomllib.loads(_run(tmp_path, None, extra))["vars"]


@pytest.mark.parametrize(
    "bad",
    [
        "{'a':1}",
        '{"a":"x y"}',
        "[1]",
        '{"a":"$(id)"}',
        '{"a":"\'"}',
        "{" + "a" * 995 + "}",
    ],
)
def test_the_write_step_refuses_a_bad_alerts_config(tmp_path: Path, bad: str) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        _run(tmp_path, None, {"ALERTS_CONFIG": bad})


def test_the_write_step_reads_alerts_from_the_manifest_step_output() -> None:
    step = _step("Write deploy config")
    assert step["env"]["ALERTS_CONFIG"] == "${{ steps.manifest.outputs.alerts_config }}"
    assert "vars.ALERTS_CONFIG" not in str(step)


@pytest.mark.parametrize("workflow_name", ["deploy-test.yml", "deploy-worker.yml"])
@pytest.mark.parametrize("value", ["turnstile", "pow", "both"])
@pytest.mark.parametrize(
    "fixture", ["valid", "missing", "duplicate", "existing", "no_insert"]
)
def test_bot_selector_writer(
    tmp_path: Path, workflow_name: str, value: str, fixture: str
) -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["deploy"]["steps"]
    script = next(
        step["run"] for step in steps if step.get("name") == "Write deploy config"
    )
    template = (ROOT / "worker" / "wrangler.toml").read_text(encoding="utf-8")
    if fixture == "missing":
        template = template.replace("[vars]", "[other]")
    elif fixture == "duplicate":
        template += "\n[vars]\n"
    elif fixture == "existing":
        template = template.replace("[vars]", '[vars]\nBEACON_BOT_CHECK = "none"')
    (tmp_path / "wrangler.toml").write_text(template, encoding="utf-8")
    env = {
        "PATH": "/usr/bin:/bin",
        "D1_DATABASE_ID": D1_ID,
        "RATELIMIT_NAMESPACE_ID": NS_ID,
        "SITE_HOST": HOST,
        "LINK_IDS": LINKS,
        "LEAD_RETENTION_DAYS": "30",
        "BEACON_BOT_CHECK": value,
    }
    if fixture == "no_insert":
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        sed = fake_bin / "sed"
        sed.write_text(
            '#!/bin/bash\ncase "$*" in *BEACON_BOT_CHECK*) exit 0;; esac\n'
            'exec /usr/bin/sed "$@"\n',
            encoding="utf-8",
        )
        sed.chmod(0o755)
        env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
    done = subprocess.run(  # noqa: S603 - fixed workflow script and sample values
        ["/bin/bash", "-e", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if fixture == "valid":
        assert done.returncode == 0, done.stderr
        target = tmp_path / "wrangler.deploy.toml"
        assert (
            tomllib.loads(target.read_text(encoding="utf-8"))["vars"][
                "BEACON_BOT_CHECK"
            ]
            == value
        )
    else:
        assert done.returncode != 0


@pytest.mark.parametrize("workflow_name", ["deploy-test.yml", "deploy-worker.yml"])
@pytest.mark.parametrize("value", ["turnstile", "pow", "both"])
@pytest.mark.parametrize(
    "content",
    [
        "",
        "[vars]\n[vars]\n",
        "[vars]\n [vars] \n",
        " [vars]\n",
        '[vars]\nBEACON_BOT_CHECK = "none"\n',
        '[vars]\n  BEACON_BOT_CHECK = "none"\n',
        '[vars]\nBEACON_BOT_CHECK="none"\n',
    ],
)
def test_bot_selector_rejects_invalid_config_at_writer(
    tmp_path: Path, workflow_name: str, value: str, content: str
) -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["deploy"]["steps"]
    step = next(
        step["run"] for step in steps if step.get("name") == "Write deploy config"
    )
    script = (
        'case "${BEACON_BOT_CHECK:-}" in'
        + step.split('case "${BEACON_BOT_CHECK:-}" in', 1)[1].split("esac", 1)[0]
        + "esac"
    )
    (tmp_path / "wrangler.deploy.toml").write_text(content, encoding="utf-8")
    done = subprocess.run(  # noqa: S603 - fixed workflow script and sample values
        ["/bin/bash", "-e", "-c", script],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "BEACON_BOT_CHECK": value},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert done.returncode != 0
    assert "::error::" in done.stdout


def test_pow_secret_is_never_passed_by_workflows() -> None:
    for name in ("deploy-test.yml", "deploy-worker.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        lines = [line for line in text.splitlines() if "BEACON_POW_HMAC_KEY" in line]
        assert lines and all(line.lstrip().startswith("#") for line in lines)
        assert "secrets.BEACON_POW_HMAC_KEY" not in text


def _run_site_selector(
    tmp_path: Path, values: dict[str, str], example: str | None = None
) -> subprocess.CompletedProcess[str]:
    step = next(
        s
        for s in yaml.safe_load(WORKFLOW.read_text())["jobs"]["build"]["steps"]
        if s.get("name") == "Build the site"
    )
    script = step["run"]
    script = script[script.index("set -eu") : script.index('if [ "$USE_COUNTS"')]
    script = (
        "\n".join(
            line for line in script.splitlines() if "python -m pip install" not in line
        )
        + "\n"
    )
    instance = tmp_path / "examples/instance"
    instance.mkdir(parents=True)
    original = (ROOT / "examples/instance/site.yaml").read_text()
    (instance / "site.yaml").write_text(original if example is None else example)
    return subprocess.run(  # noqa: S603 - fixed argv and workflow script
        ["/bin/bash", "-c", "set -eu\n" + script + 'printf "%s" "$CONFIG"'],
        cwd=tmp_path,
        env={"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin", **values},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("values", "suffix"),
    [
        ({}, ""),
        ({"PAGE_VIEWS": "true"}, "\nanalytics:\n  page_views: true\n"),
        (
            {"PAGE_VIEWS": "true", "BEACON_TOKEN": "true"},
            "\nanalytics:\n  page_views: true\n  beacon_token: true\n",
        ),
        (
            {"PAGE_VIEWS": "true", "BEACON_TOKEN": "true", "BEACON_BOT_CHECK": "pow"},
            "\nanalytics:\n  page_views: true\n"
            "  beacon_token: true\n  bot_check: pow\n",
        ),
        ({"BEACON_TOKEN": "true"}, "\nanalytics:\n  beacon_token: true\n"),
    ],
)
def test_site_selector_combines_analytics(
    tmp_path: Path, values: dict[str, str], suffix: str
) -> None:
    from reach_around.config import SiteConfig

    result = _run_site_selector(tmp_path, values)
    assert result.returncode == 0, result.stdout + result.stderr
    original = (tmp_path / "examples/instance/site.yaml").read_text()
    selected = tmp_path / result.stdout
    assert selected.read_text() == original + suffix
    assert (selected.name == "site.yaml") == (not suffix)
    config = SiteConfig.model_validate(yaml.safe_load(selected.read_text()))
    assert config.analytics.page_views is (values.get("PAGE_VIEWS") == "true")
    assert config.analytics.beacon_token is (values.get("BEACON_TOKEN") == "true")
    assert config.analytics.bot_check == (values.get("BEACON_BOT_CHECK") or "none")


@pytest.mark.parametrize(
    "values",
    [
        {"BEACON_BOT_CHECK": "pow"},
        {"BEACON_TOKEN": "true", "BEACON_BOT_CHECK": "turnstile"},
        {"BEACON_TOKEN": "true", "BEACON_BOT_CHECK": "both"},
        {"BEACON_TOKEN": "invalid-token-value"},
        {"BEACON_BOT_CHECK": "invalid-check-value"},
        {"PAGE_VIEWS": "invalid-page-value"},
    ],
)
def test_site_selector_refuses_bad_settings_without_echo(
    tmp_path: Path, values: dict[str, str]
) -> None:
    result = _run_site_selector(tmp_path, values)
    assert result.returncode != 0
    assert "::error::" in result.stdout
    for value in values.values():
        if value.startswith("invalid-"):
            assert value not in result.stdout + result.stderr


def test_site_selector_refuses_existing_analytics(tmp_path: Path) -> None:
    result = _run_site_selector(
        tmp_path, {"BEACON_TOKEN": "true"}, "analytics:\n  page_views: false\n"
    )
    assert result.returncode != 0
    assert "already has an analytics section" in result.stdout + result.stderr


def test_site_selector_variable_wiring() -> None:
    step = next(
        s
        for s in yaml.safe_load(WORKFLOW.read_text())["jobs"]["build"]["steps"]
        if s.get("name") == "Build the site"
    )
    for name in ("PAGE_VIEWS", "BEACON_TOKEN", "BEACON_BOT_CHECK"):
        assert step["env"][name] == "${{ vars." + name + " }}"
    assert "${{" not in step["run"]


@pytest.mark.parametrize(
    "example",
    [
        '"analytics":\n  page_views: false\n',
        "---\n  analytics:\n    page_views: false\n",
        "? analytics\n: {page_views: false}\n",
    ],
)
def test_site_selector_refuses_alternate_analytics_keys(
    tmp_path: Path, example: str
) -> None:
    result = _run_site_selector(tmp_path, {"BEACON_TOKEN": "true"}, example)
    assert result.returncode != 0
    assert "already has an analytics section" in result.stdout + result.stderr
    assert not (tmp_path / "examples/instance/site.page-views.yaml").exists()


@pytest.mark.parametrize(
    "values",
    [
        {"PAGE_VIEWS": "invalid"},
        {"BEACON_TOKEN": "invalid"},
        {"BEACON_BOT_CHECK": "invalid"},
        {"BEACON_BOT_CHECK": "pow"},
    ],
)
def test_invalid_settings_stop_before_pip(
    tmp_path: Path, values: dict[str, str]
) -> None:
    step = next(
        s
        for s in yaml.safe_load(WORKFLOW.read_text())["jobs"]["build"]["steps"]
        if s.get("name") == "Build the site"
    )
    stub = tmp_path / "python"
    stub.write_text('#!/bin/sh\nprintf "called\\n" >> "$PIP_CALLS"\nexit 0\n')
    stub.chmod(0o755)
    calls = tmp_path / "pip-calls"
    result = subprocess.run(  # noqa: S603 - fixed workflow script
        ["/bin/bash", "-c", step["run"]],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "PIP_CALLS": str(calls),
            "USE_COUNTS": "false",
            **values,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert not calls.exists()


@pytest.mark.parametrize("workflow_name", ["deploy-test.yml", "deploy-worker.yml"])
@pytest.mark.parametrize(
    ("mode", "limit"), [("none", 6), ("turnstile", 6), ("pow", 12), ("both", 12)]
)
def test_mint_limiter_writer_modes(
    tmp_path: Path, workflow_name: str, mode: str, limit: int
) -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
    )
    script = next(
        s["run"]
        for s in workflow["jobs"]["deploy"]["steps"]
        if s.get("name") == "Write deploy config"
    )
    (tmp_path / "wrangler.toml").write_text(
        (ROOT / "worker" / "wrangler.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "D1_DATABASE_ID": D1_ID,
        "RATELIMIT_NAMESPACE_ID": NS_ID,
        "SITE_HOST": HOST,
        "LINK_IDS": LINKS,
        "LEAD_RETENTION_DAYS": "30",
        "BEACON_MODE": "observe",
        "MINT_LIMITER_NAMESPACE_ID": "4545",
    }

    def write(value: str) -> str:
        subprocess.run(  # noqa: S603 - fixed workflow script and sample values
            ["/bin/bash", "-e", "-c", script],
            cwd=tmp_path,
            env={**env, "BEACON_BOT_CHECK": value},
            check=True,
            capture_output=True,
            text=True,
        )
        return (tmp_path / "wrangler.deploy.toml").read_text(encoding="utf-8")

    baseline = write("none")
    actual = write(mode)
    block = (
        '\n[[ratelimits]]\nname = "MINT_LIMITER"\nnamespace_id = "4545"\n'
        "  [ratelimits.simple]\n  limit = 6\n  period = 60\n"
    )
    assert baseline.count(block) == 1
    expected = baseline.replace(block, block.replace("limit = 6", f"limit = {limit}"))
    if mode != "none":
        expected = expected.replace(
            'BEACON_MODE = "observe"\n',
            f'BEACON_MODE = "observe"\nBEACON_BOT_CHECK = "{mode}"\n',
            1,
        )
    assert actual == expected


@pytest.mark.parametrize("workflow_name", ["deploy-test.yml", "deploy-worker.yml"])
@pytest.mark.parametrize("mode", ["pow", "both", "none", "turnstile"])
@pytest.mark.parametrize("bad_field", ["limit", "period"])
def test_mint_limiter_writer_rejects_bad_readback(
    tmp_path: Path, workflow_name: str, mode: str, bad_field: str
) -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
    )
    script = next(
        s["run"]
        for s in workflow["jobs"]["deploy"]["steps"]
        if s.get("name") == "Write deploy config"
    )
    (tmp_path / "wrangler.toml").write_text(
        (ROOT / "worker" / "wrangler.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    sabotage = (
        'printf() { if [[ "$1" == *MINT_LIMITER* ]]; then '
        + (
            'set -- "$1" "$2" 99; '
            if bad_field == "limit"
            else 'set -- "${1/period = 60/period = 99}" "${@:2}"; '
        )
        + 'fi; builtin printf "$@"; }\n'
    )
    result = subprocess.run(  # noqa: S603 - fixed workflow script and sample values
        ["/bin/bash", "-e", "-c", sabotage + script],
        cwd=tmp_path,
        env={
            "PATH": "/usr/bin:/bin",
            "D1_DATABASE_ID": D1_ID,
            "RATELIMIT_NAMESPACE_ID": NS_ID,
            "SITE_HOST": HOST,
            "LINK_IDS": LINKS,
            "LEAD_RETENTION_DAYS": "30",
            "BEACON_MODE": "observe",
            "MINT_LIMITER_NAMESPACE_ID": "4545",
            "BEACON_BOT_CHECK": mode,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "::error::MINT_LIMITER read-back failed" in result.stdout


def test_public_json_stays_inert_until_g4(tmp_path: Path) -> None:
    template = (ROOT / "worker" / "wrangler.toml").read_text(encoding="utf-8")
    for config in (template, _run(tmp_path, ZONE)):
        data = tomllib.loads(config)
        # Unset means killed (worker/src/index.ts, `env.STATS_KILL ?? "1"`;
        # covered by worker/test/public.test.ts "defaults to killed"). Only an
        # explicit "0" opens the route, and that waits for gate G4. Kill
        # switches stay unset in the deploy config.
        assert data["vars"].get("STATS_KILL", "1") != "0"
        assert all(kv["binding"] != "PUB" for kv in data.get("kv_namespaces", []))


def test_quote_retention_from_the_manifest_output_lands_in_the_worker_vars(
    tmp_path: Path,
) -> None:
    data = tomllib.loads(_run(tmp_path, None, {"QUOTE_RETENTION_DAYS": "45"}))
    assert data["vars"]["QUOTE_RETENTION_DAYS"] == "45"
    step = _step("Write deploy config")
    assert (
        step["env"]["QUOTE_RETENTION_DAYS"]
        == "${{ steps.manifest.outputs.quote_retention_days }}"
    )
    assert "vars.QUOTE_RETENTION_DAYS" not in str(step)
    verify = _step("Verify the build manifest")
    assert verify["env"]["QUOTE_RETENTION_DAYS"] == "${{ vars.QUOTE_RETENTION_DAYS }}"


@pytest.mark.parametrize("bad", ["0", "91", "abc", "4 5"])
def test_the_write_step_refuses_a_bad_quote_retention(tmp_path: Path, bad: str) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        _run(tmp_path, None, {"QUOTE_RETENTION_DAYS": bad})
