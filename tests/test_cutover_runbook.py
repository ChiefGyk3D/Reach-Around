# SPDX-License-Identifier: Apache-2.0
"""The first production deployment must be proven before the DNS switch."""

from pathlib import Path

RUNBOOK = Path(__file__).resolve().parents[1] / "docs" / "cutover-runbook.md"


def test_production_precedes_cutover() -> None:
    text = " ".join(RUNBOOK.read_text(encoding="utf-8").split())
    overview, stages = text.split("## Stage 1 (MVP)")
    production, cutover = stages.split("## Stage 2 (Cutover)")
    roles = overview.split("## Who does what")[1]
    assert roles.index("Apply D1 migrations") < roles.index("soak production")
    assert roles.index("soak production") < roles.index("Lower the TTL")
    assert production.index("0001_baseline.sql") < production.index(
        "48-hour production soak"
    )
    assert "public host still serves Beacons" in production
    assert "at the switch (#596)" not in text
    switch = cutover.index('The owner says "switch the record"')
    assert (
        cutover.index("history-verify") < cutover.index("rollback rehearsal") < switch
    )
    assert (
        switch
        < cutover.index("#1236")
        < cutover.index("#1237")
        < cutover.index("Cancel the Beacons")
    )


EXAMPLE_DEPLOY = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "instance-repo"
    / ".github"
    / "workflows"
    / "deploy.yml"
)


def test_deploy_secret_configs_and_stage1_route_isolation() -> None:
    text = " ".join(RUNBOOK.read_text(encoding="utf-8").split())
    deployment = text.split("#### 1.4 ")[1].split("#### 1.5 ")[0]
    assert "Staging uses its own `stg` config" in deployment
    assert "Use `prd` only after the owner says" in deployment
    # Keep the runbook honest against the shipped example caller's current wiring.
    caller = EXAMPLE_DEPLOY.read_text(encoding="utf-8")
    if "doppler_config: dev" in caller:
        assert "currently passes `doppler_config: dev` for staging" in deployment
    # Stage 1 must explicitly defer binding the public production /e/* route.
    stage1 = text.split("## Stage 1 (MVP)")[1].split("## Stage 2 (Cutover)")[0]
    assert (
        "Do not bind the production `<site_host>/e/*` Worker route in Stage 1" in stage1
    )
    assert "PRODUCTION_*_KILL" in stage1
