# SPDX-License-Identifier: Apache-2.0
"""Deploy ordering and engine pinning (issue #768, findings F-10 to F-60)."""

# ruff: noqa: S603, S607

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
GUARD = SCRIPTS / "deploy-guard.py"
MIGRATIONS = SCRIPTS / "check-migrations.py"
WORKFLOWS = ROOT / ".github" / "workflows"
INSTANCE = ROOT / "examples" / "instance-repo"

V1 = "11111111-2222-3333-4444-555555555555"
V2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def run(
    script: Path, *args: str, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["python3", "-I", str(script), *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        check=False,
    )


# ---- check-migrations.py (F-10) ----------------------------------------------


def _dir(tmp_path: Path, files: dict[str, str]) -> Path:
    d = tmp_path / "migrations"
    d.mkdir()
    for name, text in files.items():
        (d / name).write_text(text, encoding="utf-8")
    return d


def test_the_real_migrations_pass() -> None:
    assert run(MIGRATIONS, str(ROOT / "worker" / "migrations")).returncode == 0


def test_the_real_leads_migrations_pass_with_no_legacy_exemption() -> None:
    folder = ROOT / "worker" / "leads-migrations"
    assert any(folder.glob("0001_*.sql"))
    assert run(MIGRATIONS, str(folder), "--no-legacy").returncode == 0


def test_no_legacy_applies_the_rule_to_the_first_migration(tmp_path: Path) -> None:
    d = _dir(tmp_path, {"0001_x.sql": "DROP TABLE leads;"})
    # The analytics folder keeps its pre-rule exemption.
    assert run(MIGRATIONS, str(d)).returncode == 0
    refused = run(MIGRATIONS, str(d), "--no-legacy")
    assert refused.returncode == 1
    assert "0001_x.sql" in refused.stdout


def test_no_legacy_checks_migration_number_zero_too(tmp_path: Path) -> None:
    # Issue #772 review: "no legacy" used 0 as the exemption limit, and 0000
    # matches the name pattern.
    d = _dir(tmp_path, {"0000_drop.sql": "DROP TABLE leads;"})
    refused = run(MIGRATIONS, str(d), "--no-legacy")
    assert refused.returncode == 1
    assert "0000_drop.sql" in refused.stdout
    # The analytics folder keeps its pre-rule exemption.
    assert run(MIGRATIONS, str(d)).returncode == 0


@pytest.mark.parametrize(
    "wanted",
    [
        "check-migrations.py worker/leads-migrations --no-legacy",
        # #1213: the baseline is checked from 0000 (the additive rule covers 0001 up).
        "check-migrations.py worker/migrations --no-legacy",
    ],
)
def test_ci_checks_the_leads_migrations_too(wanted: str) -> None:
    # An executed line of a step's run block, not a comment or an inert scalar.
    doc = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))

    def strings(node: object) -> list[str]:
        if isinstance(node, str):
            return [node]
        if isinstance(node, dict):
            return [s for v in node.values() for s in strings(v)]
        if isinstance(node, list):
            return [s for v in node for s in strings(v)]
        return []

    lines = [
        line.strip() for text in strings(doc["jobs"]) for line in text.splitlines()
    ]
    # A line the shell runs: it ends with the command and is not a comment.
    assert any(line.endswith(wanted) and not line.startswith("#") for line in lines)


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE click_events;",
        "ALTER TABLE a DROP COLUMN b;",
        "ALTER TABLE a RENAME TO b;",
        "ALTER TABLE a RENAME COLUMN b TO c;",
        "delete from view_daily;",
    ],
)
def test_a_breaking_new_migration_is_refused(tmp_path: Path, sql: str) -> None:
    d = _dir(tmp_path, {"0018_x.sql": sql})
    result = run(MIGRATIONS, str(d))
    assert result.returncode == 1
    assert "0018_x.sql" in result.stdout


def test_additive_migrations_pass_and_comments_are_ignored(tmp_path: Path) -> None:
    d = _dir(
        tmp_path,
        {
            "0018_x.sql": "-- Down: DROP TABLE t;\n/* DROP TABLE u; */\n"
            "CREATE TABLE t (a INTEGER);\n"
            "ALTER TABLE t ADD COLUMN b TEXT;\nINSERT INTO t (a) VALUES (1);\n"
        },
    )
    assert run(MIGRATIONS, str(d)).returncode == 0


def test_the_contract_annotation_allows_a_breaking_migration(tmp_path: Path) -> None:
    d = _dir(
        tmp_path,
        {"0018_x.sql": "-- migration-phase: contract\nDROP TABLE old_thing;\n"},
    )
    assert run(MIGRATIONS, str(d)).returncode == 0


def test_legacy_migrations_are_left_alone_and_bad_names_refused(tmp_path: Path) -> None:
    assert (
        run(MIGRATIONS, str(_dir(tmp_path, {"0008_x.sql": "DROP TABLE t;"}))).returncode
        == 0
    )
    other = tmp_path / "o"
    other.mkdir()
    (other / "x.sql").write_text("select 1;", encoding="utf-8")
    assert run(MIGRATIONS, str(other)).returncode == 1


# ---- deploy-guard.py (F-10, F-48, F-49) ---------------------------------------


def _json(tmp_path: Path, name: str, doc: object) -> str:
    path = tmp_path / name
    path.write_text(json.dumps(doc), encoding="utf-8")
    return str(path)


def test_active_version_picks_the_version_with_the_most_traffic(tmp_path: Path) -> None:
    doc = [
        {
            "id": "d",
            "versions": [
                {"version_id": V1, "percentage": 10},
                {"version_id": V2, "percentage": 90},
            ],
        }
    ]
    assert (
        run(GUARD, "active-version", _json(tmp_path, "s.json", doc)).stdout.strip()
        == V2
    )
    assert (
        run(
            GUARD,
            "active-version",
            _json(tmp_path, "t.json", {"versions": [{"version_id": V1}]}),
        ).stdout.strip()
        == V1
    )


def test_active_version_prints_nothing_for_junk(tmp_path: Path) -> None:
    empty = tmp_path / "e.json"
    empty.write_text("", encoding="utf-8")
    assert run(GUARD, "active-version", str(empty)).stdout.strip() == ""
    bad = _json(
        tmp_path, "b.json", {"versions": [{"version_id": "not-a-uuid; rm -rf"}]}
    )
    assert run(GUARD, "active-version", bad).stdout.strip() == ""


def test_link_ids_are_read_from_the_binding(tmp_path: Path) -> None:
    doc = {
        "resources": {
            "bindings": [
                {"type": "plain_text", "name": "LINK_IDS", "text": '["a","b"]'}
            ]
        }
    }
    assert (
        run(GUARD, "link-ids", _json(tmp_path, "v.json", doc)).stdout.strip()
        == '["a","b"]'
    )
    hostile = {"bindings": [{"name": "LINK_IDS", "text": '["a\\n::error::x"]'}]}
    assert (
        run(GUARD, "link-ids", _json(tmp_path, "h.json", hostile)).stdout.strip() == ""
    )


def test_union_keeps_old_ids_and_new_ones_and_honors_the_cap() -> None:
    result = run(GUARD, "union", '["old","both"]', '["both","new"]')
    assert result.stdout.strip() == '["old","both","new"]'
    many = json.dumps([f"a{i}" for i in range(150)], separators=(",", ":"))
    other = json.dumps([f"b{i}" for i in range(150)], separators=(",", ":"))
    assert run(GUARD, "union", many, other).returncode == 3
    assert run(GUARD, "union", '["BAD"]', "[]").returncode == 2


def test_owner_check_refuses_another_repository(tmp_path: Path) -> None:
    doc = [
        {"annotations": {"workers/message": "reach-around-owner=Someone/other run=1"}}
    ]
    path = _json(tmp_path, "l.json", doc)
    assert run(GUARD, "owner-check", path, "ChiefGyk3D/instance").returncode == 4
    assert run(GUARD, "owner-check", path, "Someone/other").returncode == 0
    assert (
        run(GUARD, "owner-check", str(tmp_path / "missing.json"), "a/b").returncode == 4
    )


# ---- the workflows (F-10, F-48, F-49) ------------------------------------------


def _steps(path: Path, job: str) -> list[dict[str, object]]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    return list(doc["jobs"][job]["steps"])


def _names(steps: list[dict[str, object]]) -> list[str]:
    return [str(s.get("name", "")) for s in steps]


def _index(steps: list[dict[str, object]], fragment: str) -> int:
    for i, step in enumerate(steps):
        if fragment in str(step.get("name", "")):
            return i
    raise AssertionError(f"no step named like {fragment!r}")


@pytest.mark.parametrize(
    "workflow,trigger",
    [("deploy-worker.yml", "workflow_call"), ("deploy-test.yml", "workflow_dispatch")],
)
def test_first_deploy_is_explicit_and_reads_fail_closed(
    workflow: str, trigger: str
) -> None:
    doc = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    spec = doc[True][trigger]["inputs"]["first_deploy"]
    assert spec["type"] == "boolean" and spec["default"] is False
    steps = _steps(WORKFLOWS / workflow, "deploy")
    read = steps[_index(steps, "Read the live Worker version")]
    record = steps[_index(steps, "Record the previous version")]
    assert "|| : >" not in str(read["run"])
    assert "deploy-status.failed" in str(read["run"])
    assert "inputs.first_deploy" in str(record["env"])
    assert '"$FIRST_DEPLOY" != true' in str(record["run"])
    assert '"$FIRST_DEPLOY" = true' in str(record["run"])
    assert "existing Worker with deployments" in str(record["run"])
    assert "no rollback is possible" in str(record["run"])


@pytest.mark.parametrize(
    "first,status,listing,failed,expected",
    [
        (
            "false",
            {"version_id": V1},
            [{"version_id": V1, "message": "reach-around-owner=a/b"}],
            False,
            0,
        ),
        ("false", {}, [], False, 1),
        ("false", {"version_id": V1}, [{"version_id": V1}], True, 1),
        ("true", {}, [], True, 0),
        ("true", {"version_id": V1}, [{"version_id": V1}], False, 1),
        ("true", {}, [{"version_id": V1}], False, 1),
    ],
)
def test_owner_gate_executes_fail_closed(
    tmp_path: Path,
    first: str,
    status: object,
    listing: object,
    failed: bool,
    expected: int,
) -> None:
    scripts = tmp_path / "engine" / ".github" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(GUARD, scripts / "deploy-guard.py")
    _json(tmp_path, "deploy-status.json", status)
    _json(tmp_path, "deploy-list.json", listing)
    if failed:
        (tmp_path / "deploy-status.failed").write_text("failed", encoding="utf-8")
    step = _steps(WORKFLOWS / "deploy-worker.yml", "deploy")
    command = str(step[_index(step, "Record the previous version")]["run"])
    result = subprocess.run(
        ["bash", "-e", "-c", command],
        cwd=tmp_path,
        env={
            **os.environ,
            "RUNNER_TEMP": str(tmp_path),
            "FIRST_DEPLOY": first,
            "REPOSITORY": "a/b",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    if first == "true" and expected == 0:
        assert "skips the owner check" in result.stdout
        assert (tmp_path / "previous-worker-version").read_text() == ""


def test_live_link_ids_and_manifest_fail_closed() -> None:
    steps = _steps(WORKFLOWS / "deploy-test.yml", "deploy")
    read = str(steps[_index(steps, "Read the live Worker link ids")]["run"])
    union = str(steps[_index(steps, "Widen the Worker")]["run"])
    assert "|| : >" not in read
    assert "manifest link_ids are missing" in union
    assert "parseable link ids" in union


def test_deploy_worker_records_probes_and_rolls_back_in_order() -> None:
    steps = _steps(WORKFLOWS / "deploy-worker.yml", "deploy")
    record = _index(steps, "Record the previous version")
    migrate = _index(steps, "Apply D1 migrations")
    deploy = _index(steps, "Deploy the Worker")
    probe = _index(steps, "Probe the deployed Worker")
    rollback = _index(steps, "Roll back the Worker")
    assert record < migrate < deploy < probe < rollback
    assert steps[rollback]["if"] and "failure()" in str(steps[rollback]["if"])
    assert "rollback" in str(steps[rollback]["run"])
    assert "ra-owner=" in json.dumps(steps[deploy])


@pytest.mark.parametrize("workflow", ["deploy-worker.yml", "deploy-test.yml"])
def test_the_migrations_are_applied_before_the_new_worker_is_deployed(
    workflow: str,
) -> None:
    # The Worker reads columns that migrations add (view_rollup_log.reroll_closed is
    # in the baseline today), so a Worker deployed ahead of its migration would fail
    # every rollup. Migrations are additive (see the check above): the old Worker keeps
    # working on the new schema, and this order is the guarantee.
    steps = _steps(WORKFLOWS / workflow, "deploy")
    assert _index(steps, "Apply D1 migrations") < _index(steps, "Deploy the Worker")


QUIET_SKIP = "${{ !inputs.quiet }}"


def _step_runs(step: dict[str, object], quiet: bool) -> bool:
    """Whether a step runs for this value of inputs.quiet. Only the two documented
    conditions are understood: anything else fails closed, so a new condition must
    teach this model what it means."""
    cond = step.get("if")
    if cond is None:
        return True
    if cond == QUIET_SKIP:
        return not quiet
    raise AssertionError(f"unmodeled step condition {cond!r}")


def _config_of(command: str) -> str:
    found = re.findall(r"--config\s+(\S+)", command)
    assert len(found) == 1, command
    return str(found[0])


def _assert_migration_covers_deploy(steps: list[dict[str, object]]) -> None:
    """The deploy step never runs without the migration step, except on the one
    documented path (quiet), where every job that could read the new schema is off."""
    migrate = steps[_index(steps, "Apply D1 migrations")]
    deploy = steps[_index(steps, "Deploy the Worker")]
    for quiet in (False, True):
        if not _step_runs(deploy, quiet) or _step_runs(migrate, quiet):
            continue
        assert quiet, "migrations skipped on a non-quiet deploy"
        generator = steps[_index(steps, "Write deploy config")]
        env = generator["env"]
        assert isinstance(env, dict)
        for kill in ("CLICKS_KILL", "VIEWS_KILL", "SCHEDULED_KILL"):
            assert "inputs.quiet" in str(env.get(kill)), kill
        assert "for name in CLICKS_KILL VIEWS_KILL SCHEDULED_KILL" in str(
            generator["run"]
        )


def _assert_deployed_config_has_the_migration(
    steps: list[dict[str, object]], root: Path
) -> None:
    """Resolve the config both commands name, find the step that writes it, and check
    the template that step copies and the substitutions it applies."""
    migrate = steps[_index(steps, "Apply D1 migrations")]
    deploy = steps[_index(steps, "Deploy the Worker")]
    mig_cmd = " ".join(str(migrate["run"]).split())
    dep_cmd = " ".join(str(deploy["run"]).split())
    config = _config_of(dep_cmd)
    assert _config_of(mig_cmd) == config
    assert "wrangler d1 migrations apply DB --remote" in mig_cmd
    assert "--local" not in mig_cmd
    gen_i = _index(steps, "Write deploy config")
    assert gen_i < _index(steps, "Apply D1 migrations")
    generator = steps[gen_i]
    assert generator["working-directory"] == deploy["working-directory"]
    assert migrate["working-directory"] == deploy["working-directory"]
    script = str(generator["run"])
    written = re.findall(
        r"(\S+\.toml)\s*>\s*" + re.escape(config) + r"(?:\s|$)", script
    )
    assert len(written) == 1, f"{config} is not written once by the generator step"
    template = root / "worker" / written[0]
    text = template.read_text(encoding="utf-8")
    # Only the database id is rewritten; the binding and the migrations directory come
    # through the copy untouched, so the template's values are the deployed ones.
    seds = re.findall(r'-e "s\|\^(\w+)', script)
    assert "database_id" in seds
    assert "binding" not in seds and "migrations_dir" not in seds
    text = re.sub(
        r'^database_id = "[^"]*"',
        'database_id = "11111111-2222-3333-4444-555555555555"',
        text,
        flags=re.M,
    )
    d1 = tomllib.loads(text)["d1_databases"]
    assert [d["binding"] for d in d1] == ["DB"]
    assert d1[0]["migrations_dir"] == "migrations"
    assert d1[0]["database_id"] == "11111111-2222-3333-4444-555555555555"
    migration = list(
        (root / "worker" / d1[0]["migrations_dir"]).glob("0001_baseline.sql")
    )
    assert len(migration) == 1
    assert "reroll_closed" in migration[0].read_text(encoding="utf-8")


def _real_steps(workflow: str) -> list[dict[str, object]]:
    return _steps(WORKFLOWS / workflow, "deploy")


@pytest.mark.parametrize("workflow", ["deploy-worker.yml", "deploy-test.yml"])
def test_the_migration_step_targets_the_database_the_worker_is_deployed_to(
    workflow: str,
) -> None:
    # Order alone is not enough: a migration step that targets another database or
    # config, drops --remote, runs from another directory or account would still pass.
    # The migration and the deploy must name the same generated config, and the template
    # that config is generated from must carry binding DB, the migrations directory and
    # the baseline migration (which carries reroll_closed, which the Worker's rollup
    # needs).
    steps = _real_steps(workflow)
    migrate = steps[_index(steps, "Apply D1 migrations")]
    deploy = steps[_index(steps, "Deploy the Worker")]
    m_env, d_env = migrate["env"], deploy["env"]
    assert isinstance(m_env, dict) and isinstance(d_env, dict)
    for key in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"):
        assert m_env[key] == d_env[key]
    _assert_deployed_config_has_the_migration(steps, ROOT)


@pytest.mark.parametrize("workflow", ["deploy-worker.yml", "deploy-test.yml"])
def test_the_deploy_never_runs_without_its_migration_except_when_quiet(
    workflow: str,
) -> None:
    _assert_migration_covers_deploy(_real_steps(workflow))


def test_a_conditional_migration_with_an_unconditional_deploy_is_refused() -> None:
    # Mutation: the migration is skipped on quiet but the quiet path does not turn the
    # scheduled jobs off, so the deploy would run without its migration.
    steps = copy.deepcopy(_real_steps("deploy-test.yml"))
    steps[_index(steps, "Apply D1 migrations")]["if"] = QUIET_SKIP
    with pytest.raises(AssertionError):
        _assert_migration_covers_deploy(steps)
    # Mutation: an unmodeled condition on the migration fails closed.
    steps = copy.deepcopy(_real_steps("deploy-worker.yml"))
    steps[_index(steps, "Apply D1 migrations")]["if"] = "${{ inputs.skip_migrations }}"
    with pytest.raises(AssertionError):
        _assert_migration_covers_deploy(steps)
    # Mutation: quiet no longer turns the scheduled jobs off.
    steps = copy.deepcopy(_real_steps("deploy-worker.yml"))
    gen = steps[_index(steps, "Write deploy config")]
    assert isinstance(gen["env"], dict)
    gen["env"]["SCHEDULED_KILL"] = "${{ inputs.scheduled_kill }}"
    with pytest.raises(AssertionError):
        _assert_migration_covers_deploy(steps)
    # A deploy that carries the same condition is fine.
    steps = copy.deepcopy(_real_steps("deploy-test.yml"))
    steps[_index(steps, "Apply D1 migrations")]["if"] = QUIET_SKIP
    steps[_index(steps, "Deploy the Worker")]["if"] = QUIET_SKIP
    _assert_migration_covers_deploy(steps)


def test_the_deployed_config_check_is_pointed_at_the_config_the_deploy_names(
    tmp_path: Path,
) -> None:
    # Revert proofs: the deploy names another config, the template loses its binding
    # or migrations directory, the generator rewrites the binding, or the baseline
    # is empty.
    base = _real_steps("deploy-worker.yml")
    _assert_deployed_config_has_the_migration(base, ROOT)

    steps = copy.deepcopy(base)
    deploy = steps[_index(steps, "Deploy the Worker")]
    deploy["run"] = str(deploy["run"]).replace(
        "--config wrangler.deploy.toml", "--config other.toml"
    )
    with pytest.raises(AssertionError):
        _assert_deployed_config_has_the_migration(steps, ROOT)

    steps = copy.deepcopy(base)
    gen = steps[_index(steps, "Write deploy config")]
    gen["run"] = str(gen["run"]).replace(
        '-e "s|^database_id',
        '-e "s|^binding = \\"DB\\"|binding = \\"X\\"|" -e "s|^database_id',
    )
    with pytest.raises(AssertionError):
        _assert_deployed_config_has_the_migration(steps, ROOT)

    for old, new in (
        ('binding = "DB"', 'binding = "OTHER"'),
        ('migrations_dir = "migrations"', 'migrations_dir = "elsewhere"'),
    ):
        root = tmp_path / new.split('"')[1]
        shutil.copytree(ROOT / "worker" / "migrations", root / "worker" / "migrations")
        text = (ROOT / "worker" / "wrangler.toml").read_text(encoding="utf-8")
        assert old in text
        (root / "worker" / "wrangler.toml").write_text(
            text.replace(old, new), encoding="utf-8"
        )
        with pytest.raises((AssertionError, KeyError)):
            _assert_deployed_config_has_the_migration(base, root)

    root = tmp_path / "empty_baseline"
    shutil.copytree(ROOT / "worker" / "migrations", root / "worker" / "migrations")
    shutil.copy(ROOT / "worker" / "wrangler.toml", root / "worker" / "wrangler.toml")
    for f in (root / "worker" / "migrations").glob("0001_baseline.sql"):
        f.write_text("-- nothing\n", encoding="utf-8")
    with pytest.raises(AssertionError):
        _assert_deployed_config_has_the_migration(base, root)


def test_deploy_test_widens_before_pages_and_narrows_after() -> None:
    steps = _steps(WORKFLOWS / "deploy-test.yml", "deploy")
    widen = _index(steps, "(phase 1)")
    worker = _index(steps, "Deploy the Worker")
    pages = _index(steps, "Publish the site to Pages")
    narrow = _index(steps, "(phase 2)")
    assert widen < worker < pages < narrow
    assert "final.toml" in str(steps[narrow]["run"])
    assert _index(steps, "Roll back the Worker") > worker


def test_ci_runs_the_migration_check() -> None:
    assert "check-migrations.py" in (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")


# ---- engine release manifest (F-11) and deploy-local checks (F-60) --------------


def _instance(tmp_path: Path) -> Path:
    root = tmp_path / "inst"
    shutil.copytree(INSTANCE / "scripts", root / "scripts")
    shutil.copy(INSTANCE / "engine.lock", root / "engine.lock")
    shutil.copy(INSTANCE / "engine.release.json", root / "engine.release.json")
    return root


def _release(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(root / "scripts" / "read-lock.sh"), "--release"],
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_shipped_release_manifest_matches_the_shipped_lock(tmp_path: Path) -> None:
    result = _release(_instance(tmp_path))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("commit", "0" * 40),
        ("repo", "Someone/Else"),
        ("tag", "v9.9.9"),
        ("image", "ghcr.io/chiefgyk3d/reach-around:0.2.0@sha256:" + "1" * 64),
    ],
)
def test_a_mixed_release_is_refused(tmp_path: Path, field: str, value: str) -> None:
    root = _instance(tmp_path)
    path = root / "engine.release.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc[field] = value
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert _release(root).returncode == 1


def test_an_image_from_another_release_is_refused(tmp_path: Path) -> None:
    root = _instance(tmp_path)
    lock = root / "engine.lock"
    text = lock.read_text(encoding="utf-8").replace(
        "reach-around:0.3.0-rc.19@", "reach-around:0.3.0@"
    )
    lock.write_text(text, encoding="utf-8")
    path = root / "engine.release.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["image"] = doc["image"].replace(
        "reach-around:0.3.0-rc.19@", "reach-around:0.3.0@"
    )
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert _release(root).returncode == 1  # the image tag and the ref comment disagree


def test_a_missing_manifest_is_refused(tmp_path: Path) -> None:
    root = _instance(tmp_path)
    (root / "engine.release.json").unlink()
    assert _release(root).returncode == 1


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.test",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.test",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


def _deploy_local_fixture(
    tmp_path: Path, remote: str, pins: str = "write"
) -> tuple[Path, Path, subprocess.CompletedProcess[str]]:
    engine = tmp_path / "engine"
    (engine / "worker" / "migrations").mkdir(parents=True)
    src = engine / "worker" / "src"
    src.mkdir()
    for directory in (engine, engine / "worker", src, engine / "worker" / "migrations"):
        directory.chmod(0o755)
    entry = src / "index.ts"
    entry.write_text("export {};\n", encoding="utf-8")
    entry.chmod(0o644)
    # The migrations must end where the shipped manifest says, whatever it is now.
    schema = json.loads((INSTANCE / "engine.release.json").read_text("utf-8"))[
        "d1_schema"
    ]
    (engine / "worker" / "migrations" / f"{schema}_x.sql").write_text(
        "select 1;", encoding="utf-8"
    )
    (engine / "worker" / "wrangler.toml").write_text("name = 'x'\n", encoding="utf-8")
    _git(engine, "init", "-q")
    _git(engine, "add", "-A")
    _git(engine, "commit", "-q", "-m", "x")
    _git(engine, "tag", "v0.3.0-rc.19")
    commit = _git(engine, "rev-parse", "HEAD")
    _git(engine, "remote", "add", "origin", remote)
    root = _instance(tmp_path)
    lock = root / "engine.lock"
    lines = [
        (
            line
            if not line.startswith("ENGINE_REF=")
            else f"ENGINE_REF={commit} # v0.3.0-rc.19"
        )
        for line in lock.read_text(encoding="utf-8").splitlines()
    ]
    lock.write_text("\n".join(lines) + "\n", encoding="utf-8")
    manifest = root / "engine.release.json"
    doc = json.loads(manifest.read_text(encoding="utf-8"))
    doc["commit"] = commit
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    (tmp_path / "priv").mkdir()
    settings = tmp_path / "settings.env"
    settings.write_text(
        f"ENGINE_DIR={engine}\nPRIVATE_DIR={tmp_path / 'priv'}\n"
        "CLOUDFLARE_ACCOUNT_ID=" + "0" * 32 + "\nPAGES_PROJECT=p\n"
        "D1_DATABASE_ID=00000000-0000-0000-0000-000000000000\nRATELIMIT_NAMESPACE_ID=1001\n"
        "SITE_HOST=links.example.invalid\nDOPPLER_PROJECT=p\n",
        encoding="utf-8",
    )
    settings.chmod(0o600)
    tools = tmp_path / "deploy-tools"
    tools.mkdir(mode=0o755)
    tools.chmod(0o755)
    for name in ("jq", "npx", "npm", "doppler", "node"):
        stub = tools / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    if pins == "write":
        (root / "scripts" / "tool-pins.sha256").write_text(
            "".join(
                f"{hashlib.sha256((tools / n).read_bytes()).hexdigest()}  {n}\n"
                for n in ("jq", "npx", "npm", "doppler", "node")
            ),
            encoding="utf-8",
        )
        (root / "scripts" / "tool-pins.sha256").chmod(0o644)
    result = subprocess.run(
        ["bash", str(root / "scripts" / "deploy-local.sh"), "--dry-run", str(settings)],
        env={**os.environ, "PATH": f"{tools}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    return engine, root, result


def test_deploy_local_refuses_a_checkout_of_another_repository(
    tools_base: Path,
) -> None:
    _, _, result = _deploy_local_fixture(
        tools_base, "https://github.com/Someone/fork.git"
    )
    assert result.returncode == 1
    assert "no remote of ENGINE_DIR" in result.stderr


def test_deploy_local_accepts_the_named_repository_past_the_pin_checks(
    tools_base: Path,
) -> None:
    _, _, result = _deploy_local_fixture(
        tools_base, "git@github.com:chiefgyk3d/reach-around.git"
    )
    # It gets past every pin check; the build that follows needs a container runtime.
    assert "no remote of ENGINE_DIR" not in result.stderr
    assert "do not describe one release" not in result.stderr
    assert "tag v0.3.0-rc.19" not in result.stderr
    assert "migrations end" not in result.stderr
    assert "tool digests" not in result.stderr


def test_deploy_local_refuses_tools_without_a_pin_file(tools_base: Path) -> None:
    _, _, result = _deploy_local_fixture(
        tools_base, "git@github.com:chiefgyk3d/reach-around.git", pins="none"
    )
    assert result.returncode == 1
    assert "cannot read pin file" in result.stderr
    assert "tool digests do not match" in result.stderr


# ---- refresh-counts.sh deadline (F-59) -----------------------------------------


def test_refresh_counts_has_a_hard_deadline_and_refuses_a_larger_one() -> None:
    text = (INSTANCE / "scripts" / "refresh-counts.sh").read_text(encoding="utf-8")
    assert "timeout --kill-after=20" in text
    assert "${refresh_limit[@]+" in text
    assert "REFRESH_TIMEOUT_SECONDS" in text
    result = subprocess.run(
        ["bash", str(INSTANCE / "scripts" / "refresh-counts.sh")],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "REFRESH_TIMEOUT_SECONDS": "9999"},
        cwd=INSTANCE,
    )
    assert result.returncode == 2
    assert "REFRESH_TIMEOUT_SECONDS must be digits, 30 to 480" in result.stderr


# ---- release tag grammar: vX.Y.Z or vX.Y.Z-rc.N, nothing else (#694) ----------


TAG_REFUSED = "engine.release.json does not match engine.lock: tag has the wrong shape"


def _with_tag(root: Path, tag: str) -> None:
    """Make the manifest, the lock comment and the image tag all name `tag`."""
    path = root / "engine.release.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    old_image_tag = doc["image"].split(":", 1)[1].split("@", 1)[0]
    doc["tag"] = tag
    doc["image"] = doc["image"].replace(f":{old_image_tag}@", f":{tag[1:]}@")
    path.write_text(json.dumps(doc), encoding="utf-8")
    lock = root / "engine.lock"
    text = lock.read_text(encoding="utf-8")
    text = text.replace(f":{old_image_tag}@", f":{tag[1:]}@")
    text = re.sub(r"(ENGINE_REF=[0-9a-f]{40} # )\S+", rf"\g<1>{tag}", text)
    lock.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("tag", ["v0.3.0-rc.6", "v1.2.3", "v10.20.30-rc.12"])
def test_release_tags_of_the_allowed_grammar_are_accepted(
    tmp_path: Path, tag: str
) -> None:
    root = _instance(tmp_path)
    _with_tag(root, tag)
    result = _release(root)
    assert result.returncode == 0, result.stderr
    assert tag in result.stdout


@pytest.mark.parametrize(
    "tag",
    [
        "v1.2",
        "v1.2.3-rc",
        "v1.2.3-rc.",
        "v1.2.3-rc.x",
        "v1.2.3-beta.1",
        "v1.2.3-alpha",
        "v1.2.3-rc.1.2",
        "v1.2.3-rc.1-rc.2",
        "v1.2.3-rcx.1",
        "v1.2.3-rc.1x",
        "v1.2.3+build",
        "vv1.2.3",
        "v1.2.3.4",
        "v1.2.3-RC.1",
        "1.2.3",
        "v1.2.3;id",
        "v1.2.3$(id)",
        "v1.2.3`id`",
        "v1.2.3|x",
        " v1.2.3",
        "v1.2.3 ",
        "v1.2.3\n",
        "v1.2.3\nv4.5.6",
        "v1.2.3-rc.1\n",
        "../v1.2.3",
        "/etc/passwd",
        "v1.2.3/../x",
        "",
    ],
)
def test_release_tags_outside_the_grammar_are_refused(tmp_path: Path, tag: str) -> None:
    root = _instance(tmp_path)
    path = root / "engine.release.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["tag"] = tag
    path.write_text(json.dumps(doc), encoding="utf-8")
    result = _release(root)
    assert result.returncode == 1, result.stdout
    # the grammar check itself refused it (not another check, not a missing tag)
    assert TAG_REFUSED in result.stderr, result.stderr


@pytest.mark.parametrize(
    "tag",
    [
        "v0.3.0-rc.6-x",
        "v0.3.0-RC.6",
        "v0.3.0-rc.6/x",
        "v0.3.0-rc.6/../x",
        "v0.3.0-rc.6 x",
        "v0.3.0-rc.6 ",
        "v0.3.0-rc.6\n",
        "v0.3.0-rc.6\nv9.9.9",
        "v0.3.0-rc.6;id",
    ],
)
def test_a_malformed_tag_repeated_in_every_pin_is_refused_by_the_parser(
    tmp_path: Path, tag: str
) -> None:
    """The same bad tag in manifest, image and lock comment: only the grammar
    can refuse it (the three values agree, so no mismatch check can)."""
    root = _instance(tmp_path)
    _with_tag(root, tag)
    result = _release(root)
    assert result.returncode == 1, result.stdout
    assert TAG_REFUSED in result.stderr, result.stderr


# Each loosened grammar below must let at least one of the refused tags through:
# that is what makes the refusal tests depend on the anchored grammar line.
LOOSER_GRAMMARS = {
    "no end anchor": ("(-rc\\.[0-9]+)?$'", "(-rc\\.[0-9]+)?'"),
    "any suffix": ("(-rc\\.[0-9]+)?$'", "(-[a-z0-9.]+)?$'"),
    "repeated suffix": ("(-rc\\.[0-9]+)?$'", "(-rc\\.[0-9]+)*$'"),
    "digits or dots": ("[0-9]+\\.[0-9]+\\.[0-9]+", "[0-9.]+"),
    "no start anchor": ("tag_re='^v", "tag_re='v"),
}
REFUSED_BY_THE_GRAMMAR = [
    "v1.2.3-rc.1.2",
    "v1.2.3-rc.1-rc.2",
    "v1.2.3-rcx.1",
    "v1.2.3-rc.1x",
    "v1.2.3+build",
    "vv1.2.3",
    "v1.2.3.4",
    "v1.2.3-beta.1",
]


@pytest.mark.parametrize("label", sorted(LOOSER_GRAMMARS))
def test_the_malformed_tag_cases_fail_when_the_grammar_is_loosened(
    tmp_path: Path, label: str
) -> None:
    old, new = LOOSER_GRAMMARS[label]
    accepted = []
    for index, tag in enumerate(REFUSED_BY_THE_GRAMMAR):
        root = _instance(tmp_path / f"probe-{index}")
        script = root / "scripts" / "read-lock.sh"
        text = script.read_text(encoding="utf-8")
        line = next(ln for ln in text.splitlines() if ln.startswith("  tag_re="))
        assert old in line, label
        text = text.replace(line, line.replace(old, new, 1))
        # the lock comment has its own strict pattern; set it aside so the
        # manifest grammar is the only guard under test
        comment = next(ln for ln in text.splitlines() if ln.startswith("  l_tag="))
        text = text.replace(comment, '  l_tag="$m_tag"')
        script.write_text(text, encoding="utf-8")
        _with_tag(root, tag)
        if _release(root).returncode == 0:
            accepted.append(tag)
    assert accepted, label


@pytest.mark.parametrize(
    "comment", ["v0.3.0-rc.6x", "v0.3.0-rc", "v0.3.0-beta.1", "v0.3", "0.3.0-rc.6"]
)
def test_a_lock_comment_outside_the_grammar_is_not_the_manifest_tag(
    tmp_path: Path, comment: str
) -> None:
    root = _instance(tmp_path)
    lock = root / "engine.lock"
    text = lock.read_text(encoding="utf-8")
    changed = re.sub(r"(ENGINE_REF=[0-9a-f]{40} # )\S+", rf"\g<1>{comment}", text)
    assert changed != text
    lock.write_text(changed, encoding="utf-8")
    result = _release(root)
    assert result.returncode == 1, result.stdout
    assert "the tag comment on ENGINE_REF is not" in result.stderr, result.stderr


@pytest.mark.parametrize("workflow", ["deploy-worker.yml", "deploy-test.yml"])
def test_post_deploy_probe_requires_a_configured_route(workflow: str) -> None:
    steps = _steps(WORKFLOWS / workflow, "deploy")
    probe = steps[_index(steps, "Probe the deployed Worker")]
    zone = "inputs.zone_name" if workflow == "deploy-worker.yml" else "vars.ZONE_NAME"
    assert probe["if"] == f"${{{{ {zone} != '' }}}}"
    assert "SITE_HOST" in str(probe["env"])
    assert "/e/deploy-probe" in str(probe["run"])


@pytest.mark.parametrize("workflow", ["deploy-worker.yml", "deploy-test.yml"])
def test_no_route_warns_that_probe_and_rollback_are_unavailable(workflow: str) -> None:
    steps = _steps(WORKFLOWS / workflow, "deploy")
    warning = steps[_index(steps, "Warn when no Worker route is configured")]
    zone = "inputs.zone_name" if workflow == "deploy-worker.yml" else "vars.ZONE_NAME"
    assert warning["if"] == f"${{{{ {zone} == '' }}}}"
    assert "::warning::No route is configured" in str(warning["run"])
    assert "Worker serves nothing on the site host" in str(warning["run"])
    assert (
        "post-deploy verification and automatic rollback on probe failure "
        "are not available" in str(warning["run"])
    )


@pytest.mark.parametrize(
    "status,body,accepted",
    [
        ("404", '{"success":false,"errors":[{"code":10007}]}', True),
        ("404", '{"success":false,"errors":[]}', False),
        ("200", '{"success":false,"errors":[{"code":10007}]}', False),
        ("403", "{}", False),
        ("500", "{}", False),
        ("404", "", False),
        ("404", "garbage", False),
        ("404", '{"success":true,"errors":[{"code":10007}]}', False),
    ],
)
def test_first_deploy_check(
    tmp_path: Path, status: str, body: str, accepted: bool
) -> None:
    path = tmp_path / "body.json"
    path.write_text(body)
    assert (
        run(GUARD, "first-deploy-check", status, str(path)).returncode == 0
    ) == accepted


@pytest.mark.parametrize(
    "messages,accepted",
    [
        (["plain deployment"], False),
        (["reach-around-owner=a/b"], True),
        (["reach-around-owner=a/b", "reach-around-owner=c/d"], False),
        (["reach-around-owner=c/d"], False),
    ],
)
def test_owner_tags_required(
    tmp_path: Path, messages: list[str], accepted: bool
) -> None:
    path = _json(tmp_path, "owners.json", messages)
    assert (run(GUARD, "owner-check", path, "a/b").returncode == 0) == accepted


@pytest.mark.parametrize(
    "pattern,accepted",
    [
        ("example.com/e/*", True),
        ("example.com/*", True),
        ("example.com/e/c/*", False),
        ("example.com/e/deploy-probe/", False),
        ("example.com/e/deploy-probe", True),
        ("example.com/E/*", False),
    ],
)
def test_route_covers_probe(pattern: str, accepted: bool) -> None:
    assert (
        run(GUARD, "route-check", pattern, "example.com").returncode == 0
    ) == accepted


def test_owner_check_refuses_malformed_json(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text("{broken", encoding="utf-8")
    assert run(GUARD, "owner-check", str(path), "a/b").returncode == 4


def test_owner_hash_shell_and_guard_vector(tmp_path: Path) -> None:
    import hashlib
    import subprocess

    repo = "ChiefGyk3D/reach-around-instance"
    shell = subprocess.run(
        ["bash", "-c", 'printf %s "$1" | sha256sum', "_", repo],
        check=True,
        capture_output=True,
        text=True,
    ).stdout[:16]
    assert shell == hashlib.sha256(repo.encode()).hexdigest()[:16] == "b3c2bfa31fcf5acd"
    path = _json(tmp_path, "hash.json", [f"ra-owner={shell} run=123"])
    assert run(GUARD, "owner-check", path, repo).returncode == 0
    assert run(GUARD, "owner-check", path, "ChiefGyk3D/other").returncode == 4


@pytest.mark.parametrize(
    "messages,accepted",
    [
        (["reach-around-owner=ChiefGyk3D/reach-around-instance run=1"], True),
        (["reach-around-owner=ChiefGyk3D/reach-around-inst..."], False),
        (["reach-around-owner=ChiefGyk3D/other-repository..."], False),
        (["reach-around-owner=ChiefGyk3D/reach..."], False),
        (["reach-around-owner=ChiefGyk3D/reach-around-inst"], False),
        (
            ["reach-around-owner=ChiefGyk3D/reach-around-inst..."] * 9
            + ["reach-around-owner=Someone/other"],
            False,
        ),
    ],
)
def test_owner_legacy_transition(
    tmp_path: Path, messages: list[str], accepted: bool
) -> None:
    path = _json(tmp_path, "transition.json", messages)
    assert (
        run(GUARD, "owner-check", path, "ChiefGyk3D/reach-around-instance").returncode
        == 0
    ) == accepted


@pytest.mark.parametrize(
    "message",
    [
        "ra-owner=attacker",
        "ra-owner=b3c2bfa31fcf5acd,",
        "ra-owner=b3c2bfa31fcf5ac",
        "ra-owner=B3C2BFA31FCF5ACD",
        "ra-owner=b3c2bfa31fcf5acd reach-around-owner=Someone/other",
    ],
)
def test_owner_malformed_marker_refused_with_valid_history(
    tmp_path: Path, message: str
) -> None:
    path = _json(
        tmp_path, "malformed.json", [message, "ra-owner=b3c2bfa31fcf5acd run=1"]
    )
    result = run(GUARD, "owner-check", path, "ChiefGyk3D/reach-around-instance")
    assert result.returncode == 4
    assert "adoption is a deliberate manual step" in result.stdout


def test_truncated_legacy_requires_manual_adoption_for_prefix_siblings(
    tmp_path: Path,
) -> None:
    path = _json(
        tmp_path,
        "truncated.json",
        ["reach-around-owner=ChiefGyk3D/reach-around-inst..."],
    )
    for repo in (
        "ChiefGyk3D/reach-around-instance",
        "ChiefGyk3D/reach-around-instance-sibling",
    ):
        result = run(GUARD, "owner-check", path, repo)
        assert result.returncode == 4
        assert "adoption is a deliberate manual step" in result.stdout


@pytest.mark.parametrize(
    "messages,expected",
    [
        (
            [
                "ra-owner=b3c2bfa31fcf5acd run=adopt",
                "reach-around-owner=ChiefGyk3D/reach-around-inst...",
            ],
            0,
        ),
        (
            [
                "reach-around-owner=ChiefGyk3D/reach-around-inst...",
                "ra-owner=b3c2bfa31fcf5acd run=adopt",
            ],
            0,  # order independent (#1184): wrangler lists oldest first
        ),
        (
            [
                "ra-owner=0000000000000000",
                "reach-around-owner=ChiefGyk3D/reach-around-inst...",
            ],
            4,
        ),
        (["ra-owner=b3c2bfa31fcf5acd", "ra-owner=bad"], 4),
        (
            [
                "ra-owner=b3c2bfa31fcf5acd",
                "reach-around-owner=ChiefGyk3D/reach-around-inst...",
                "reach-around-owner=ChiefGyk3D/reach-around-inst...",
            ],
            0,
        ),
        (["ra-owner=b3c2bfa31fcf5acd", "reach-around-owner=bad... trailing"], 4),
    ],
)
def test_adoption_only_exempts_older_truncated_legacy(
    tmp_path: Path, messages: list[str], expected: int
) -> None:
    path = _json(tmp_path, "adoption.json", messages)
    assert (
        run(GUARD, "owner-check", path, "ChiefGyk3D/reach-around-instance").returncode
        == expected
    )


@pytest.mark.parametrize(
    "message,expected",
    [
        ("extra-owner=b3c2bfa31fcf5acd run=1", 4),
        ("xra-owner=b3c2bfa31fcf5acd", 4),
        ("prefix ra-owner=b3c2bfa31fcf5acd", 0),
        ("prefix\tra-owner=b3c2bfa31fcf5acd", 0),
        ("xreach-around-owner=ChiefGyk3D/reach-around-instance", 4),
        ("prefix reach-around-owner=ChiefGyk3D/reach-around-instance", 0),
        ("prefix\treach-around-owner=ChiefGyk3D/reach-around-instance", 0),
    ],
)
def test_owner_marker_left_boundary(
    tmp_path: Path, message: str, expected: int
) -> None:
    path = _json(tmp_path, "boundary.json", [message])
    assert (
        run(GUARD, "owner-check", path, "ChiefGyk3D/reach-around-instance").returncode
        == expected
    )


# Issue #1181: dispatch-only adoption of a Worker whose only owner tags are
# truncated legacy tags.
@pytest.mark.parametrize(
    "event,adopt,first,expected",
    [
        ("workflow_dispatch", "true", "false", 0),
        ("workflow_dispatch", "true", "", 0),
        ("schedule", "true", "false", 4),
        ("schedule", "", "", 4),
        ("push", "true", "false", 4),
        ("workflow_dispatch", "true", "true", 4),
        ("workflow_dispatch", "false", "false", 4),
        ("workflow_dispatch", "", "false", 4),
        ("workflow_dispatch", "TRUE", "false", 4),
    ],
)
def test_adopt_check_dispatch_only(
    event: str, adopt: str, first: str, expected: int
) -> None:
    assert run(GUARD, "adopt-check", event, adopt, first).returncode == expected


def test_adopt_check_bad_arguments() -> None:
    assert run(GUARD, "adopt-check", "workflow_dispatch", "true").returncode == 2


@pytest.mark.parametrize(
    "messages,adopt_ok,normal_ok",
    [
        (["reach-around-owner=a/b..."], True, False),
        (["plain deployment"], True, False),
        (["ra-owner=0123456789abcdef"], False, False),
        (["reach-around-owner=c/d"], False, False),
        (["reach-around-owner=a/b"], True, True),
    ],
)
def test_owner_check_adopt_skips_only_missing_ownership(
    tmp_path: Path, messages: list[str], adopt_ok: bool, normal_ok: bool
) -> None:
    path = _json(tmp_path, "owners.json", messages)
    assert (run(GUARD, "owner-check", path, "a/b").returncode == 0) == normal_ok
    assert (
        run(GUARD, "owner-check", path, "a/b", "--adopt").returncode == 0
    ) == adopt_ok


def test_adopt_hash_uses_exact_repository_string(tmp_path: Path) -> None:
    repo = "ChiefGyk3D/Reach-Around"
    shell = subprocess.run(
        ["bash", "-c", 'h=$(printf %s "$R" | sha256sum); printf %s "${h:0:16}"'],
        capture_output=True,
        text=True,
        env={"R": repo, "PATH": os.environ["PATH"]},
        check=True,
    ).stdout
    good = _json(tmp_path, "g.json", [f"ra-owner={shell} run=adopt"])
    assert run(GUARD, "owner-check", good, repo).returncode == 0
    # A different case or a trailing newline is a different repository string.
    assert run(GUARD, "owner-check", good, repo.lower()).returncode == 4


def test_adopt_input_and_steps_in_deploy_test_workflow() -> None:
    path = WORKFLOWS / "deploy-test.yml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    spec = doc[True]["workflow_dispatch"]["inputs"]["adopt"]
    assert spec["type"] == "boolean" and spec["default"] is False
    assert "adopt" not in str(doc[True].get("schedule"))
    steps = _steps(path, "deploy")
    record = steps[_index(steps, "Record the previous version")]
    assert "inputs.adopt" in str(record["env"])
    assert "github.event_name" in str(record["env"])
    assert "adopt-check" in str(record["run"])
    assert "owner-check" in str(record["run"]) and "--adopt" in str(record["run"])
    deploy = steps[_index(steps, "Deploy the Worker")]
    assert "run=adopt" in str(deploy["run"])
    # Same protection as the normal deploy: one job, environment and permissions.
    job = doc["jobs"]["deploy"]
    assert job["environment"] == "test"
    assert job["permissions"] == {"contents": "read", "id-token": "write"}


@pytest.mark.parametrize(
    "messages,adopt_ok",
    [
        (["reach-around-owner=OtherOrg/foreign-repositor..."], False),
        (["reach-around-owner=a/..."], True),
        (["reach-around-owner=a/b..."], True),
        (["reach-around-owner=A/b..."], False),
        (
            [
                "reach-around-owner=OtherOrg/foreign-repositor...",
                "reach-around-owner=a/...",
            ],
            False,
        ),
    ],
)
def test_owner_check_adopt_truncated_tag_must_be_repo_prefix(
    tmp_path: Path, messages: list[str], adopt_ok: bool
) -> None:
    path = _json(tmp_path, "t.json", messages)
    assert (
        run(GUARD, "owner-check", path, "a/bcd", "--adopt").returncode == 0
    ) == adopt_ok


@pytest.mark.parametrize(
    "event,adopt", [("schedule", ""), ("workflow_dispatch", "false")]
)
def test_adopt_check_is_silent_on_ordinary_runs(event: str, adopt: str) -> None:
    result = run(GUARD, "adopt-check", event, adopt, "false")
    assert result.returncode == 4
    assert "::error::" not in result.stdout + result.stderr


def test_adopt_accepts_ambiguous_own_prefix_only_with_adopt(tmp_path: Path) -> None:
    # "Acme/app..." could be a cut "Acme/app2"; adopt is a deliberate dispatch.
    path = _json(tmp_path, "amb.json", ["reach-around-owner=Acme/app..."])
    assert run(GUARD, "owner-check", path, "Acme/app", "--adopt").returncode == 0
    assert run(GUARD, "owner-check", path, "Acme/app").returncode == 4


def test_record_step_refuses_first_deploy_with_adopt_first() -> None:
    steps = _steps(WORKFLOWS / "deploy-test.yml", "deploy")
    run_text = str(steps[_index(steps, "Record the previous version")]["run"])
    guard = run_text.index('[ "$FIRST_DEPLOY" = true ] && [ "$ADOPT" = true ]')
    assert "::error::" in run_text[guard : guard + 400]
    assert "exit 1" in run_text[guard : guard + 400]
    assert guard < run_text.index("active-version")


# Issue #1184: the deployments list order must not matter.
REPO_1184 = "ChiefGyk3D/reach-around-instance"
TRUNC_1184 = "reach-around-owner=ChiefGyk3D/reach-around-inst..."
HASH_1184 = "ra-owner=b3c2bfa31fcf5acd run=adopt"


def test_real_wrangler_list_oldest_first_is_accepted() -> None:
    fixture = ROOT / "tests" / "fixtures" / "worker_deploy"
    fixture = fixture / "staging-deployments-oldest-first.json"
    doc = json.loads(fixture.read_text(encoding="utf-8"))
    assert [d["annotations"]["workers/message"] for d in doc] == [
        TRUNC_1184,
        HASH_1184,
    ]
    assert run(GUARD, "owner-check", str(fixture), REPO_1184).returncode == 0
    assert run(GUARD, "owner-check", str(fixture), "ChiefGyk3D/other").returncode == 4


@pytest.mark.parametrize(
    "messages,expected",
    [
        ([TRUNC_1184, HASH_1184], 0),
        ([HASH_1184, TRUNC_1184], 0),
        ([TRUNC_1184, f"reach-around-owner={REPO_1184} run=1"], 0),
        ([f"reach-around-owner={REPO_1184}", TRUNC_1184], 0),
        # a foreign full tag anywhere still refuses
        ([TRUNC_1184, HASH_1184, "ra-owner=0000000000000000"], 4),
        (["ra-owner=0000000000000000", TRUNC_1184, HASH_1184], 4),
        ([TRUNC_1184, HASH_1184, "reach-around-owner=Someone/other"], 4),
        # a foreign truncated tag refuses even with a matching full tag
        (["reach-around-owner=Someone/other-repositor...", HASH_1184], 4),
        ([HASH_1184, "reach-around-owner=Someone/other-repositor..."], 4),
        # wrong case is not a prefix
        (["reach-around-owner=chiefgyk3d/reach-around-inst...", HASH_1184], 4),
        # no matching full tag: refused without --adopt, in both orders
        ([TRUNC_1184], 4),
        ([TRUNC_1184, "ra-owner=0000000000000000"], 4),
        # multiple markers in one message, malformed markers
        ([TRUNC_1184, f"{HASH_1184} reach-around-owner=Someone/other"], 4),
        ([TRUNC_1184, HASH_1184, "ra-owner=bad"], 4),
        ([TRUNC_1184, HASH_1184, "reach-around-owner=bad... trailing"], 4),
    ],
)
def test_owner_check_is_independent_of_list_order(
    tmp_path: Path, messages: list[str], expected: int
) -> None:
    path = _json(tmp_path, "order.json", messages)
    assert run(GUARD, "owner-check", path, REPO_1184).returncode == expected


def test_adopt_still_accepts_truncated_only_and_refuses_foreign(
    tmp_path: Path,
) -> None:
    only = _json(tmp_path, "only.json", [TRUNC_1184])
    assert run(GUARD, "owner-check", only, REPO_1184, "--adopt").returncode == 0
    foreign = _json(tmp_path, "foreign.json", [TRUNC_1184, "ra-owner=0000000000000000"])
    assert run(GUARD, "owner-check", foreign, REPO_1184, "--adopt").returncode == 4


def test_sibling_sharing_a_truncated_prefix_is_a_known_residual(
    tmp_path: Path,
) -> None:
    # KNOWN RESIDUAL (accepted, #1184): "Acme/application..." cannot be told
    # from a cut "Acme/application-evil", so with a matching full tag in the
    # list it passes. Truncated tags are a legacy format; the guard is an
    # accident guard, not authentication.
    repo = "Acme/application"
    shell = hashlib.sha256(repo.encode()).hexdigest()[:16]
    ambiguous = _json(
        tmp_path,
        "residual.json",
        [f"ra-owner={shell}", "reach-around-owner=Acme/application..."],
    )
    assert run(GUARD, "owner-check", ambiguous, repo).returncode == 0
    # An unambiguous foreign prefix still refuses.
    foreign = _json(
        tmp_path,
        "foreign-prefix.json",
        [f"ra-owner={shell}", "reach-around-owner=Acme/other-applicat..."],
    )
    assert run(GUARD, "owner-check", foreign, repo).returncode == 4
