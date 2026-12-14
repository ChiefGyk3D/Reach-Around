# SPDX-License-Identifier: Apache-2.0
"""The kit limits table in docs/deploy.md must match its arithmetic and the Worker."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_START = "## Kit limits and the daily write budget"
_END = "## Secrets and Doppler"
_WRITES = {
    "gate": 5,
    "view": 2,
    "alert": 1,
    "send": 7,
    "inquiry": 1,
    "claim": 1,
    "claimDelete": 1,
}
_RESERVE = 10_000
_PAGE_VIEWS = 24 * 150 * 9 + 2_540
# MINT_CLAIMS_PER_HOUR default: 2 x (480 + 120) (#1196, derivation test below)
_MINT_PER_HOUR = 1200
_MINT_ON = 24 * _MINT_PER_HOUR * 4  # four writes per claim (#1169)
_MINT = 0  # the default is beacon off: no mint writes are reserved (#1196)
_CLICKS = 300_501
_FUNNEL = 758  # Free profile, one site, no link ids (worker/src/funnelcaps.ts)
_MARGIN = 5_000


def _section() -> str:
    text = (ROOT / "docs" / "deploy.md").read_text(encoding="utf-8")
    return text[text.index(_START) : text.index(_END)]


def _defaults(section: str) -> dict[str, int]:
    return {
        m.group(1): int(m.group(2))
        for m in re.finditer(r"^\| `([A-Z0-9_]+)` \| [^|]+ \| (\d+) \|", section, re.M)
    }


def test_defaults_table_collected_every_variable() -> None:
    assert set(_defaults(_section())) == {
        "ROUTE_BUDGET_GATE",
        "ROUTE_BUDGET_VIEW",
        "MAX_LEADS",
        "MAX_KIT_EVENTS",
        "DAILY_ALERT_BUDGET",
        "DAILY_SEND_BUDGET",
        "D1_DAILY_WRITE_QUOTA",
        "CLICK_DAILY_WRITE_CEILING",
    }


def test_worst_case_table_adds_up_and_is_under_the_warning_line() -> None:
    section = _section()
    d = _defaults(section)
    expected = {
        "gate": 24 * d["ROUTE_BUDGET_GATE"] * _WRITES["gate"],
        # the single-use claim row each solved gate challenge adds (#650)
        "gate claim rows": 24 * d["ROUTE_BUDGET_GATE"] * _WRITES["claim"],
        # the later delete of each claim row by the counter purge (#1169)
        "gate claim deletes": 24 * d["ROUTE_BUDGET_GATE"] * _WRITES["claimDelete"],
        "view": 24 * d["ROUTE_BUDGET_VIEW"] * _WRITES["view"],
        "alert": d["DAILY_ALERT_BUDGET"] * _WRITES["alert"],
        "send": d["DAILY_SEND_BUDGET"] * _WRITES["send"],
        # an inquiry is capped by the daily alert budget (worker/src/kit/inquiry.ts)
        "inquiry": d["DAILY_ALERT_BUDGET"] * _WRITES["inquiry"],
    }
    rows = {
        m.group(1): int(m.group(2))
        for m in re.finditer(
            r"^\| (gate|gate claim rows|gate claim deletes|view|alert|send|inquiry)"
            r" \|.*\| (\d+) \|$",
            section,
            re.M,
        )
    }
    assert rows == expected
    total = sum(expected.values()) + _RESERVE
    combined = total + _PAGE_VIEWS + _MINT + _CLICKS + _FUNNEL + _MARGIN
    assert f"**{combined}**" in section
    assert f"{combined + 24 * 150 + _MINT_ON} in all" in section
    assert f"| page views, rollup and purge | | | {_PAGE_VIEWS} |" in section
    assert f"| mint claims (beacon mint off) | 0 per hour | 4 | {_MINT} |" in section
    assert "gate x (5 + 1 claim + 1 claim delete)" in section
    assert f"| clicks (enforced ceiling, all sites) | | | {_CLICKS} |" in section
    funnel_row = f"| click funnel (Free profile, one site, no link ids) | | | {_FUNNEL}"
    assert f"{funnel_row} |" in section
    assert f"| margin | | | {_MARGIN} |" in section
    assert f"| kit purge reserve | | | {_RESERVE} |" in section
    assert (
        "solved challenge" in section and "3,600" in section
    )  # #650: the per-network figure
    assert combined <= d["D1_DAILY_WRITE_QUOTA"] * 0.8
    assert f"{round(100 * combined / d['D1_DAILY_WRITE_QUOTA'], 1)} percent" in section


def test_doc_defaults_match_the_worker_source() -> None:
    src = (ROOT / "worker" / "src" / "kit" / "budgets.ts").read_text(encoding="utf-8")
    d = _defaults(_section())
    pairs = {
        "routeGatePerHour": "ROUTE_BUDGET_GATE",
        "routeViewPerHour": "ROUTE_BUDGET_VIEW",
        "maxLeads": "MAX_LEADS",
        "maxKitEvents": "MAX_KIT_EVENTS",
        "dailyAlertBudget": "DAILY_ALERT_BUDGET",
        "dailySendBudget": "DAILY_SEND_BUDGET",
        "d1DailyWriteQuota": "D1_DAILY_WRITE_QUOTA",
    }
    block = src[src.index("export const DEFAULTS") : src.index("} as const;")]
    for field, var in pairs.items():
        m = re.search(rf"{field}: ([0-9_]+)", block)
        assert m is not None, field
        assert int(m.group(1).replace("_", "")) == d[var], var
    wr = src[src.index("export const WRITES_PER_OP") :].split(";")[0]
    for name, n in _WRITES.items():
        assert re.search(rf"{name}: {n}\b", wr), name
    assert f"PURGE_RESERVE = {_RESERVE:_}" in src
    # The page-view figure is derived (worker/src/pvlimits.ts) from the default
    # hourly budgets; the derivation must still give the documented number.
    pv = (ROOT / "worker" / "src" / "pvlimits.ts").read_text(encoding="utf-8")
    human_m = re.search(r"DEFAULT_HUMAN_PER_HOUR = (\d+)", pv)
    bot_m = re.search(r"DEFAULT_BOT_PER_HOUR = (\d+)", pv)
    assert human_m is not None and bot_m is not None
    human, bot = int(human_m.group(1)), int(bot_m.group(1))
    rows = re.search(r"PV_WRITES_PER_VIEW = (\d+);", pv)
    assert rows is not None
    fixed = re.search(r"PV_FIXED_DAILY_WRITES = ([0-9_]+)", pv)
    assert fixed is not None
    derived = 24 * (human + bot) * int(rows.group(1)) + int(
        fixed.group(1).replace("_", "")
    )
    assert derived == _PAGE_VIEWS
    assert "PAGE_VIEW_DAILY_WRITES = pageViewDailyWrites({})" in src
    assert "CLICK_DAILY_WRITES = CLICK_ACCOUNT_DAILY_WRITES" in src
    cc = (ROOT / "worker" / "src" / "clickceiling.ts").read_text(encoding="utf-8")
    ceiling = re.search(r"CLICK_ADMIT_CEILING = ([0-9_]+)", cc)
    drops = re.search(r"CLICK_DROP_COUNT_CAP = ([0-9_]+)", cc)
    flag = re.search(r"CLICK_SETUP_FLAG_WRITES = ([0-9_]+)", cc)
    assert ceiling is not None and drops is not None and flag is not None
    assert (
        int(ceiling.group(1).replace("_", ""))
        + int(drops.group(1).replace("_", ""))
        + int(flag.group(1).replace("_", ""))
        == _CLICKS
    )
    assert (
        "CLICK_ACCOUNT_DAILY_WRITES = CLICK_ADMIT_CEILING + CLICK_DROP_COUNT_CAP"
        " + CLICK_SETUP_FLAG_WRITES" in cc
    )
    assert f"COMBINED_MARGIN = {_MARGIN:_}" in src


def test_click_ceiling_section_states_the_enforced_numbers() -> None:
    """The click ceiling paragraph quotes the enforced constants, no old figure."""
    cc = (ROOT / "worker" / "src" / "clickceiling.ts").read_text(encoding="utf-8")

    def const(name: str) -> int:
        m = re.search(rf"{name} = ([0-9_]+);", cc)
        assert m is not None, name
        return int(m.group(1).replace("_", ""))

    ceiling = const("CLICK_ADMIT_CEILING")
    reserve = const("CLICK_FIRST_RESERVE_PERCENT")
    lane = const("CLICK_UNVERIFIED_PERCENT")
    slices = const("CLICK_HOUR_SLICES")
    text = (ROOT / "docs" / "deploy.md").read_text(encoding="utf-8")
    start = text.index("**Click write ceiling")
    para = text[start : text.index("**Click funnel in the check", start)]
    assert f"ceiling on its write charge of {ceiling}" in para
    total = ceiling + const("CLICK_DROP_COUNT_CAP") + const("CLICK_SETUP_FLAG_WRITES")
    assert f"ceiling plus drop cap plus the setup flag, {total}" in para
    # the charge is documented as a conservative bound, with the
    # changed-rows range, not "the rows it writes"
    assert "deliberately conservative upper bound" in para
    assert "6 to 9 rows" in para and "9 to 13" in para
    assert "really writes" not in text
    assert "best-effort shared pool" in para
    assert reserve == 20 and "that 20 percent is held back" in para
    assert f"at most {lane} percent of the share" in para
    assert slices == 12 and "one twelfth of the share" in para
    # the old ceiling's arithmetic is gone from the paragraph
    # (the old figure is named only as history)
    for stale in ("8000", "750 clicks", "7500 over 10 rows", "(6 rows)"):
        assert stale not in para
    # the docs say the same quota the Worker defaults to
    quota = _defaults(_section())["D1_DAILY_WRITE_QUOTA"]
    assert quota == 1_600_000
    assert 50_000_000 // 31 >= quota
    assert "100,000-row free plan figure" not in text
    # the click ceiling is a documented setting with the Worker's default
    # and range, and a Free-plan value
    row = re.search(
        r"^\| `CLICK_DAILY_WRITE_CEILING` \| (\d+) to (\d+) \| (\d+) \|", text, re.M
    )
    assert row is not None
    assert (int(row.group(1)), int(row.group(2)), int(row.group(3))) == (
        const("CLICK_CEILING_MIN"),
        const("CLICK_CEILING_MAX"),
        ceiling,
    )
    free_pair = (
        "set `D1_DAILY_WRITE_QUOTA` to `100000`, this to `7500` "
        "and `MINT_CLAIMS_PER_HOUR` to `60`"
    )
    assert free_pair in text
    # the free-plan pair fits: kit 49640 (claim rows and their deletes counted,
    # #650, #1169) + page views
    # + funnel + margin + ceiling + drop cap. It is under the quota but above
    # 80 percent since the claim rows, so the check warns; the docs say so.
    free = 49_640 + _PAGE_VIEWS + _FUNNEL + _MARGIN + 7_500
    free += const("CLICK_DROP_COUNT_CAP") + const("CLICK_SETUP_FLAG_WRITES")
    assert free == 98_339
    assert 100_000 * 0.8 < free <= 100_000
    assert "98.3 percent of the quota" in text
    # with the beacon mint on, the derived mint default alone is over the Free
    # quota, so the Free pair also lowers the mint cap to 60 (5,760 writes)
    assert _MINT_ON > 100_000 - free
    observe = free + 24 * 150
    assert observe == 101_939 > 100_000
    assert "101939" in text
    assert observe + 24 * 60 * 4 == 107_699 > 100_000
    assert "107.7 percent with the mint on" in text
    assert "`MINT_CLAIMS_PER_HOUR` to `60`" in text
    # an invalid click ceiling is documented as the exception to
    # "every reservation refuses"
    assert "or any value is invalid, every reservation refuses" not in text
    assert "every limit then refuses" not in text
    assert "is the one exception: it refuses clicks and fails the deploy check" in text
    toml = (ROOT / "worker" / "wrangler.toml").read_text(encoding="utf-8")
    assert "every limit then refuses" not in toml
    assert "invalid CLICK_DAILY_WRITE_CEILING refuses clicks" in toml
    # plain statements: the lane switch is not written by the workflow,
    # and an out-of-band ceiling is not re-checked
    assert "the deploy workflow does not write this variable" in text
    assert "is not re-checked at runtime" in text
    assert "costs one D1 call" in text
    assert "cf-<site>_<link>" in text and "cf-<site>-<link>" not in text
    workflow = (ROOT / ".github" / "workflows" / "deploy-test.yml").read_text(
        encoding="utf-8"
    )
    assert "BEACON_LANE_CAP_ENFORCED" not in workflow
    # the secret requirement, the health condition and the lane switch are documented
    assert "The hashing secret is required on every Worker that counts clicks" in text
    assert "click_setup_invalid" in text
    assert "BEACON_LANE_CAP_ENFORCED" in text


def _rate_limit(name: str) -> tuple[int, int]:
    """(limit, period) of a commented placeholder rate-limit block in wrangler.toml."""
    text = (ROOT / "worker" / "wrangler.toml").read_text(encoding="utf-8")
    m = re.search(
        rf'^# name = "{name}"\n(?:#[^\n]*\n)*?#\s+limit = (\d+)\n#\s+period = (\d+)',
        text,
        re.M,
    )
    assert m is not None, name
    return int(m.group(1)), int(m.group(2))


def test_one_client_cannot_spend_an_hours_view_budget_alone() -> None:
    # The per-client view allowance, taken for a whole hour, must stay below the
    # default hourly view budget: one address can never exhaust it by itself (two
    # or more can; the edge rule and the budget itself cover that).
    limit, period = _rate_limit("KIT_VIEW_LIMITER")
    per_hour = limit * (3600 // period)
    budget = _defaults(_section())["ROUTE_BUDGET_VIEW"]
    assert per_hour < budget, (limit, period, budget)
    # and the gate's per-client allowance stays below its own budget
    g_limit, g_period = _rate_limit("GATE_LIMITER")
    assert g_limit * (3600 // g_period) < _defaults(_section())["ROUTE_BUDGET_GATE"]


def test_the_pin_bites_on_a_too_generous_allowance() -> None:
    # Negative case for the rule above: 10 per 60 s is 600 an hour, over 300.
    assert 10 * (3600 // 60) >= _defaults(_section())["ROUTE_BUDGET_VIEW"]


def test_claim_purge_is_documented() -> None:
    text = (ROOT / "docs" / "deploy.md").read_text(encoding="utf-8")
    start = text.index("**Worst-case daily writes.**")
    para = text[start : text.index("\n\n", start)]
    assert "one insert and one delete per claim row" in para
    assert "54,620" in para and "211,340" in para
    assert "59,108" in para and "229,340" in para
    start = text.index("**Page-view enforce design.**")
    enforce = text[start : text.index("\n\n", start)]
    assert "keeps one day" in enforce and "D+2 00:00 UTC" in enforce
    failure_modes = (ROOT / "docs" / "failure-modes.md").read_text(encoding="utf-8")
    assert "Claim purge" in failure_modes


def test_mint_defaults_are_derived_from_the_verified_view_budgets() -> None:
    pv = (ROOT / "worker" / "src" / "pvlimits.ts").read_text(encoding="utf-8")

    def num(name: str) -> int:
        m = re.search(rf"{name} = (\d+);", pv)
        assert m is not None, name
        return int(m.group(1))

    account = num("DEFAULT_ACCOUNT_HUMAN_PER_HOUR") + num(
        "DEFAULT_ACCOUNT_BOT_PER_HOUR"
    )
    site = num("DEFAULT_HUMAN_PER_HOUR") + num("DEFAULT_BOT_PER_HOUR")
    # one mint per verified view and one per click (every token is single use)
    acct_expr = "2 * (DEFAULT_ACCOUNT_HUMAN_PER_HOUR + DEFAULT_ACCOUNT_BOT_PER_HOUR)"
    site_expr = "2 * (DEFAULT_HUMAN_PER_HOUR + DEFAULT_BOT_PER_HOUR)"
    assert f"DEFAULT_MINT_CLAIMS_PER_HOUR = {acct_expr}" in pv
    assert f"DEFAULT_MINT_CLAIMS_PER_SITE_HOUR = {site_expr}" in pv
    assert _MINT_PER_HOUR == 2 * account
    assert 24 * _MINT_PER_HOUR * 4 == _MINT_ON
    text = (ROOT / "docs" / "deploy.md").read_text(encoding="utf-8")
    assert (
        f"Optional account-wide hourly proof claim cap, default {_MINT_PER_HOUR}"
        in text
    )
    assert f"Optional per-site hourly proof claim cap, default {2 * site}" in text


def test_click_claims_are_documented_and_match_the_worker() -> None:
    """Click enforce claim rows: charge, purge share, shared capacity (#1143)."""
    text = (ROOT / "docs" / "deploy.md").read_text(encoding="utf-8")
    start = text.index("**Clicks in enforce mode (hardening, #1143).**")
    para = text[start : text.index("\n\n", start)]
    cc = (ROOT / "worker" / "src" / "clickceiling.ts").read_text(encoding="utf-8")
    # smallest verified charge: the literal terms of the unlisted cost, plus the claim
    base = re.search(
        r"return \(on\.claim === true \? 1 : 0\) \+ ((?:\d \+ )+\d) \+", cc
    )
    assert base is not None
    smallest = 1 + sum(int(n) for n in base.group(1).split(" + "))
    assert smallest == 10 and "the ceiling over 10" in text
    match = re.search(r"CLICK_ADMIT_CEILING = ([0-9_]+)", cc)
    assert match is not None
    ceiling = int(match.group(1).replace("_", ""))
    assert f"{ceiling // smallest:,} a day at the default ceiling" in para
    assert "half the purge capacity" in para and "48,000" in para
    assert "same prefix and purge as the views" in para
