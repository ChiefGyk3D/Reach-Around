# SPDX-License-Identifier: Apache-2.0
"""deploy-test.yml and the beacon token (issue #610): BEACON_MODE is exact and
off by default, only observe and enforce write anything (enforce only with the
proof of work bot check), the mint limiter namespace is
validated, the key is never written, and the budget gate sees the mode. The
shell is run for real, with sample values."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-test.yml"

BASE = {
    "PATH": "/usr/bin:/bin",
    "D1_DATABASE_ID": "11111111-2222-3333-4444-555555555555",
    "RATELIMIT_NAMESPACE_ID": "4242",
    "SITE_HOST": "links-test.example.invalid",
    "LINK_IDS": '["alpha"]',
    "LEAD_RETENTION_DAYS": "30",
    "ZONE_NAME": "example.invalid",
    "PAGE_VIEWS": "true",
    "PAGE_IDS": '["start-here"]',
    "VIEW_LIMITER_NAMESPACE_ID": "4343",
}
MINT_NS = "4545"


def _run(tmp_path: Path, extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["deploy"][
        "steps"
    ]
    found: list[dict[str, Any]] = [
        s for s in steps if s.get("name") == "Write deploy config"
    ]
    assert len(found) == 1
    (tmp_path / "wrangler.toml").write_text(
        (ROOT / "worker" / "wrangler.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return subprocess.run(  # noqa: S603 - fixed argv and sample values
        ["/bin/bash", "-c", found[0]["run"]],
        cwd=tmp_path,
        env={**BASE, **extra},
        capture_output=True,
        text=True,
        check=False,
    )


def _data(tmp_path: Path) -> dict[str, Any]:
    out: dict[str, Any] = tomllib.loads(
        (tmp_path / "wrangler.deploy.toml").read_text(encoding="utf-8")
    )
    return out


@pytest.mark.parametrize("flag", [{}, {"BEACON_MODE": ""}, {"BEACON_MODE": "off"}])
def test_off_writes_nothing_even_with_a_namespace_set(
    tmp_path: Path, flag: dict[str, str]
) -> None:
    done = _run(tmp_path, {**flag, "MINT_LIMITER_NAMESPACE_ID": MINT_NS})
    assert done.returncode == 0, done.stderr
    data = _data(tmp_path)
    assert "BEACON_MODE" not in data["vars"]
    assert "MINT_LIMITER" not in [r["name"] for r in data["ratelimits"]]
    assert MINT_NS not in (tmp_path / "wrangler.deploy.toml").read_text(
        encoding="utf-8"
    )


def test_observe_writes_the_mode_and_a_mint_limiter_and_never_a_key(
    tmp_path: Path,
) -> None:
    done = _run(
        tmp_path, {"BEACON_MODE": "observe", "MINT_LIMITER_NAMESPACE_ID": MINT_NS}
    )
    assert done.returncode == 0, done.stderr
    data = _data(tmp_path)
    assert data["vars"]["BEACON_MODE"] == "observe"
    limiter = {r["name"]: r for r in data["ratelimits"]}
    assert limiter["MINT_LIMITER"]["namespace_id"] == MINT_NS
    assert limiter["MINT_LIMITER"]["simple"] == {"limit": 6, "period": 60}
    assert {"CLICK_LIMITER", "VIEW_LIMITER"} <= set(limiter)
    text = (tmp_path / "wrangler.deploy.toml").read_text(encoding="utf-8")
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert (
        "BEACON_HMAC_KEY" not in code
    )  # the key is a secret the owner sets; CI never writes it


BAD: list[tuple[str, dict[str, str]]] = [
    (
        "enforce without a bot check",
        {"BEACON_MODE": "enforce", "MINT_LIMITER_NAMESPACE_ID": MINT_NS},
    ),
    (
        "enforce with none",
        {
            "BEACON_MODE": "enforce",
            "MINT_LIMITER_NAMESPACE_ID": MINT_NS,
            "BEACON_BOT_CHECK": "none",
        },
    ),
    (
        "enforce with turnstile",
        {
            "BEACON_MODE": "enforce",
            "MINT_LIMITER_NAMESPACE_ID": MINT_NS,
            "BEACON_BOT_CHECK": "turnstile",
        },
    ),
    (
        "enforce without a namespace",
        {"BEACON_MODE": "enforce", "BEACON_BOT_CHECK": "pow"},
    ),
    (
        "enforce near-miss",
        {"BEACON_MODE": "enforced", "MINT_LIMITER_NAMESPACE_ID": MINT_NS},
    ),
    (
        "capitalized enforce",
        {"BEACON_MODE": "Enforce", "MINT_LIMITER_NAMESPACE_ID": MINT_NS},
    ),
    ("capitalized", {"BEACON_MODE": "Observe", "MINT_LIMITER_NAMESPACE_ID": MINT_NS}),
    ("true", {"BEACON_MODE": "true", "MINT_LIMITER_NAMESPACE_ID": MINT_NS}),
    (
        "quote injection",
        {"BEACON_MODE": 'observe"\nx = "y', "MINT_LIMITER_NAMESPACE_ID": MINT_NS},
    ),
    ("no namespace", {"BEACON_MODE": "observe"}),
    (
        "namespace not a number",
        {"BEACON_MODE": "observe", "MINT_LIMITER_NAMESPACE_ID": "12ab"},
    ),
    (
        "namespace newline",
        {"BEACON_MODE": "observe", "MINT_LIMITER_NAMESPACE_ID": "12\n34"},
    ),
    (
        "namespace zero",
        {"BEACON_MODE": "observe", "MINT_LIMITER_NAMESPACE_ID": "0"},
    ),
    (
        "namespace leading zero",
        {"BEACON_MODE": "observe", "MINT_LIMITER_NAMESPACE_ID": "0123"},
    ),
    (
        "enforce namespace zero",
        {
            "BEACON_MODE": "enforce",
            "BEACON_BOT_CHECK": "pow",
            "MINT_LIMITER_NAMESPACE_ID": "0",
        },
    ),
    (
        "namespace placeholder",
        {"BEACON_MODE": "observe", "MINT_LIMITER_NAMESPACE_ID": "1004"},
    ),
    (
        "namespace equals clicks",
        {"BEACON_MODE": "observe", "MINT_LIMITER_NAMESPACE_ID": "4242"},
    ),
    (
        "namespace equals views",
        {"BEACON_MODE": "observe", "MINT_LIMITER_NAMESPACE_ID": "4343"},
    ),
]


@pytest.mark.parametrize(("label", "extra"), BAD, ids=[b[0] for b in BAD])
def test_a_bad_value_fails_closed(
    tmp_path: Path, label: str, extra: dict[str, str]
) -> None:
    assert _run(tmp_path, extra).returncode != 0, label


@pytest.mark.parametrize(
    ("extra", "ok"),
    [
        ({}, True),
        ({"BEACON_MODE": "off"}, True),
        ({"BEACON_MODE": "observe", "MINT_LIMITER_NAMESPACE_ID": MINT_NS}, True),
        ({"BEACON_MODE": "observe"}, False),
        ({"BEACON_MODE": "enforce", "MINT_LIMITER_NAMESPACE_ID": MINT_NS}, False),
        (
            {
                "BEACON_MODE": "enforce",
                "MINT_LIMITER_NAMESPACE_ID": MINT_NS,
                "BEACON_BOT_CHECK": "pow",
            },
            True,
        ),
        (
            {
                "BEACON_MODE": "enforce",
                "MINT_LIMITER_NAMESPACE_ID": MINT_NS,
                "BEACON_BOT_CHECK": "both",
            },
            True,
        ),
        ({"BEACON_MODE": "enforce", "BEACON_BOT_CHECK": "pow"}, False),
        ({"BEACON_MODE": "Observe", "MINT_LIMITER_NAMESPACE_ID": MINT_NS}, False),
    ],
)
def test_check_configuration_applies_the_same_rule(
    extra: dict[str, str], ok: bool
) -> None:
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["deploy"][
        "steps"
    ]
    script = [s for s in steps if s.get("name") == "Check configuration"][0]["run"]
    env = {
        **BASE,
        "CLOUDFLARE_ACCOUNT_ID": "acct",
        "PAGES_PROJECT": "proj",
        **extra,
    }
    done = subprocess.run(  # noqa: S603 - fixed argv and sample values
        ["/bin/bash", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (done.returncode == 0) is ok, done.stdout + done.stderr


def test_the_budget_gate_step_sees_the_mode() -> None:
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["deploy"][
        "steps"
    ]
    gate = [s for s in steps if s.get("name") == "Check the page-view write budget"]
    assert len(gate) == 1
    assert gate[0]["env"]["BEACON_MODE"] == "${{ vars.BEACON_MODE }}"


@pytest.mark.parametrize("workflow_name", ["deploy-test.yml", "deploy-worker.yml"])
@pytest.mark.parametrize(
    "value", ["", "none", "turnstile", "pow", "both", "bad", "POW"]
)
@pytest.mark.parametrize("mode", ["", "off", "observe", "enforce"])
def test_bot_selector_validation(workflow_name: str, value: str, mode: str) -> None:
    text = (ROOT / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
    check = text.split("- name: Check configuration", 1)[1]
    script = check.split('case "${BEACON_BOT_CHECK:-}" in', 1)[1].split("esac", 1)[0]
    done = subprocess.run(  # noqa: S603 - fixed workflow script and sample values
        ["/bin/bash", "-c", 'case "${BEACON_BOT_CHECK:-}" in' + script + "esac"],
        env={"BEACON_BOT_CHECK": value, "BEACON_MODE": mode},
        capture_output=True,
        text=True,
        check=False,
    )
    ok = value in ("", "none") or (
        value in ("turnstile", "pow", "both") and mode in ("observe", "enforce")
    )
    assert (done.returncode == 0) is ok
    if value in ("turnstile", "pow", "both") and mode not in ("observe", "enforce"):
        assert (
            f"BEACON_BOT_CHECK={value} requires BEACON_MODE=observe or enforce"
            in done.stdout
        )
    if value in ("bad", "POW"):
        assert "none, turnstile, pow or both" in done.stdout


@pytest.mark.parametrize(
    ("mode", "limit"), [("none", 6), ("turnstile", 6), ("pow", 12), ("both", 12)]
)
def test_mint_limiter_matches_bot_check(tmp_path: Path, mode: str, limit: int) -> None:
    done = _run(
        tmp_path,
        {
            "BEACON_MODE": "observe",
            "MINT_LIMITER_NAMESPACE_ID": MINT_NS,
            "BEACON_BOT_CHECK": mode,
        },
    )
    assert done.returncode == 0, done.stderr
    assert next(
        r for r in _data(tmp_path)["ratelimits"] if r["name"] == "MINT_LIMITER"
    )["simple"] == {"limit": limit, "period": 60}


@pytest.mark.parametrize("workflow_name", ["deploy-test.yml", "deploy-worker.yml"])
@pytest.mark.parametrize("bot", ["", "none", "turnstile", "pow", "both"])
def test_enforce_needs_pow_or_both_in_the_validation_step(
    workflow_name: str, bot: str
) -> None:
    """Enforce is selectable only together with the proof of work bot check."""
    text = (ROOT / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
    check = text.split("- name: Check configuration", 1)[1]
    script = check.split('case "${BEACON_MODE:-}" in', 1)[1].split("esac", 1)[0]
    done = subprocess.run(  # noqa: S603 - fixed workflow script and sample values
        ["/bin/bash", "-c", 'case "${BEACON_MODE:-}" in' + script + "esac"],
        env={
            "BEACON_MODE": "enforce",
            "BEACON_BOT_CHECK": bot,
            "MINT_LIMITER_NAMESPACE_ID": MINT_NS,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    ok = bot in ("pow", "both")
    assert (done.returncode == 0) is ok, done.stdout + done.stderr
    if not ok:
        assert "enforce requires BEACON_BOT_CHECK to be pow or both" in done.stdout


@pytest.mark.parametrize("bot", ["pow", "both"])
def test_enforce_writes_the_mode_and_the_mint_limiter(tmp_path: Path, bot: str) -> None:
    done = _run(
        tmp_path,
        {
            "BEACON_MODE": "enforce",
            "BEACON_BOT_CHECK": bot,
            "MINT_LIMITER_NAMESPACE_ID": MINT_NS,
        },
    )
    assert done.returncode == 0, done.stderr
    data = _data(tmp_path)
    assert data["vars"]["BEACON_MODE"] == "enforce"
    assert data["vars"]["BEACON_BOT_CHECK"] == bot
    limiter = next(r for r in data["ratelimits"] if r["name"] == "MINT_LIMITER")
    assert limiter["namespace_id"] == MINT_NS
    assert limiter["simple"] == {"limit": 12, "period": 60}
    text = (tmp_path / "wrangler.deploy.toml").read_text(encoding="utf-8")
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "BEACON_HMAC_KEY" not in code  # the key is a Worker secret, never written


def test_enforce_mint_limiter_must_differ_from_the_other_namespaces(
    tmp_path: Path,
) -> None:
    done = _run(
        tmp_path,
        {
            "BEACON_MODE": "enforce",
            "BEACON_BOT_CHECK": "pow",
            "MINT_LIMITER_NAMESPACE_ID": "4242",
        },
    )
    assert done.returncode != 0
    assert "must differ" in done.stdout


def test_the_deploy_never_reads_the_hmac_key() -> None:
    """BEACON_HMAC_KEY is a Worker secret CI cannot see. The Worker is the guard:
    enforce without a usable key counts nothing as verified and sets the health
    flag (worker/test/click_enforce_flow.test.ts)."""
    for name in ("deploy-test.yml", "deploy-worker.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        code = "\n".join(
            ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
        )
        assert "BEACON_HMAC_KEY" not in code, name


def test_worker_workflow_wires_enforce_like_observe() -> None:
    """deploy-worker.yml: the mint namespace is a limiter for observe and enforce."""
    text = (ROOT / ".github" / "workflows" / "deploy-worker.yml").read_text(
        encoding="utf-8"
    )
    assert text.count('[ "${BEACON_MODE:-}" = "enforce" ]; then limiters') == 2
    assert "enforce is not available" not in text
    assert "enforce is not available" not in WORKFLOW.read_text(encoding="utf-8")


@pytest.mark.parametrize("workflow_name", ["deploy-test.yml", "deploy-worker.yml"])
@pytest.mark.parametrize("ns", ["0", "00", "0123", "-5", "1234567890123", "12ab"])
@pytest.mark.parametrize("mode", ["observe", "enforce"])
def test_validation_step_rejects_a_bad_mint_namespace(
    workflow_name: str, ns: str, mode: str
) -> None:
    """Both workflows use the same namespace rule: 1 to 12 digits, no leading zero."""
    text = (ROOT / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
    check = text.split("- name: Check configuration", 1)[1]
    script = check.split('case "${BEACON_MODE:-}" in', 1)[1].split("esac", 1)[0]
    done = subprocess.run(  # noqa: S603 - fixed workflow script and sample values
        ["/bin/bash", "-c", 'case "${BEACON_MODE:-}" in' + script + "esac"],
        env={
            "BEACON_MODE": mode,
            "BEACON_BOT_CHECK": "pow",
            "MINT_LIMITER_NAMESPACE_ID": ns,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode != 0, done.stdout
    assert "MINT_LIMITER_NAMESPACE_ID" in done.stdout
