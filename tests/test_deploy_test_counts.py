# SPDX-License-Identifier: Apache-2.0
"""deploy-test.yml refreshes follower counts before every build (issue #288):
a daily schedule, a keys-only step in a job that cannot write, the numbers file
handed to the build as data, and the script that does the work."""

from __future__ import annotations

import ast
import json
import re
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from harden_runner import HARDEN_RUNNER

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-test.yml"
SCRIPT = ROOT / ".github" / "scripts" / "test-counts.py"
EGRESS_SCRIPT = ROOT / ".github" / "scripts" / "counts-egress-hosts.py"
KEYS = {
    "YOUTUBE_API_KEY",
    "YOUTUBE_USERNAME",
    "TWITCH_CLIENT_ID",
    "TWITCH_CLIENT_SECRET",
}
DOPPLER_STEP = "Fetch count-source keys from Doppler"
REFRESH_STEP = "Refresh the counts"


def load() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return data


def jobs() -> dict[str, Any]:
    result: dict[str, Any] = load()["jobs"]
    return result


def key_holders(all_jobs: dict[str, Any]) -> list[tuple[str, str]]:
    """(job, step name) of every step that mentions a counts key."""
    return [
        (job_name, s["name"])
        for job_name, job in all_jobs.items()
        for s in job["steps"]
        if any(key in yaml.safe_dump(s.get("env", {})) for key in KEYS)
    ]


# ---- the workflow ---------------------------------------------------------


def test_the_workflow_runs_daily_and_by_hand() -> None:
    data: dict[Any, Any] = load()
    triggers: dict[str, Any] = data.get("on") or data[True]
    assert "workflow_dispatch" in triggers
    crons = [item["cron"] for item in triggers["schedule"]]
    assert len(crons) == 1
    minute, hour, dom, month, dow = crons[0].split()
    assert (dom, month, dow) == ("*", "*", "*")
    assert minute.isdigit() and hour.isdigit() and minute not in ("0", "00")
    for bad in ("push", "pull_request", "pull_request_target", "workflow_run"):
        assert bad not in triggers


def test_a_counts_job_runs_before_the_build_and_cannot_write() -> None:
    assert "counts" in jobs()
    counts = jobs()["counts"]
    # id-token is for the optional Doppler OIDC login; nothing here can write.
    assert counts["permissions"] == {"contents": "read", "id-token": "write"}
    assert "github.ref == 'refs/heads/main'" in counts["if"]
    assert "env" not in counts  # no job-level env, on purpose
    assert "counts" in jobs()["build"]["needs"]
    assert "id-token" not in yaml.safe_dump(jobs()["build"])


def dispatch_inputs() -> dict[str, Any]:
    data: dict[Any, Any] = load()
    triggers: dict[str, Any] = data.get("on") or data[True]
    inputs: dict[str, Any] = triggers["workflow_dispatch"]["inputs"]
    return inputs


def test_a_manual_run_can_skip_the_counts() -> None:
    skip = dispatch_inputs()["skip_counts"]
    assert skip["type"] == "boolean"
    assert skip["default"] is False
    assert skip.get("required", False) is False
    ref = "github.ref == 'refs/heads/main'"
    # wheels and counts do not run when skipped, and still only on main.
    for name in ("wheels", "counts"):
        cond = jobs()[name]["if"]
        assert ref in cond and "!inputs.skip_counts" in cond, name


def _truth(node: ast.expr) -> bool:
    """Evaluate a parsed boolean expression made only of and/or/==/constants."""
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, ast.BoolOp):
        parts = [_truth(v) for v in node.values]
        return all(parts) if isinstance(node.op, ast.And) else any(parts)
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        left, right = node.left, node.comparators[0]
        assert isinstance(left, ast.Constant) and isinstance(right, ast.Constant)
        same = left.value == right.value
        if isinstance(node.ops[0], ast.Eq):
            return same
        assert isinstance(node.ops[0], ast.NotEq)
        return not same
    raise AssertionError(f"unsupported expression: {ast.dump(node)}")


BUILD_IF = (
    "${{ !cancelled() && github.ref == 'refs/heads/main'"
    " && (inputs.skip_counts || (needs.wheels.result == 'success'"
    " && (needs.counts.result == 'success' || needs.counts.result == 'failure'))) }}"
)
USE_COUNTS = "!inputs.skip_counts && needs.counts.result == 'success'"


def build_runs(
    cond: str,
    *,
    cancelled: bool = False,
    ref: str = "refs/heads/main",
    skip: bool = False,
    wheels: str = "success",
    counts: str = "success",
) -> bool:
    """Evaluate the build's `if` for one combination (the expression is small
    and fixed, so it is rewritten into Python rather than parsed)."""
    expr = cond.strip().removeprefix("${{").removesuffix("}}").strip()
    expr = expr.replace("&&", " and ").replace("||", " or ")
    expr = expr.replace("!cancelled()", str(not cancelled))
    expr = expr.replace("!inputs.skip_counts", str(not skip))
    expr = expr.replace("inputs.skip_counts", str(skip))
    expr = expr.replace("github.ref", repr(ref))
    expr = expr.replace("needs.wheels.result", repr(wheels))
    expr = expr.replace("needs.counts.result", repr(counts))
    assert not re.search(r"[A-Za-z_]+\(", expr), expr  # no unevaluated calls
    return _truth(ast.parse(expr, mode="eval").body)


def test_the_build_condition_is_exactly_the_reviewed_one() -> None:
    assert " ".join(jobs()["build"]["if"].split()) == " ".join(BUILD_IF.split())
    assert jobs()["build"]["needs"] == ["wheels", "counts"]


def test_the_build_runs_after_a_counts_success_failure_or_skip() -> None:
    cond = jobs()["build"]["if"]
    assert build_runs(cond)
    # Owner decision (#317): a failed counts job does not block the deploy.
    assert build_runs(cond, counts="failure")
    # Skipped on purpose: wheels and counts are both skipped.
    assert build_runs(cond, skip=True, wheels="skipped", counts="skipped")


def test_the_build_never_runs_when_a_guard_fails() -> None:
    cond = jobs()["build"]["if"]
    assert not build_runs(cond, cancelled=True)
    assert not build_runs(cond, cancelled=True, counts="failure")
    assert not build_runs(cond, ref="refs/heads/feature")
    assert not build_runs(cond, ref="refs/heads/feature", counts="failure")
    assert not build_runs(cond, ref="refs/heads/feature", skip=True)
    assert not build_runs(cond, wheels="failure", counts="skipped")
    assert not build_runs(cond, wheels="cancelled", counts="skipped")
    assert not build_runs(cond, counts="cancelled")
    assert not build_runs(cond, counts="skipped")
    # The guard bites: loosening it to a bare failure-tolerant form lets
    # a failed wheels job through, which the checks above would catch.
    loose = "${{ !cancelled() && github.ref == 'refs/heads/main' }}"
    assert build_runs(loose, wheels="failure", counts="skipped")


def test_the_build_uses_counts_artifacts_only_after_a_counts_success() -> None:
    build = jobs()["build"]
    steps = build["steps"]
    download = next(
        s
        for s in steps
        if str(s.get("uses", "")).startswith("actions/download-artifact@")
        and s["with"]["name"] == "counts-numbers"
    )
    assert download["if"] == "${{ " + USE_COUNTS + " }}"
    step = next(s for s in steps if s.get("name") == "Build the site")
    assert step["env"]["USE_COUNTS"] == "${{ " + USE_COUNTS + " && 'true' || 'false' }}"
    run = step["run"]
    # Both forms exist: with the counts file, and without (the committed file).
    assert run.count("reach-around build") == 2
    assert "--numbers counts-in/numbers.json" in run
    assert 'if [ "$USE_COUNTS" = "true" ]' in run
    # The deploy waits for the build only; a skipped counts job is not in its path.
    assert jobs()["deploy"]["needs"] == "build"


DEPLOY_IF = (
    "${{ !cancelled() && needs.build.result == 'success'"
    " && github.ref == 'refs/heads/main' }}"
)


def deploy_runs(cond: str, *, build: str, cancelled: bool = False) -> bool:
    expr = cond.strip().removeprefix("${{").removesuffix("}}").strip()
    expr = expr.replace("&&", " and ").replace("||", " or ")
    expr = expr.replace("!cancelled()", str(not cancelled))
    expr = expr.replace("github.ref", repr("refs/heads/main"))
    expr = expr.replace("needs.build.result", repr(build))
    return _truth(ast.parse(expr, mode="eval").body)


def test_deploy_runs_when_build_succeeds_even_if_counts_were_skipped() -> None:
    # Issue #860: a bare `if: github.ref == ...` has an implicit success(), so
    # a skipped wheels or counts ancestor (skip_counts) skipped the deploy too.
    cond = jobs()["deploy"]["if"]
    assert " ".join(cond.split()) == " ".join(DEPLOY_IF.split())
    assert deploy_runs(cond, build="success")
    assert not deploy_runs(cond, build="failure")
    assert not deploy_runs(cond, build="skipped")
    assert not deploy_runs(cond, build="success", cancelled=True)


NOTIFY_IF = (
    "${{ !cancelled() && github.event_name == 'schedule'"
    " && github.ref == 'refs/heads/main'"
    " && (needs.wheels.result == 'failure' || needs.counts.result == 'failure') }}"
)


def notify_runs(
    cond: str,
    *,
    event: str,
    counts: str = "success",
    wheels: str = "success",
    cancelled: bool = False,
) -> bool:
    expr = cond.strip().removeprefix("${{").removesuffix("}}").strip()
    expr = expr.replace("&&", " and ").replace("||", " or ")
    expr = expr.replace("!cancelled()", str(not cancelled))
    expr = expr.replace("github.event_name", repr(event))
    expr = expr.replace("github.ref", repr("refs/heads/main"))
    expr = expr.replace("needs.counts.result", repr(counts))
    expr = expr.replace("needs.wheels.result", repr(wheels))
    return _truth(ast.parse(expr, mode="eval").body)


def test_one_alert_job_runs_only_for_a_failed_scheduled_refresh() -> None:
    notify = jobs()["notify"]
    assert " ".join(notify["if"].split()) == " ".join(NOTIFY_IF.split())
    cond = notify["if"]
    # A counts failure alerts.
    assert notify_runs(cond, event="schedule", counts="failure")
    # A wheels failure (counts is then skipped) alerts too.
    assert notify_runs(cond, event="schedule", wheels="failure", counts="skipped")
    # Manual runs never alert.
    assert not notify_runs(cond, event="workflow_dispatch", counts="failure")
    assert not notify_runs(
        cond, event="workflow_dispatch", wheels="failure", counts="skipped"
    )
    # Success, skips and cancellations never alert.
    assert not notify_runs(cond, event="schedule")
    assert not notify_runs(cond, event="schedule", counts="skipped")
    assert not notify_runs(cond, event="schedule", counts="cancelled")
    assert not notify_runs(cond, event="schedule", wheels="cancelled", counts="skipped")
    assert not notify_runs(cond, event="schedule", counts="failure", cancelled=True)
    assert not notify_runs(
        cond, event="schedule", wheels="failure", counts="skipped", cancelled=True
    )
    # Exactly wheels and counts. The deploy job waits for the approval-gated
    # `test` environment; with it in needs, a scheduled run pending approval
    # would hold the alert back forever. The condition decides on wheels and
    # counts alone, so a deploy still waiting does not matter.
    assert notify["needs"] == ["wheels", "counts"]
    assert "needs.deploy" not in cond and "needs.build" not in cond
    assert notify_runs(cond, event="schedule", counts="failure")  # deploy pending


def test_the_alert_job_can_only_write_issues_and_holds_no_secret() -> None:
    notify = jobs()["notify"]
    assert notify["permissions"] == {"issues": "write"}
    assert "id-token" not in yaml.safe_dump(notify)
    assert "environment" not in notify and "env" not in notify
    text = yaml.safe_dump(notify)
    assert "secrets." not in text
    assert "counts-numbers" not in text
    for s in notify["steps"]:
        if "uses" in s:
            assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", s["uses"]), s["uses"]
        # Values reach the shell only through env, never spliced into run.
        assert "${{" not in s.get("run", ""), s.get("name")
    step = next(s for s in notify["steps"] if "run" in s)
    assert "github.token" in str(step["env"].get("GH_TOKEN"))
    assert "Counts refresh failed" in step["run"]
    assert "gh api" in step["run"]
    assert "pull_request" in step["run"]  # the issues list also holds PRs
    # One issue: it looks for an open one first, then comments or creates.
    assert step["run"].index("issues?state=open") < step["run"].index("-X POST")
    # Only what is known when the job starts goes into the body.
    assert set(step["env"]) == {
        "GH_TOKEN",
        "GH_REPO",
        "RUN_URL",
        "WHEELS_RESULT",
        "COUNTS_RESULT",
    }


def alert_script() -> str:
    notify = jobs()["notify"]
    step = next(s for s in notify["steps"] if "run" in s)
    run: str = step["run"]
    return run


def test_the_alert_step_fails_on_a_failed_listing_and_never_pipes_to_head() -> None:
    run = alert_script()
    lines = [ln.strip() for ln in run.splitlines()]
    assert "set -euo pipefail" in lines
    # Capture the whole listing into a variable, then select from it. A pipe
    # into head (or any early-closing reader) is what masked a failed gh.
    assert 'listing="$(' in run
    assert not re.search(r"\|\s*head\b", run)
    assert "sed -n 1p" in run
    assert run.index('listing="$(') < run.index('existing="$(')


def run_alert(tmp_path: Path, script: str, list_exit: int, list_out: str) -> list[str]:
    """Run the alert step's script with a stub `gh`; return the calls it made."""
    log = tmp_path / "calls.log"
    stub = tmp_path / "gh"
    stub.write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> "{log}"\n'
        'case "$*" in\n'
        f'  *"issues?state=open"*) printf "%s" "{list_out}"; exit {list_exit};;\n'
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    # The workflow calls /usr/bin/gh by absolute path; point it at the stub.
    patched = script.replace("/usr/bin/gh", str(stub))
    assert str(stub) in patched
    env = {
        "GH_TOKEN": "not-a-token",
        "GH_REPO": "owner/repo",
        "RUN_URL": "https://example.invalid/run/1",
        "WHEELS_RESULT": "success",
        "COUNTS_RESULT": "failure",
    }
    result = subprocess.run(  # noqa: S603 - fixed argv, synthetic input
        ["/bin/bash", "-c", patched],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    (tmp_path / "rc").write_text(str(result.returncode), encoding="utf-8")
    return calls


def alert_rc(tmp_path: Path) -> int:
    return int((tmp_path / "rc").read_text(encoding="utf-8"))


def test_a_failed_issue_listing_fails_the_step_and_creates_nothing(
    tmp_path: Path,
) -> None:
    calls = run_alert(tmp_path, alert_script(), 1, "")
    assert alert_rc(tmp_path) != 0
    assert len(calls) == 1 and "issues?state=open" in calls[0]
    assert not any("-X POST" in c for c in calls)


def test_the_alert_step_creates_once_or_comments_on_the_open_issue(
    tmp_path: Path,
) -> None:
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    calls = run_alert(fresh, alert_script(), 0, "")
    assert alert_rc(fresh) == 0
    posts = [c for c in calls if "-X POST" in c]
    assert len(posts) == 1 and posts[0].split()[3] == "repos/owner/repo/issues"
    assert "title=Counts refresh failed" in posts[0]
    known = tmp_path / "known"
    known.mkdir()
    calls = run_alert(known, alert_script(), 0, "42\n57\n")
    assert alert_rc(known) == 0
    posts = [c for c in calls if "-X POST" in c]
    assert len(posts) == 1 and "issues/42/comments" in posts[0]
    assert "title=" not in posts[0]


def test_the_failed_listing_check_bites_without_pipefail(tmp_path: Path) -> None:
    # The old shape (a pipe into head, no pipefail) swallows the failure and
    # goes on to create an issue: the behavior test above would catch that.
    script = alert_script()
    head, rest = script.split('listing="$(', 1)
    tail = rest[rest.index('if [ -n "$existing" ]') :]
    old = (
        head.replace("set -euo pipefail", "set -eu")
        + 'existing="$(/usr/bin/gh api --paginate '
        + '"repos/${GH_REPO}/issues?state=open&per_page=100" | head -n 1)"\n'
        + tail
    )
    assert "set -euo pipefail" not in old and "| head -n 1" in old
    calls = run_alert(tmp_path, old, 1, "")
    assert any("-X POST" in c for c in calls)


def test_the_keys_reach_exactly_one_step_through_env() -> None:
    assert key_holders(jobs()) == [("counts", REFRESH_STEP)]
    counts_yaml = yaml.safe_dump(jobs()["counts"])
    # Zero GitHub Actions `secrets.*` references in deploy-test.yml counts job:
    # prevents silent fallback to repository-level secrets of the same name.
    assert "secrets." not in counts_yaml
    step = next(s for s in jobs()["counts"]["steps"] if s.get("name") == REFRESH_STEP)
    assert set(step["env"]) == KEYS
    for name in KEYS:
        value = step["env"][name]
        assert "steps.doppler.outcome == 'success'" in value
        assert f"fromJSON(steps.doppler.outputs.secrets || '{{}}').{name}" in value
        assert f"secrets.{name}" not in value
    assert "secrets." not in step["run"]


def test_counts_docs_mandate_env_only_secrets_and_unmeasured() -> None:
    deploy_wf = WORKFLOW.read_text(encoding="utf-8")
    refresh_wf = (
        ROOT
        / "examples"
        / "instance-repo"
        / ".github"
        / "workflows"
        / "refresh-counts.yml"
    ).read_text(encoding="utf-8")
    deploy_doc = (ROOT / "docs" / "deploy.md").read_text(encoding="utf-8")
    inst_readme = (ROOT / "examples" / "instance-repo" / "README.md").read_text(
        encoding="utf-8"
    )
    assert "UNMEASURED" in deploy_wf
    assert "UNMEASURED" in refresh_wf
    assert "gh secret list" in refresh_wf
    for text in (deploy_doc, inst_readme):
        flat = " ".join(text.split()).lower()
        assert "gh secret list" in flat
        assert "falls back to repository secrets" in flat
        assert "unmeasured" in flat


def test_keyless_refresh_runs_when_doppler_is_unset() -> None:
    # With no Doppler variables set, the Doppler step is skipped and the
    # refresh step still runs with empty keyed env vars for keyless sources.
    doppler = next(
        s for s in jobs()["counts"]["steps"] if s.get("name") == DOPPLER_STEP
    )
    condition = doppler["if"]
    for var in (
        "DOPPLER_COUNTS_IDENTITY_ID",
        "DOPPLER_COUNTS_PROJECT",
        "DOPPLER_COUNTS_CONFIG",
    ):
        assert f"vars.{var} != ''" in condition
    step = next(s for s in jobs()["counts"]["steps"] if s.get("name") == REFRESH_STEP)
    assert "if" not in step  # the refresh runs with or without keys


def test_the_default_doppler_names_are_exactly_the_keys() -> None:
    steps = jobs()["counts"]["steps"]
    doppler = next(s for s in steps if s.get("name") == DOPPLER_STEP)
    found = re.search(r"\|\| '([^']*)' \}\}", str(doppler["with"]["names"]))
    assert found, "the default names list is missing"
    assert set(found.group(1).split(",")) == KEYS


def test_the_doppler_path_is_oidc_outputs_only_and_has_no_default_project() -> None:
    steps = jobs()["counts"]["steps"]
    doppler = next(s for s in steps if s.get("name") == DOPPLER_STEP)
    assert doppler["id"] == "doppler"
    withs = doppler["with"]
    assert withs["export"] == "outputs"  # nothing goes to the job environment
    assert "token" not in withs  # no long-lived token, OIDC only
    assert withs["identity-id"] == "${{ vars.DOPPLER_COUNTS_IDENTITY_ID }}"
    assert withs["project"] == "${{ vars.DOPPLER_COUNTS_PROJECT }}"
    assert withs["config"] == "${{ vars.DOPPLER_COUNTS_CONFIG }}"
    assert "secrets." not in yaml.safe_dump(doppler)
    assert steps.index(doppler) < [s.get("name") for s in steps].index(REFRESH_STEP)
    # No environment-wide export: no GITHUB_ENV write anywhere in the job.
    assert "GITHUB_ENV" not in yaml.safe_dump(jobs()["counts"])


def variables_used(job: dict[str, Any]) -> set[str]:
    return set(re.findall(r"vars\.(DOPPLER_\w+)", yaml.safe_dump(job)))


def test_counts_and_deploy_use_different_doppler_identities() -> None:
    counts = variables_used(jobs()["counts"])
    deploy = variables_used(jobs()["deploy"])
    assert "DOPPLER_COUNTS_IDENTITY_ID" in counts
    assert "DOPPLER_IDENTITY_ID" in deploy
    assert "DOPPLER_IDENTITY_ID" not in counts
    assert "DOPPLER_COUNTS_IDENTITY_ID" not in deploy
    # The same value in both would give the counts code the deploy token.
    assert not any(v.startswith("DOPPLER_IDENTITY") for v in counts)


def test_the_identity_guard_bites() -> None:
    shared = {"steps": [{"with": {"identity-id": "${{ vars.DOPPLER_IDENTITY_ID }}"}}]}
    assert "DOPPLER_IDENTITY_ID" in variables_used(shared)


def test_the_counts_egress_policy_is_block_with_pre_validated_endpoints() -> None:
    counts = jobs()["counts"]
    assert counts["environment"] == "counts-secrets"
    first = counts["steps"][0]
    assert first["uses"] == HARDEN_RUNNER
    assert first["with"]["egress-policy"] == "block"
    assert (
        first["with"]["allowed-endpoints"]
        == "${{ needs.wheels.outputs.egress_endpoints }}"
    )
    # Dynamic hosts are resolved and validated in the secret-free `wheels` job
    # before `counts` starts or fetches any secrets.
    wheels = jobs()["wheels"]
    assert (
        wheels["outputs"]["egress_endpoints"]
        == "${{ steps.egress.outputs.allowed_endpoints }}"
    )
    egress_steps = [s for s in wheels["steps"] if s.get("id") == "egress"]
    assert len(egress_steps) == 1
    expected_cmd = (
        "python -I .github/scripts/counts-egress-hosts.py "
        "--config examples/instance/site.yaml"
    )
    assert expected_cmd in egress_steps[0]["run"]
    assert "secrets." not in yaml.safe_dump(egress_steps[0])
    assert EGRESS_SCRIPT.is_file()


def test_the_key_guard_bites() -> None:
    hostile = {
        "build": {"steps": [{"name": "x", "env": {"YOUTUBE_API_KEY": "v"}}]},
    }
    assert key_holders(hostile) == [("build", "x")]


PIP_LINE = re.compile(r"\bpip3?\s+(install|download|wheel)\b")
# Anything that can run code from a package at install time.
SOURCE_BUILD = re.compile(r"\bpip3?\s+wheel\b|--no-build-isolation|\bnpm\b|\s\.\s*$")


def runs_source_code(job: dict[str, Any]) -> list[str]:
    """Run lines in a job that could build or install from source."""
    found: list[str] = []
    for s in job["steps"]:
        for line in str(s.get("run", "")).splitlines():
            if PIP_LINE.search(line) and (
                SOURCE_BUILD.search(line)
                or "--only-binary" not in line
                or "--no-index" not in line
            ):
                found.append(line.strip())
    return found


def test_the_job_that_can_ask_for_an_oidc_token_installs_no_source_code() -> None:
    # A package build script or setup.py run in a job with id-token: write
    # could request a token for the Doppler identity.
    for name, job in jobs().items():
        if "write" in str(job.get("permissions", {}).get("id-token", "")):
            assert runs_source_code(job) == [], name
    # The job that builds from source must not be able to ask for one.
    wheels = jobs()["wheels"]
    assert runs_source_code(wheels)  # it does build (the guard has something to see)
    assert "id-token" not in wheels["permissions"]
    assert wheels["permissions"] == {"contents": "read"}
    assert "secrets." not in yaml.safe_dump(wheels)
    assert "counts" not in jobs()["wheels"].get("needs", [])
    assert jobs()["counts"]["needs"] == "wheels"


def test_id_token_is_in_no_job_that_runs_pip_from_source_or_the_build() -> None:
    allowed = {"counts", "deploy"}
    for name, job in jobs().items():
        if "id-token" in job.get("permissions", {}):
            assert name in allowed, name
        if runs_source_code(job):
            assert "id-token" not in job.get("permissions", {}), name


def test_the_id_token_guard_bites() -> None:
    hostile = {
        "steps": [{"run": "python -m pip install --no-deps --no-build-isolation ."}]
    }
    assert runs_source_code(hostile)
    sloppy = {"steps": [{"run": "python -m pip install -r requirements.txt"}]}
    assert runs_source_code(sloppy)
    clean = {
        "steps": [
            {
                "run": "python -m pip install --no-index --only-binary :all: "
                "--require-hashes -r requirements.txt"
            }
        ]
    }
    assert runs_source_code(clean) == []


def test_no_install_runs_after_the_keys_and_installs_are_wheels_only() -> None:
    steps = jobs()["counts"]["steps"]
    at = [s.get("name") for s in steps].index(REFRESH_STEP)
    for later in steps[at + 1 :]:
        assert not re.search(r"\bpip3?\b|\bnpm\b", str(later.get("run", "")))
    installs = [
        line.strip()
        for s in steps
        for line in str(s.get("run", "")).splitlines()
        if re.search(r"\bpip3?\s+install\b", line)
    ]
    assert installs
    for line in installs:
        assert "--no-index" in line
    hashed = [ln for ln in installs if "-r requirements.txt" in ln]
    assert hashed and all("--require-hashes" in ln for ln in hashed)
    # The wheels job installs and downloads only from hashed requirements.
    builder = [
        line
        for s in jobs()["wheels"]["steps"]
        for line in str(s.get("run", "")).splitlines()
        if re.search(r"\bpip3?\s+(install|download)\b", line)
    ]
    assert builder and all("--require-hashes" in ln for ln in builder)


def test_the_counts_job_starts_hardened_and_every_action_is_pinned() -> None:
    first = jobs()["counts"]["steps"][0]
    assert first["uses"].startswith("step-security/harden-runner@")
    pinned = 0
    for job in jobs().values():
        for s in job["steps"]:
            if "uses" in s:
                assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", s["uses"]), s["uses"]
                pinned += 1
    assert pinned
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "continue-on-error" not in text
    assert "--accept-drop" not in text


def test_the_numbers_cross_to_the_build_as_data_and_are_passed_explicitly() -> None:
    upload = [
        s
        for s in jobs()["counts"]["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert [u["with"]["name"] for u in upload] == ["counts-numbers"]
    download = [
        s
        for s in jobs()["build"]["steps"]
        if str(s.get("uses", "")).startswith("actions/download-artifact@")
    ]
    assert [d["with"]["name"] for d in download] == ["counts-numbers"]
    build = [s for s in jobs()["build"]["steps"] if s.get("name") == "Build the site"]
    assert len(build) == 1 and "--numbers" in build[0]["run"]
    assert "secrets." not in yaml.safe_dump(jobs()["build"])


# ---- the script -----------------------------------------------------------


NO_SOURCES = "error: the config has no numbers.sources to refresh"


def fake_engine(
    tmp_path: Path,
    exit_code: int,
    platforms: dict[str, Any],
    stderr: str = "",
) -> Path:
    """A stand-in `reach-around`: records its environment, writes --out, exits."""
    path = tmp_path / "fake-engine"
    body = (
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(tmp_path / 'engine-env.json')!r}, 'w').write("
        "json.dumps(sorted(os.environ)))\n"
        f"sys.stderr.write({stderr!r})\n"
        f"if {stderr!r}: sys.exit({exit_code})\n"
        "out = sys.argv[sys.argv.index('--out') + 1]\n"
        f"json.dump({{'version': 1, 'platforms': {platforms!r}}}, open(out, 'w'))\n"
        f"sys.exit({exit_code})\n"
    )
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def run(
    tmp_path: Path,
    config_text: str,
    engine: Path,
    seed: dict[str, Any] | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    site = tmp_path / "site"
    site.mkdir(exist_ok=True)
    (site / "site.yaml").write_text(config_text, encoding="utf-8")
    if seed is not None:
        (site / "numbers.json").write_text(json.dumps(seed), encoding="utf-8")
    return subprocess.run(  # noqa: S603 - fixed argv, synthetic input
        [
            sys.executable,
            "-I",
            str(SCRIPT),
            "--config",
            str(site / "site.yaml"),
            "--out",
            str(tmp_path / "out"),
            "--engine",
            str(engine),
        ],
        env={"PATH": "/usr/bin:/bin", **(extra_env or {})},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def stamp(days_ago: int) -> str:
    when = datetime.now(UTC) - timedelta(days=days_ago)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


NUMBERS_CONFIG = "version: 1\nnumbers:\n  sources: []\n"


def result(tmp_path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((tmp_path / "out" / "numbers.json").read_text())
    return data


def test_with_no_numbers_block_the_hand_kept_file_passes_through(
    tmp_path: Path,
) -> None:
    seed = {"version": 1, "platforms": {"tiktok": {"count": 5, "as_of": stamp(1)}}}
    engine = fake_engine(tmp_path, 2, {}, NO_SOURCES)
    proc = run(tmp_path, "version: 1\n", engine, seed)
    assert proc.returncode == 0, proc.stderr
    assert result(tmp_path) == seed  # the engine said there is nothing to refresh


def test_with_nothing_at_all_an_empty_valid_file_is_written(tmp_path: Path) -> None:
    engine = fake_engine(tmp_path, 2, {}, NO_SOURCES)
    proc = run(tmp_path, "version: 1\n", engine)
    assert proc.returncode == 0, proc.stderr
    assert result(tmp_path) == {"version": 1, "platforms": {}}


def test_a_refresh_replaces_what_the_engine_returns(tmp_path: Path) -> None:
    fresh = {"bluesky": {"count": 7, "as_of": stamp(0)}}
    proc = run(tmp_path, NUMBERS_CONFIG, fake_engine(tmp_path, 0, fresh))
    assert proc.returncode == 0, proc.stderr
    assert result(tmp_path)["platforms"] == fresh


def test_a_failed_source_warns_and_keeps_the_good_numbers(tmp_path: Path) -> None:
    fresh = {"github": {"count": 3, "as_of": stamp(0)}}
    proc = run(tmp_path, NUMBERS_CONFIG, fake_engine(tmp_path, 3, fresh))
    assert proc.returncode == 0, proc.stderr
    assert "::warning" in proc.stdout
    assert result(tmp_path)["platforms"] == fresh


@pytest.mark.parametrize("code", [1, 2])
def test_any_other_engine_failure_stops_the_run(tmp_path: Path, code: int) -> None:
    proc = run(tmp_path, NUMBERS_CONFIG, fake_engine(tmp_path, code, {}))
    assert proc.returncode != 0
    assert "::error" in proc.stdout


def test_hand_kept_numbers_older_than_30_days_get_a_warning(tmp_path: Path) -> None:
    seed = {
        "version": 1,
        "platforms": {
            "tiktok": {"count": 5, "as_of": stamp(45)},
            "instagram": {"count": 6, "as_of": stamp(29)},
        },
    }
    proc = run(tmp_path, "version: 1\n", fake_engine(tmp_path, 2, {}, NO_SOURCES), seed)
    assert proc.returncode == 0, proc.stderr
    warned = [ln for ln in proc.stdout.splitlines() if ln.startswith("::warning")]
    assert len(warned) == 1 and "tiktok" in warned[0] and "instagram" not in warned[0]


def test_a_hostile_platform_key_is_not_echoed(tmp_path: Path) -> None:
    evil = "x\n::error::pwned"
    seed = {"version": 1, "platforms": {evil: {"count": 1, "as_of": stamp(90)}}}
    proc = run(tmp_path, "version: 1\n", fake_engine(tmp_path, 2, {}, NO_SOURCES), seed)
    assert "pwned" not in proc.stdout and "pwned" not in proc.stderr


def test_a_quoted_numbers_key_still_refreshes(tmp_path: Path) -> None:
    # The old regex looked for a bare `numbers:` at the start of a line; a
    # quoted key is the same YAML and must reach the engine.
    fresh = {"bluesky": {"count": 7, "as_of": stamp(0)}}
    config = 'version: 1\n"numbers":\n  sources: []\n'
    proc = run(tmp_path, config, fake_engine(tmp_path, 0, fresh))
    assert proc.returncode == 0, proc.stderr
    assert result(tmp_path)["platforms"] == fresh


def test_an_engine_config_error_is_not_mistaken_for_no_block(tmp_path: Path) -> None:
    engine = fake_engine(tmp_path, 2, {}, "error: version: unsupported")
    proc = run(tmp_path, "version: 1\n", engine)
    assert proc.returncode != 0
    assert "::error" in proc.stdout


YT_CONFIG = (
    "version: 1\nnumbers:\n  sources:\n"
    "    - {platform: youtube, kind: youtube, channel_id: UCxxxxxxxxxxxxxxxxxxxxxx,"
    " api_key_env: YOUTUBE_API_KEY}\n"
    "    - {platform: twitch, kind: twitch, login: abc,"
    " client_id_env: TWITCH_CLIENT_ID, client_secret_env: TWITCH_CLIENT_SECRET}\n"
)


def engine_env(tmp_path: Path) -> list[str]:
    names: list[str] = json.loads((tmp_path / "engine-env.json").read_text())
    return names


def test_the_engine_gets_only_an_allow_list_of_the_environment(
    tmp_path: Path,
) -> None:
    proc = run(
        tmp_path,
        YT_CONFIG,
        fake_engine(tmp_path, 0, {}),
        extra_env={
            "HOME": str(tmp_path),
            "LANG": "C.UTF-8",
            "YOUTUBE_API_KEY": "k",
            "TWITCH_CLIENT_ID": "i",
            "TWITCH_CLIENT_SECRET": "s",
            "UNRELATED_SECRET": "x",
            "ACTIONS_ID_TOKEN_REQUEST_URL": "u",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "t",
            "GITHUB_TOKEN": "g",
            "RUNNER_TEMP": "r",
        },
    )
    assert proc.returncode == 0, proc.stderr
    got = set(engine_env(tmp_path))
    assert {
        "YOUTUBE_API_KEY",
        "TWITCH_CLIENT_ID",
        "TWITCH_CLIENT_SECRET",
        "PATH",
        "HOME",
        "LANG",
    } <= got
    for bad in (
        "UNRELATED_SECRET",
        "ACTIONS_ID_TOKEN_REQUEST_URL",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
        "GITHUB_TOKEN",
        "RUNNER_TEMP",
    ):
        assert bad not in got


@pytest.mark.parametrize(
    "name",
    [
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
        "ACTIONS_RUNTIME_TOKEN",
        "GITHUB_TOKEN",
        "RUNNER_TEMP",
        "lowercase",
        "BAD-NAME",
        "A",
    ],
)
def test_env_names_that_could_expose_runner_credentials_are_refused(
    tmp_path: Path, name: str
) -> None:
    config = YT_CONFIG.replace("api_key_env: YOUTUBE_API_KEY", f"api_key_env: {name}")
    proc = run(
        tmp_path,
        config,
        fake_engine(tmp_path, 0, {}),
        extra_env={name: "secret-value-123"},
    )
    assert proc.returncode != 0
    assert "::error" in proc.stdout
    assert "secret-value-123" not in proc.stdout + proc.stderr
    assert not (tmp_path / "engine-env.json").exists()  # the engine never ran


@pytest.mark.parametrize("name", ["RUNNER_TEMP", "GITHUB_TOKEN", "lowercase", "A"])
def test_a_hostile_handle_env_gets_the_same_refusal(tmp_path: Path, name: str) -> None:
    config = (
        "version: 1\nnumbers:\n  sources:\n"
        f"    - {{platform: youtube, kind: youtube, handle_env: {name}}}\n"
    )
    proc = run(
        tmp_path,
        config,
        fake_engine(tmp_path, 0, {}),
        extra_env={name: "secret-value-123"},
    )
    assert proc.returncode != 0
    assert "::error" in proc.stdout
    assert "secret-value-123" not in proc.stdout + proc.stderr
    assert not (tmp_path / "engine-env.json").exists()  # the engine never ran


def test_a_config_named_variable_is_never_forwarded(tmp_path: Path) -> None:
    # a well-formed but unrelated name: the engine runs (and refuses it itself),
    # but the named variable never reaches it
    config = YT_CONFIG.replace(
        "api_key_env: YOUTUBE_API_KEY", "api_key_env: UNRELATED_RUNNER_SECRET"
    )
    proc = run(
        tmp_path,
        config,
        fake_engine(tmp_path, 0, {}),
        extra_env={"UNRELATED_RUNNER_SECRET": "x", "YOUTUBE_API_KEY": "k"},
    )
    assert proc.returncode == 0, proc.stderr
    got = set(engine_env(tmp_path))
    assert "UNRELATED_RUNNER_SECRET" not in got
    assert "YOUTUBE_API_KEY" in got


def test_the_canonical_name_is_forwarded_when_the_field_is_omitted(
    tmp_path: Path,
) -> None:
    config = YT_CONFIG.replace(" api_key_env: YOUTUBE_API_KEY", "").replace(
        "UCxxxxxxxxxxxxxxxxxxxxxx,}", "UCxxxxxxxxxxxxxxxxxxxxxx}"
    )
    assert "api_key_env" not in config
    proc = run(
        tmp_path,
        config,
        fake_engine(tmp_path, 0, {}),
        extra_env={"YOUTUBE_API_KEY": "k", "AWS_SECRET_ACCESS_KEY": "x"},
    )
    assert proc.returncode == 0, proc.stderr
    got = set(engine_env(tmp_path))
    assert "YOUTUBE_API_KEY" in got and "AWS_SECRET_ACCESS_KEY" not in got


def test_the_wrapper_canonical_names_match_the_engine() -> None:
    import importlib.util

    from reach_around.config import numbers_sources as ns

    spec = importlib.util.spec_from_file_location("tc", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    expected = {
        "youtube": {ns.YOUTUBE_KEY_ENV, ns.YOUTUBE_HANDLE_ENV},
        "twitch": {
            ns.CLIENT_ID_ENV,
            ns.CLIENT_SECRET_ENV,
            ns.USER_TOKEN_ENV,
            ns.REFRESH_TOKEN_ENV,
        },
        "instagram": {"INSTAGRAM_ACCESS_TOKEN"},
        "threads": {"THREADS_ACCESS_TOKEN"},
        "tiktok": {
            ns.TIKTOK_ACCESS_ENV,
            ns.TIKTOK_REFRESH_ENV,
            ns.TIKTOK_CLIENT_KEY_ENV,
            ns.TIKTOK_CLIENT_SECRET_ENV,
        },
    }
    assert set(mod.CANONICAL_ENV) == set().union(*expected.values())
    assert len(mod.CANONICAL_ENV) == len(set(mod.CANONICAL_ENV))


# ---- environment binding and the engine wheel hash ------------------------


def test_the_counts_job_has_its_own_protected_environment() -> None:
    counts = jobs()["counts"]
    assert counts["environment"] == "counts-secrets"
    # Every job that can ask for an OIDC token names an environment, and no
    # two share one, so the Doppler subject for one cannot be used by another.
    seen: dict[str, str] = {}
    for name, job in jobs().items():
        if "id-token" in job.get("permissions", {}):
            env = job.get("environment")
            assert isinstance(env, str) and env, name
            assert env not in seen, (name, seen.get(env))
            seen[env] = name
    assert seen == {"counts-secrets": "counts", "test": "deploy"}


def test_the_engine_wheel_is_hash_checked_before_it_is_installed() -> None:
    out = jobs()["wheels"]["outputs"]
    assert "engine_sha256" in out and "steps." in out["engine_sha256"]
    hash_step = next(s for s in jobs()["wheels"]["steps"] if s.get("id") == "hash")
    assert "sha256sum" in hash_step["run"] and "GITHUB_OUTPUT" in hash_step["run"]
    steps = jobs()["counts"]["steps"]
    names = [s.get("name") for s in steps]
    install = next(
        s for s in steps if s.get("name") == "Install the engine from wheels"
    )
    assert install["env"]["ENGINE_SHA256"] == (
        "${{ needs.wheels.outputs.engine_sha256 }}"
    )
    run = install["run"]
    assert "sha256sum" in run and "ENGINE_SHA256" in run
    # The check refuses on mismatch and comes before the engine is installed.
    assert run.index("sha256sum") < run.index("--no-deps")
    assert "exit 1" in run
    engine = [ln for ln in run.splitlines() if "--no-deps" in ln]
    assert len(engine) == 1
    assert "--no-index" in engine[0] and "--find-links" not in engine[0]
    assert names.index("Install the engine from wheels") < names.index(REFRESH_STEP)


def load_script() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("test_counts_script", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("age", "warned"),
    [
        (timedelta(days=30), False),
        (timedelta(days=30, seconds=1), True),
        (timedelta(days=30, hours=1), True),
        (timedelta(days=29, hours=23), False),
    ],
)
def test_the_stale_threshold_is_over_30_days_not_31_whole_days(
    tmp_path: Path, age: timedelta, warned: bool
) -> None:
    script = load_script()
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    when = (now - age).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = tmp_path / "numbers.json"
    path.write_text(
        json.dumps({"version": 1, "platforms": {"tiktok": {"as_of": when}}}),
        encoding="utf-8",
    )
    assert bool(script.stale_warnings(path, now)) is warned


def test_the_docs_name_the_counts_identity_variable_and_claim_no_more() -> None:
    readme = (ROOT / "examples" / "instance-repo" / "README.md").read_text("utf-8")
    assert "DOPPLER_COUNTS_IDENTITY_ID" in readme
    docs = (ROOT / "docs" / "deploy.md").read_text("utf-8")
    assert "does not name a workflow" in docs
    assert "no other job or workflow, on `main` or" not in docs
    assert "As shipped, this refreshes nothing" in docs


# ---- nothing forwarded is derived from the config --------------------------------

_YT = "{platform: yt, kind: youtube, channel_id: UCxxxxxxxxxxxxxxxxxxxxxx}"
HOSTILE_CONFIGS = {
    "anchor_and_alias": f"version: 1\nnumbers:\n  sources:\n    - &a {_YT}\n    - *a\n",
    "merge_key_supplies_kind": (
        "version: 1\nnumbers:\n  sources:\n"
        "    - <<: {kind: tiktok}\n      platform: tt\n"
    ),
    "duplicate_kind_keys": (
        "version: 1\nnumbers:\n  sources:\n"
        "    - {platform: tt, kind: bluesky, kind: tiktok}\n"
    ),
    "null_and_tilde_keys": "version: 1\nnull: 1\n~: 2\ntrue: 1\nTrue: 2\n",
    "over_nested": "version: 1\nx: " + "[" * 5000 + "]" * 5000 + "\n",
}
CANONICAL = {
    "YOUTUBE_API_KEY",
    "YOUTUBE_USERNAME",
    "TWITCH_CLIENT_ID",
    "TWITCH_CLIENT_SECRET",
    "TWITCH_USER_ACCESS_TOKEN",
    "TWITCH_USER_REFRESH_TOKEN",
    "INSTAGRAM_ACCESS_TOKEN",
    "THREADS_ACCESS_TOKEN",
    "TIKTOK_ACCESS_TOKEN",
    "TIKTOK_REFRESH_TOKEN",
    "TIKTOK_CLIENT_KEY",
    "TIKTOK_CLIENT_SECRET",
}
# LC_CTYPE is added by the Python interpreter itself (locale coercion)
BASE = {"PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE"}


@pytest.mark.parametrize("case", sorted(HOSTILE_CONFIGS))
def test_a_hostile_config_forwards_the_same_fixed_set_and_the_engine_decides(
    tmp_path: Path, case: str
) -> None:
    secrets = {name: f"secret-value-{i}" for i, name in enumerate(sorted(CANONICAL))}
    proc = run(
        tmp_path,
        HOSTILE_CONFIGS[case],
        fake_engine(tmp_path, 2, {}, "error: config refused"),
        extra_env={**secrets, "UNRELATED_SECRET": "secret-value-x"},
    )
    assert proc.returncode != 0  # the engine rejected it; nothing was derived
    assert "secret-value" not in proc.stdout + proc.stderr
    got = set(engine_env(tmp_path))
    assert got - BASE <= CANONICAL
    assert "UNRELATED_SECRET" not in got


def test_the_engine_gets_the_youtube_handle_variable(tmp_path: Path) -> None:
    proc = run(
        tmp_path,
        YT_CONFIG,
        fake_engine(tmp_path, 0, {}),
        extra_env={"YOUTUBE_API_KEY": "k", "YOUTUBE_USERNAME": "ExampleHandle"},
    )
    assert proc.returncode == 0, proc.stderr
    assert "YOUTUBE_USERNAME" in set(engine_env(tmp_path))


def test_the_engine_never_sees_a_non_canonical_name(tmp_path: Path) -> None:
    proc = run(
        tmp_path,
        YT_CONFIG,
        fake_engine(tmp_path, 0, {}),
        extra_env={
            "YOUTUBE_API_KEY": "k",
            "AWS_SECRET_ACCESS_KEY": "x",
            "UNRELATED_RUNNER_SECRET": "x",
            "MY_YT_KEY": "x",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert not {"AWS_SECRET_ACCESS_KEY", "UNRELATED_RUNNER_SECRET", "MY_YT_KEY"} & set(
        engine_env(tmp_path)
    )


# ---- counts-egress-hosts.py (issue #1121) ---------------------------------


def run_egress_script(
    tmp_path: Path, config_path: Path
) -> tuple[subprocess.CompletedProcess[str], str]:
    out = tmp_path / "github-output"
    out.write_text("", encoding="utf-8")
    proc = subprocess.run(  # noqa: S603 - fixed argv, synthetic input
        [sys.executable, "-I", str(EGRESS_SCRIPT), "--config", str(config_path)],
        env={"PATH": "/usr/bin:/bin", "GITHUB_OUTPUT": str(out)},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return proc, out.read_text(encoding="utf-8")


def test_egress_script_resolves_example_instance_fixed_endpoints(
    tmp_path: Path,
) -> None:
    proc, out = run_egress_script(
        tmp_path, ROOT / "examples" / "instance" / "site.yaml"
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = out.splitlines()
    assert len(lines) == 1 and lines[0].startswith("allowed_endpoints=")
    endpoints = set(lines[0].removeprefix("allowed_endpoints=").split())
    assert {
        "api.doppler.com:443",
        "api.github.com:443",
        "github.com:443",
        "objects.githubusercontent.com:443",
        "results-receiver.actions.githubusercontent.com:443",
        "token.actions.githubusercontent.com:443",
        "public.api.bsky.app:443",
        "discord.com:443",
        "www.googleapis.com:443",
        "id.twitch.tv:443",
        "api.twitch.tv:443",
    } <= endpoints
    assert "pypi.org:443" not in endpoints
    assert "graph.instagram.com:443" not in endpoints
    assert "graph.threads.com:443" not in endpoints
    assert "open.tiktokapis.com:443" not in endpoints
    assert all(re.fullmatch(r"[a-z0-9][a-z0-9.-]*:443", ep) for ep in endpoints)


def test_egress_script_includes_conditional_fixed_host_sources(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "site.yaml"
    cfg.write_text(
        "version: 1\n"
        "numbers:\n"
        "  sources:\n"
        "    - {platform: instagram, kind: instagram, user_id: '123'}\n"
        "    - {platform: threads, kind: threads, user_id: '456'}\n"
        "    - {platform: tiktok, kind: tiktok}\n",
        encoding="utf-8",
    )
    proc, out = run_egress_script(tmp_path, cfg)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    endpoints = set(out.strip().removeprefix("allowed_endpoints=").split())
    assert {
        "graph.instagram.com:443",
        "graph.threads.com:443",
        "open.tiktokapis.com:443",
    } <= endpoints


def test_egress_script_includes_validated_mastodon_and_matrix_hosts(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "site.yaml"
    cfg.write_text(
        "version: 1\n"
        "numbers:\n"
        "  sources:\n"
        "    - {platform: mastodon, kind: mastodon, "
        "host: Social.Example.ORG, acct: alice}\n"
        "    - {platform: peertube, kind: peertube, "
        "host: video.example.org, channel: ch}\n"
        "    - {platform: owncast, kind: owncast, host: live.example.org}\n"
        "    - {platform: matrix, kind: matrix, room: '#lobby:Matrix.Example.ORG'}\n"
        "  fediverse:\n"
        "    - {kind: mastodon, host: fedi.example.org, acct: alice}\n",
        encoding="utf-8",
    )
    proc, out = run_egress_script(tmp_path, cfg)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    endpoints = set(out.strip().removeprefix("allowed_endpoints=").split())
    assert {
        "social.example.org:443",
        "video.example.org:443",
        "live.example.org:443",
        "matrix.example.org:443",
        "fedi.example.org:443",
    } <= endpoints


@pytest.mark.parametrize(
    "bad_host",
    [
        "127.0.0.1",
        "169.254.169.254",
        "[::1]",
        "localhost",
        "evil.localhost",
        "box.internal",
        "printer.local",
        "*.example.org",
        "example.org:8443",
        "example.org/path",
        "user@example.org",
        "example.org.",
        "singlelabel",
        "example.org\n::error::pwned",
        "",
    ],
)
def test_egress_script_fails_closed_on_invalid_mastodon_host(
    tmp_path: Path, bad_host: str
) -> None:
    cfg = tmp_path / "site.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "numbers": {
                    "sources": [
                        {
                            "platform": "mastodon",
                            "kind": "mastodon",
                            "host": bad_host,
                            "acct": "alice",
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    proc, out = run_egress_script(tmp_path, cfg)
    assert proc.returncode != 0
    assert out == ""
    assert proc.stdout.startswith("::error::")
    assert "pwned" not in proc.stdout + proc.stderr


@pytest.mark.parametrize(
    "bad_room",
    [
        "not-an-alias",
        "#room:localhost",
        "#room:127.0.0.1",
        "#room:*.example.org",
        "#room:evil.local",
        "#room:example.org:8448",
    ],
)
def test_egress_script_fails_closed_on_invalid_matrix_room(
    tmp_path: Path, bad_room: str
) -> None:
    cfg = tmp_path / "site.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "numbers": {
                    "sources": [
                        {"platform": "matrix", "kind": "matrix", "room": bad_room}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    proc, out = run_egress_script(tmp_path, cfg)
    assert proc.returncode != 0
    assert out == ""
    assert proc.stdout.startswith("::error::")


def test_egress_script_rejects_duplicate_yaml_keys_symlinks_and_host_overflow(
    tmp_path: Path,
) -> None:
    # Duplicate keys
    dup = tmp_path / "dup.yaml"
    dup.write_text("version: 1\nversion: 2\n", encoding="utf-8")
    proc, out = run_egress_script(tmp_path, dup)
    assert proc.returncode != 0 and out == ""

    # Symlink config
    real = tmp_path / "real.yaml"
    real.write_text("version: 1\n", encoding="utf-8")
    link = tmp_path / "link.yaml"
    link.symlink_to(real)
    proc, out = run_egress_script(tmp_path, link)
    assert proc.returncode != 0 and out == ""

    # Dynamic host overflow (> 50)
    overflow = tmp_path / "overflow.yaml"
    overflow.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "numbers": {
                    "sources": [
                        {
                            "platform": f"m{i}",
                            "kind": "mastodon",
                            "host": f"m{i}.example.org",
                            "acct": "alice",
                        }
                        for i in range(51)
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    proc, out = run_egress_script(tmp_path, overflow)
    assert proc.returncode != 0 and out == ""


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("anchor", "version: 1\nbase: &b\n  k: v\n"),
        ("alias", "version: 1\na: &x [1]\nb: *x\n"),
        ("merge", "version: 1\na: &x\n  k: 1\nb:\n  <<: *x\n"),
        ("deep", "[" * 65 + "1" + "]" * 65 + "\n"),
        ("unhashable-seq", "version: 1\n? [a, b]\n: 1\n"),
        ("unhashable-map", "version: 1\n? {a: 1}\n: 2\n"),
    ],
)
def test_egress_script_rejects_hostile_yaml_constructs(
    tmp_path: Path, name: str, body: str
) -> None:
    cfg = tmp_path / f"{name}.yaml"
    cfg.write_text(body, encoding="utf-8")
    proc, out = run_egress_script(tmp_path, cfg)
    assert proc.returncode != 0, (name, proc.stdout, proc.stderr)
    assert out == ""
    assert proc.stdout.startswith("::error::")
    assert "Traceback" not in proc.stderr


def test_egress_script_rejects_fifo_without_hanging(tmp_path: Path) -> None:
    import os

    fifo = tmp_path / "site.yaml"
    os.mkfifo(fifo)
    out = tmp_path / "github-output"
    out.write_text("", encoding="utf-8")
    proc = subprocess.run(  # noqa: S603 - fixed argv, synthetic FIFO
        [sys.executable, "-I", str(EGRESS_SCRIPT), "--config", str(fifo)],
        env={"PATH": "/usr/bin:/bin", "GITHUB_OUTPUT": str(out)},
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert proc.returncode != 0
    assert out.read_text(encoding="utf-8") == ""
    assert proc.stdout.startswith("::error::")
    assert "Traceback" not in proc.stderr


def test_egress_script_emits_fixed_static_errors_without_echoing_yaml_payloads(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "bad.yaml"
    cfg.write_text(
        "version: [unclosed %0A::error::pwned %0D %25\n",
        encoding="utf-8",
    )
    proc, out = run_egress_script(tmp_path, cfg)
    assert proc.returncode != 0
    assert out == ""
    combined = proc.stdout + proc.stderr
    assert proc.stdout.startswith("::error::")
    assert len(proc.stdout.splitlines()) == 1
    for needle in ("pwned", "%0A", "%0D", "%25", "unclosed"):
        assert needle not in combined


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("sources-list-kind", "version: 1\nnumbers:\n  sources:\n    - {kind: []}\n"),
        ("sources-dict-kind", "version: 1\nnumbers:\n  sources:\n    - {kind: {}}\n"),
        ("sources-int-kind", "version: 1\nnumbers:\n  sources:\n    - {kind: 1}\n"),
        (
            "fediverse-list-kind",
            "version: 1\nnumbers:\n  fediverse:\n    - {kind: []}\n",
        ),
    ],
)
def test_egress_script_rejects_non_string_source_kind_without_traceback(
    tmp_path: Path, name: str, body: str
) -> None:
    cfg = tmp_path / f"{name}.yaml"
    cfg.write_text(body, encoding="utf-8")
    proc, out = run_egress_script(tmp_path, cfg)
    assert proc.returncode != 0
    assert out == ""
    assert proc.stdout.startswith("::error::")
    assert "Traceback" not in proc.stderr


def load_egress_script() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("counts_egress_hosts", EGRESS_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_egress_script_fixed_endpoints_have_no_wildcards_or_hardcoded_blob_shards(
    tmp_path: Path,
) -> None:
    mod = load_egress_script()
    assert "results-receiver.actions.githubusercontent.com:443" in mod.FIXED_ENDPOINTS
    assert not any("*" in ep for ep in mod.FIXED_ENDPOINTS)
    assert not any("productionresultssa" in ep for ep in mod.FIXED_ENDPOINTS)

    proc, out = run_egress_script(
        tmp_path, ROOT / "examples" / "instance" / "site.yaml"
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    endpoints = set(out.strip().removeprefix("allowed_endpoints=").split())
    assert "results-receiver.actions.githubusercontent.com:443" in endpoints
    assert not any("*" in ep for ep in endpoints)
    assert not any("productionresultssa" in ep for ep in endpoints)
    assert "*.blob.core.windows.net:443" not in endpoints


def test_egress_script_resolves_delegated_matrix_homeserver(tmp_path: Path) -> None:
    mod = load_egress_script()
    cfg = tmp_path / "site.yaml"
    cfg.write_text(
        "version: 1\n"
        "numbers:\n"
        "  sources:\n"
        "    - {platform: matrix, kind: matrix, room: '#lobby:Example.ORG'}\n"
        "    - {platform: matrix2, kind: matrix, room: '#dev:example.org'}\n",
        encoding="utf-8",
    )
    seen: list[str] = []

    def fake_resolver(server: str) -> str | None:
        seen.append(server)
        return mod.resolve_matrix_delegated_host(
            server,
            dns_resolver=lambda _host, _timeout: ["93.184.216.34"],
            fetcher=lambda _host, _addrs, _deadline: (
                200,
                b'{"m.homeserver": {"base_url": "https://Synapse.Example.ORG:443/"}}',
            ),
        )

    endpoints = set(mod.build_allowed_endpoints(cfg, matrix_resolver=fake_resolver))
    # Deduplicated per server: two rooms on example.org trigger one lookup.
    assert seen == ["example.org"]
    assert {"example.org:443", "synapse.example.org:443"} <= endpoints


def test_egress_script_matrix_well_known_404_keeps_server_host_only() -> None:
    mod = load_egress_script()
    delegated = mod.resolve_matrix_delegated_host(
        "matrix.example.org",
        dns_resolver=lambda _host, _timeout: ["93.184.216.34"],
        fetcher=lambda _host, _addrs, _deadline: (404, b""),
    )
    assert delegated is None


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b"[]",
        b"{}",
        b'{"m.homeserver": []}',
        b'{"m.homeserver": {"base_url": 123}}',
        b'{"m.homeserver": {"base_url": "http://synapse.example.org"}}',
        b'{"m.homeserver": {"base_url": "https://synapse.example.org:8448"}}',
        b'{"m.homeserver": {"base_url": "https://synapse.example.org/extra"}}',
        b'{"m.homeserver": {"base_url": "https://synapse.example.org?a=1"}}',
        b'{"m.homeserver": {"base_url": "https://synapse.example.org#frag"}}',
        b'{"m.homeserver": {"base_url": "https://user@synapse.example.org"}}',
        b'{"m.homeserver": {"base_url": "https://127.0.0.1"}}',
        b'{"m.homeserver": {"base_url": "https://169.254.169.254"}}',
        b'{"m.homeserver": {"base_url": "https://box.internal"}}',
        b'{"m.homeserver": {"base_url": "https://*.example.org"}}',
        b"x" * 70_000,
    ],
)
def test_egress_script_rejects_invalid_matrix_well_known_payload(
    payload: bytes,
) -> None:
    mod = load_egress_script()
    with pytest.raises(mod._ConfigRefusal):
        mod.resolve_matrix_delegated_host(
            "matrix.example.org",
            dns_resolver=lambda _host, _timeout: ["93.184.216.34"],
            fetcher=lambda _host, _addrs, _deadline: (200, payload),
        )


@pytest.mark.parametrize(
    "answers",
    [
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["10.0.0.1"],
        ["::1"],
        ["::ffff:127.0.0.1"],
        ["64:ff9b::10.0.0.1"],
        ["2001:0000:4136:e378:8000:63bf:3fff:fdd2"],
        ["93.184.216.34", "10.0.0.1"],
    ],
)
def test_egress_script_refuses_matrix_non_public_dns_answers_without_connecting(
    answers: list[str],
) -> None:
    mod = load_egress_script()
    called = False

    def fail_if_called(
        _host: str, _addrs: list[str], _deadline: float
    ) -> tuple[int, bytes]:
        nonlocal called
        called = True
        return (200, b"{}")

    with pytest.raises(mod._ConfigRefusal):
        mod.resolve_matrix_delegated_host(
            "matrix.example.org",
            dns_resolver=lambda _host, _timeout: answers,
            fetcher=fail_if_called,
        )
    assert not called


def test_egress_script_matrix_transient_error_warns_without_failing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = load_egress_script()
    delegated = mod.resolve_matrix_delegated_host(
        "matrix.example.org",
        dns_resolver=lambda _host, _timeout: ["93.184.216.34"],
        fetcher=lambda _host, _addrs, _deadline: (503, b"upstream down"),
    )
    assert delegated is None
    out = capsys.readouterr().out
    assert out.startswith("::warning::")
    assert "upstream down" not in out


def test_egress_script_matrix_delegated_host_counts_toward_dynamic_host_cap() -> None:
    mod = load_egress_script()
    data = {
        "version": 1,
        "numbers": {
            "sources": [
                {
                    "platform": f"m{i}",
                    "kind": "mastodon",
                    "host": f"m{i}.example.org",
                    "acct": "alice",
                }
                for i in range(49)
            ]
            + [{"platform": "mx", "kind": "matrix", "room": "#room:mx.example.org"}]
        },
    }
    # 49 mastodon + 1 matrix server + 1 delegated host = 51 > MAX_DYNAMIC_HOSTS (50)
    with pytest.raises(mod._ConfigRefusal):
        mod.extract_extra_endpoints(
            data, matrix_resolver=lambda _server: "delegated.example.org"
        )
