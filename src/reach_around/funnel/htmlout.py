# SPDX-License-Identifier: Apache-2.0
# ruff: noqa: E501  (inline HTML and SVG string literals)
"""The owner report as one self-contained HTML file (#438).

Rendered from ``owner_view``, which is derived from the floored report and
nothing else, so the page can show no figure the floored JSON does not hold.
The file has inline CSS and inline SVG, no script, no font, no image, no link
that loads anything, and a content security policy that blocks every request
the page could make. It is dark only, has no animation, and uses tokenized
borders on its report plates (there are no buttons). It is for the owner to
open locally; it is not a public page and the site build never includes it.

Gaps (UTC days with no exported rows) are drawn as gaps; a day under the floor
is drawn as a tick on the baseline, never as zero. Axis labels print only 0 and
the largest printed value.
"""

from __future__ import annotations

from datetime import UTC, datetime
from html import escape
from typing import Any

from reach_around.funnel.owner import CAPPED_NOTE, LINK_RATE_LABEL, RATE_LABEL

CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
    "base-uri 'none'; form-action 'none'"
)
BELOW = "below the privacy floor"

CSS = """
:root{color-scheme:dark;--ra-brand-amber:#FBB03B;--ra-brand-on-amber:#1A1A1A;
--ra-brand-ground:#0F0F0F;--ra-brand-surface:#202020;--ra-brand-text:#F0F0F0;
--ra-brand-muted:#B5ADA2;--ra-brand-rule:#3A3530;--ra-brand-carbon:#181818;
--ra-brand-carbon-line:#282828;--ra-brand-plate:#281808;--ra-brand-amber-deep:#AF6A0E;
--ra-font-body:Jost,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
--ra-font-heading:var(--ra-font-body);--ra-text-xs:.8rem;--ra-text-sm:.875rem;
--ra-text-md:clamp(1.125rem,1.07rem + .2vw,1.25rem);
--ra-text-xl:clamp(1.75rem,1.5rem + .9vw,2.25rem);
--ra-text-2xl:clamp(2rem,1.3rem + 3vw,3.25rem);--ra-line-height:1.5;
--ra-space-1:.25rem;--ra-space-2:.5rem;--ra-space-3:.75rem;--ra-space-4:1rem;
--ra-space-5:1.5rem;--ra-space-6:2.5rem;--ra-radius-square:0;
--ra-rule-width:1px;--ra-rule-accent-width:3px;--ra-component-tick-size:.875rem;
--ra-component-title-tracking:.04em;
--bg:#0f0f0f;--panel:#202020;--row:#181818;--text:#f0f0f0;
--muted:#b5ada2;--views:#8ab4ff;--clicks:#fbb03b;--bar:#fbb03b;
--axis:#b5ada2;--gap:#2a2f39}
*{box-sizing:border-box}
body{margin:0;background:var(--ra-brand-ground);color:var(--ra-brand-text);
font:16px/var(--ra-line-height) var(--ra-font-body)}
main{max-width:90rem;margin:0 auto;padding:var(--ra-space-5) var(--ra-space-4) var(--ra-space-6)}
header{max-width:72rem}
h1,h2,h3{font-family:var(--ra-font-heading)}
h1{font-size:var(--ra-text-2xl);line-height:1.1;margin:0 0 var(--ra-space-2)}
h2,h3{font-size:var(--ra-text-md);margin:0 0 var(--ra-space-3)}
p{margin:var(--ra-space-1) 0}
.muted,.note{color:var(--ra-brand-muted)}
.note{font-size:var(--ra-text-sm)}
.grid{display:grid;gap:var(--ra-space-4);margin-top:var(--ra-space-4)}
.tiles,.charts,.cols,.cols2{grid-template-columns:minmax(0,1fr)}
.report-overview{margin-top:var(--ra-space-5);padding:var(--ra-space-4) 0}
.report-overview>h2{color:var(--ra-brand-amber);font-size:var(--ra-text-xl)}
.report-details{margin-top:var(--ra-space-5)}
.funnel{margin-top:var(--ra-space-5)}
.funnel>h2{color:var(--ra-brand-amber);font-size:var(--ra-text-xl)}
.ra-c-plate{box-sizing:border-box;padding:var(--ra-space-4);
background-color:var(--ra-brand-surface);color:var(--ra-brand-text);
border:var(--ra-rule-width) solid var(--ra-brand-rule);border-radius:var(--ra-radius-square)}
.ra-c-plate--carbon{background-color:var(--ra-brand-carbon);border-color:var(--ra-brand-carbon-line)}
.ra-c-plate--amber{background-color:var(--ra-brand-plate);border-color:var(--ra-brand-amber-deep);
border-top:var(--ra-rule-accent-width) solid var(--ra-brand-amber)}
.ra-c-plate-title{margin:0 0 var(--ra-space-2);font-family:var(--ra-font-heading);
font-size:var(--ra-text-md);letter-spacing:var(--ra-component-title-tracking);color:var(--ra-brand-text)}
.ra-c-ticks{--ra-c-tick:var(--ra-component-tick-size);--ra-c-tick-line:var(--ra-rule-accent-width);
position:relative;isolation:isolate}
.ra-c-ticks::before{content:"";position:absolute;inset:calc(var(--ra-space-1) * -1);z-index:-1;
pointer-events:none;background:
linear-gradient(var(--ra-brand-amber),var(--ra-brand-amber)) top left/var(--ra-c-tick) var(--ra-c-tick-line),
linear-gradient(var(--ra-brand-amber),var(--ra-brand-amber)) top left/var(--ra-c-tick-line) var(--ra-c-tick),
linear-gradient(var(--ra-brand-amber),var(--ra-brand-amber)) top right/var(--ra-c-tick) var(--ra-c-tick-line),
linear-gradient(var(--ra-brand-amber),var(--ra-brand-amber)) top right/var(--ra-c-tick-line) var(--ra-c-tick),
linear-gradient(var(--ra-brand-amber),var(--ra-brand-amber)) bottom left/var(--ra-c-tick) var(--ra-c-tick-line),
linear-gradient(var(--ra-brand-amber),var(--ra-brand-amber)) bottom left/var(--ra-c-tick-line) var(--ra-c-tick),
linear-gradient(var(--ra-brand-amber),var(--ra-brand-amber)) bottom right/var(--ra-c-tick) var(--ra-c-tick-line),
linear-gradient(var(--ra-brand-amber),var(--ra-brand-amber)) bottom right/var(--ra-c-tick-line) var(--ra-c-tick);
background-repeat:no-repeat}
.tile{min-width:0}
.tile .big{font-size:var(--ra-text-2xl);font-weight:600;line-height:1.1;color:var(--ra-brand-amber)}
.tile .label{color:var(--ra-brand-muted)}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:5px 8px;vertical-align:middle}
th{color:var(--ra-brand-muted);font-weight:600;font-size:var(--ra-text-xs)}
td.n,th.n{text-align:right}
tbody tr:nth-child(odd){background:var(--ra-brand-carbon)}
.bar{display:block;height:8px;background:var(--bar)}
.barcell{width:30%}
svg{width:100%;height:auto;display:block}
svg{min-width:640px}
.legend{display:flex;flex-wrap:wrap;gap:4px 16px;margin:6px 0;font-size:.9rem}
.sw{display:inline-block;width:12px;height:12px;vertical-align:-1px;margin-right:5px}
details{margin-top:8px}
summary{cursor:pointer;color:var(--muted)}
.tabs{display:flex;gap:var(--ra-space-2);margin-bottom:var(--ra-space-3)}
.tabs label{display:flex;align-items:center;min-height:44px;padding:var(--ra-space-2) var(--ra-space-4);border:1px solid var(--ra-brand-rule);background:var(--ra-brand-carbon);color:var(--ra-brand-text)}
.tab-radio{position:absolute;opacity:0;pointer-events:none}
#links-tab:checked~.tabs label[for="links-tab"],#social-icons-tab:checked~.tabs label[for="social-icons-tab"]{border-color:var(--ra-brand-amber);color:var(--ra-brand-amber)}
#social-icons-panel{display:none}#social-icons-tab:checked~#links-panel{display:none}#social-icons-tab:checked~#social-icons-panel{display:block}
.wrap{max-width:100%;overflow-x:auto}
@media(min-width:48rem){main{padding-inline:var(--ra-space-5)}.tiles{grid-template-columns:repeat(3,minmax(0,1fr))}
.charts,.cols,.cols2{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(min-width:70rem){.cols{grid-template-columns:repeat(3,minmax(0,1fr))}}
"""


WORDS = {
    "below_floor": BELOW,
    "withheld": "withheld (a small remainder could be recovered)",
    "not_in_export": "not in this export",
    "gap": "no data for this day",
    "unavailable": "n/a",
}


def _cell(value: int | float | None, status: str) -> str:
    """A figure, or the word for why it is not printed."""
    if status == "ok" and value is not None:
        return str(value)
    return WORDS.get(status, "n/a")


def _rate_text(value: float | None, capped: bool) -> str:
    if value is None:
        return "n/a"
    return f"{value}" + (" (capped)" if capped else "")


def _change(percent: float | None, label: str) -> str:
    if percent is None:
        return f"{label}: n/a (needs two printable figures)"
    sign = "+" if percent > 0 else ""
    return f"{label}: {sign}{percent}% against the previous window"


SPANS_GAP_LABEL = "Spans a collection gap: counts cover only the time collected."


def _coverage_note(view: dict[str, Any]) -> str:
    c = view["coverage"]
    if not c["spans_gap"]:
        return ""
    return (
        f'<p class="note">Collection gaps in this window: {c["gap_days"]} full-day '
        f"gaps, {c['partial_days']} partial days. A gap is unknown time, not a zero; "
        "the figures below count only the time collected.</p>"
    )


def _tile(name: str, tile: dict[str, Any], view: dict[str, Any]) -> str:
    prev = view["tiles"]["previous_window"]
    window = (
        f"{escape(prev['since'])} to {escape(prev['until'])} UTC"
        if prev["since"]
        else "no previous window"
    )
    released = view["released"]
    if name == "click_rate":
        big = _cell(tile["value"], tile["state"])
        small = RATE_LABEL
        if tile["capped"]:
            small += f". {CAPPED_NOTE}"
        pts = tile["change_points"]
        if pts is None:
            chg = "Change: n/a (needs two printable rates)"
        else:
            chg = f"Change: {'+' if pts > 0 else ''}{pts} points against the previous window"
        title = "Click rate"
    else:
        big = _cell(tile["value"], tile["state"])
        small = "likely-human page views" if name == "views" else "link clicks"
        chg = _change(tile["change_percent"], "Change")
        title = "Views" if name == "views" else "Clicks"
    if released:
        chg_html = ""
    else:
        chg_html = (
            f'<p class="note">{escape(chg)}</p>'
            f'<p class="note">Previous window: {window}</p>'
        )
    gap_html = (
        f'<p class="note">{escape(SPANS_GAP_LABEL)}</p>'
        if view["coverage"]["spans_gap"]
        else ""
    )
    return (
        f'<div class="tile ra-c-plate ra-c-plate--amber"><h2>{title}</h2><div class="big">{escape(big)}</div>'
        f'<p class="label">{escape(small)}</p>{gap_html}{chg_html}</div>'
    )


# ---- charts ----------------------------------------------------------------

W, H = 800, 260
X0, X1, Y0, Y1 = 64, 784, 24, 196


def _x(i: int, count: int) -> float:
    if count <= 1:
        return (X0 + X1) / 2
    return X0 + (X1 - X0) * i / (count - 1)


def _chart(
    days: list[dict[str, Any]], series: list[tuple[str, str, str, str]], title: str
) -> str:
    """Inline SVG line chart. ``series`` is (key, css colour var, marker)."""
    count = len(days)
    top = max(
        (d[k] for d in days for k, _, _, _ in series if d.get(k) is not None),
        default=0,
    )

    def y(v: float) -> float:
        return Y1 - (Y1 - Y0) * (v / top) if top else Y1

    out = [
        f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title)}">',
        f"<title>{escape(title)}</title>",
    ]
    for i, d in enumerate(days):
        if d["views_status"] == "gap":
            out.append(
                f'<rect x="{_x(i, count) - 3:.1f}" y="{Y0}" '
                f'width="6" height="{Y1 - Y0}" fill="var(--gap)"/>'
            )
    out.append(f'<line x1="{X0}" y1="{Y1}" x2="{X1}" y2="{Y1}" stroke="var(--axis)"/>')
    out.append(
        f'<text x="{X0 - 6}" y="{Y1 + 4}" fill="var(--muted)" text-anchor="end" font-size="20">0</text>'
    )
    if top:
        out.append(
            f'<text x="{X0 - 6}" y="{Y0 + 4}" fill="var(--muted)" text-anchor="end" font-size="20">{top}</text>'
        )
    if days:
        out.append(
            f'<text x="{X0}" y="{H - 8}" fill="var(--muted)" font-size="20">{escape(days[0]["day"])}</text>'
        )
        out.append(
            f'<text x="{X1}" y="{H - 8}" fill="var(--muted)" font-size="20" text-anchor="end">{escape(days[-1]["day"])} UTC</text>'
        )
    for key, colour, marker, status_key in series:
        run: list[str] = []
        runs: list[list[str]] = []
        last: str | None = None  # last printed point, for a dotted bridge
        bridged = False  # only under-floor days since it (never a gap)
        for i, d in enumerate(days):
            v = d.get(key)
            if v is None:
                if run:
                    runs.append(run)
                run = []
                if d[status_key] == "gap":
                    last = None  # a gap breaks the line for good
                elif d[status_key] == "below_floor":
                    bridged = True
                    out.append(
                        f'<path d="M{_x(i, count) - 4:.1f} {Y1 + 10} l4 -7 l4 7z" fill="{colour}"/>'
                    )
                else:
                    last = None  # withheld or not exported: nothing to join
                continue
            here = f"{_x(i, count):.1f} {y(v):.1f}"
            if last is not None and bridged:
                out.append(
                    f'<polyline points="{last} {here}" fill="none" stroke="{colour}" '
                    'stroke-width="1" stroke-dasharray="2 4" opacity="0.8"/>'
                )
            run.append(here)
            last, bridged = here, False
            if marker == "circle":
                out.append(
                    f'<circle cx="{_x(i, count):.1f}" cy="{y(v):.1f}" r="3.5" fill="{colour}"/>'
                )
            else:
                out.append(
                    f'<rect x="{_x(i, count) - 3.5:.1f}" y="{y(v) - 3.5:.1f}" width="7" height="7" fill="{colour}"/>'
                )
        if run:
            runs.append(run)
        dash = "" if marker == "circle" else ' stroke-dasharray="6 4"'
        for r in runs:
            if len(r) > 1:
                out.append(
                    f'<polyline points="{" ".join(r)}" fill="none" stroke="{colour}" '
                    f'stroke-width="2"{dash}/>'
                )
    out.append("</svg>")
    return '<div class="wrap">' + "".join(out) + "</div>"


def _daily_table(rows: list[dict[str, Any]]) -> str:
    body = []
    for r in rows:
        if r["views_status"] == "gap":
            cells = '<td colspan="3">no data in the export for this day (a gap, not zero)</td>'
        else:
            cells = (
                f'<td class="n">{escape(_cell(r["views"], r["views_status"]))}</td>'
                f'<td class="n">{escape(_cell(r["clicks"], r["clicks_status"]))}</td>'
                f'<td class="n">{escape(_rate_text(r["rate"], r["rate_capped"]))}</td>'
            )
        mark = {"gap": " (collection gap)", "partial": " (partial collection)"}.get(
            r["collection"], ""
        )
        body.append(f"<tr><td>{escape(r['day'] + mark)}</td>{cells}</tr>")
    return (
        '<div class="wrap"><table><thead><tr><th>Day (UTC)</th><th class="n">Views</th>'
        '<th class="n">Clicks</th><th class="n">Click rate</th></tr></thead><tbody>'
        + "".join(body)
        + "</tbody></table></div>"
    )


def _daily(view: dict[str, Any]) -> str:
    d = view["daily"]
    days = d["days"]
    if d["views_state"] == "not_released":
        return (
            '<section class="ra-c-plate"><h2>Views and clicks, daily (UTC days)</h2>'
            "<p>A released period carries no daily series and no comparison "
            "window: day-level figures from two releases could be differenced. "
            "Run an ad-hoc window (--days, --since, --until) for the owner "
            "charts.</p></section>"
        )
    if not days:
        return (
            '<section class="ra-c-plate"><h2>Views and clicks, daily (UTC days)</h2>'
            "<p>No days to chart in this window.</p></section>"
        )
    key = (
        '<div class="legend"><span><span class="sw" style="background:var(--views)">'
        '</span>Views (solid line, circles)</span><span><span class="sw" '
        'style="background:var(--clicks)"></span>Clicks (dashed line, squares)</span>'
        '<span><span class="sw" style="background:var(--gap)"></span>Gap: no data for the day</span>'
        "<span>Triangle on the baseline: day under the privacy floor</span></div>"
    )

    views_ok = d["views_state"] == "ok"
    clicks_ok = d["clicks_state"] == "ok"
    notes = ""
    if not views_ok:
        notes += f"<p class='note'>Daily views: {escape(d['views_state'].replace('_', ' '))}.</p>"
    if not clicks_ok:
        notes += f"<p class='note'>Daily clicks: {escape(d['clicks_state'].replace('_', ' '))}.</p>"
    chart1 = _chart(
        days,
        [
            ("views", "var(--views)", "circle", "views_status"),
            ("clicks", "var(--clicks)", "square", "clicks_status"),
        ],
        "Daily page views and clicks, UTC days",
    )
    chart2 = _chart(
        days,
        [("rate", "var(--clicks)", "square", "rate_status")],
        "Daily click rate, clicks per 100 page views, UTC days",
    )
    return (
        '<div class="grid charts"><section class="ra-c-plate"><h2>Views and clicks, daily (UTC days)</h2>'
        f"{key}{notes}{chart1}"
        '</section><section class="ra-c-plate"><h2>Click rate, daily (UTC days)</h2>'
        f'<p class="note">Click rate is {escape(RATE_LABEL)}. Days under the floor are left out. '
        f"A value above 100 is shown as 100 and marked in the table ({escape(CAPPED_NOTE)}).</p>"
        f"{chart2}</section></div>"
        f'<section class="ra-c-plate" style="margin-top:16px"><details open><summary>Daily table (day, views, clicks, rate)</summary>'
        f"{_daily_table(days)}</details></section>"
    )


# ---- tables ------------------------------------------------------------------


def _state_row(state: str, cols: int) -> str:
    text = {
        "not_in_export": "not in this export",
        "withheld": "every row is below the privacy floor; nothing shown",
        "period_required": "released only for one complete week or month (--period with a ledger)",
    }.get(state, state)
    return f'<tr><td colspan="{cols}">{escape(text)}</td></tr>'


def _views_table(title: str, t: dict[str, Any], label: str, note: str = "") -> str:
    if t["state"] != "ok":
        rows = _state_row(t["state"], 2)
    else:
        rows = "".join(
            f"<tr><td>{escape(r['label'])}"
            + (
                f' <span class="note">({escape(r["note"])})</span>'
                if r.get("note")
                else ""
            )
            + f'</td><td class="n">{r["views"]}</td></tr>'
            for r in t["rows"]
        )
        if not t["rows"]:
            rows = '<tr><td colspan="2">no data in this window</td></tr>'
        if t["below_floor"]:
            rows += f'<tr><td>(rows below the floor)</td><td class="n">{t["below_floor"]}</td></tr>'
        if t["more_rows"]:
            rows += f'<tr><td colspan="2" class="note">{t["more_rows"]} more rows (raise --top)</td></tr>'
    extra = f'<p class="note">{escape(note)}</p>' if note else ""
    return (
        f'<section class="ra-c-plate"><h2>{escape(title)}</h2>{extra}<div class="wrap"><table>'
        f'<thead><tr><th>{escape(label)}</th><th class="n">Views</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></div></section>"
    )


def _clicks_table(title: str, t: dict[str, Any], label: str) -> str:
    if t["state"] != "ok":
        rows = _state_row(t["state"], 2)
    else:
        rows = (
            "".join(
                f'<tr><td>{escape(r["label"])}</td><td class="n">{r["clicks"]}</td></tr>'
                for r in t["rows"]
            )
            or '<tr><td colspan="2">no data in this period</td></tr>'
        )
        if t.get("below_floor"):
            rows += (
                '<tr><td>(rows below the floor)</td><td class="n">'
                f"{t['below_floor']}</td></tr>"
            )
    return (
        f'<section class="ra-c-plate"><h2>{escape(title)}</h2><div class="wrap"><table>'
        f'<thead><tr><th>{escape(label)}</th><th class="n">Clicks</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></div></section>"
    )


def _patterns(view: dict[str, Any]) -> str:
    patterns = view["patterns"]
    label = f"{patterns['day_timezone']} weekday and {patterns['hour_timezone']} hour"
    return (
        '<div style="margin-top:16px"><section class="ra-c-plate"><h2>Time patterns</h2>'
        f'<p class="note">Weekdays stay UTC days. Hours are labeled in {escape(patterns["hour_timezone"])}.</p>'
        '</section><div class="grid cols">'
        + _views_table("Views by weekday and hour", patterns["views"], label)
        + _clicks_table("Clicks by weekday and hour", patterns["clicks"], label)
        + '</div><p class="note">New versus returning visitors is not available. '
        "The privacy model keeps no identifier across UTC days; the within-day first flag cannot answer that question.</p></div>"
    )


def _pairs_table(title: str, t: dict[str, Any], label: str) -> str:
    if t["state"] != "ok":
        rows = _state_row(t["state"], 4)
    else:
        rows = (
            "".join(
                f"<tr><td>{escape(r['label'])}</td><td>{escape(r['destination'])}</td>"
                f'<td class="n">{r["clicks"]}</td><td class="n">{r["ratio"]}%</td></tr>'
                for r in t["rows"]
            )
            or '<tr><td colspan="4">no data in this period</td></tr>'
        )
    return (
        f'<section class="ra-c-plate"><h3>{escape(title)}</h3><div class="wrap"><table>'
        f'<thead><tr><th>{escape(label)}</th><th>Destination</th><th class="n">Clicks</th>'
        '<th class="n">Ratio of shown destination clicks</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></div></section>"
    )


def _destination_table(t: dict[str, Any], label: str) -> str:
    if t["state"] != "ok":
        rows = _state_row(t["state"], 4)
    else:
        rows = (
            "".join(
                f'<tr><td>{escape(r["label"])}</td><td class="n">{r["clicks"]}</td>'
                f'<td class="n">{escape(_rate_text(r["rate"], r["rate_capped"]))}</td>'
                f'<td class="barcell"><span class="bar" style="width:{r["bar_percent"]}%"></span></td></tr>'
                for r in t["rows"]
            )
            or '<tr><td colspan="4">no data in this window</td></tr>'
        )
        if t["below_floor"]:
            rows += (
                f'<tr><td>(rows below the floor)</td><td class="n">{t["below_floor"]}</td>'
                "<td></td><td></td></tr>"
            )
        if t["more_rows"]:
            rows += f'<tr><td colspan="4" class="note">{t["more_rows"]} more rows (raise --top)</td></tr>'
    return (
        f'<div id="{label}" role="tabpanel">'
        '<div class="wrap"><table><thead><tr><th>Link</th><th class="n">Clicks</th>'
        f'<th class="n">Rate</th><th></th></tr></thead><tbody>{rows}</tbody></table></div></div>'
    )


def _links(view: dict[str, Any]) -> str:
    return (
        '<section class="ra-c-plate"><h2>Content clicks per link</h2>'
        f'<p class="note">Rate is {escape(LINK_RATE_LABEL)}; a link has no views of its own. '
        "Names are the closed destination vocabulary the click ping carries.</p>"
        '<input class="tab-radio" type="radio" name="destination-tab" id="links-tab" checked>'
        '<input class="tab-radio" type="radio" name="destination-tab" id="social-icons-tab">'
        '<div class="tabs" role="tablist" aria-label="Destination kind">'
        '<label role="tab" for="links-tab">Links</label>'
        '<label role="tab" for="social-icons-tab">Social icons</label>'
        "</div>"
        + _destination_table(view["links"], "links-panel")
        + _destination_table(view["social_icons"], "social-icons-panel")
        + "</section>"
    )


def _audience_overview(section: dict[str, Any]) -> str:
    combined = section["combined_followers"]
    comm = section["community_members"]
    traffic = section["traffic"]
    ratios = section["ratios"]
    gap_note = (
        f'<p class="note">{escape(SPANS_GAP_LABEL)}</p>'
        if traffic["spans_collection_gap"]
        else ""
    )
    largest_row = (
        f'<tr><td>Largest single audience</td><td class="n">{escape(str(combined["largest_single"]))}</td></tr>'
        if combined.get("largest_single") is not None
        else ""
    )
    summary_rows = "".join(
        [
            f'<tr><td>Combined followers (non-deduplicated)</td><td class="n">{escape(str(combined["display"]))}</td></tr>',
            largest_row,
            f'<tr><td>Community members (separate)</td><td class="n">{escape(str(comm["display"]))}</td></tr>',
            f'<tr><td>Link-page views</td><td class="n">{escape(str(traffic["page_views"]["display"]))}</td></tr>',
            f'<tr><td>Link clicks</td><td class="n">{escape(str(traffic["clicks"]["display"]))}</td></tr>',
            f'<tr><td>Click rate</td><td class="n">{escape(str(traffic["click_rate"]["display"]))}</td></tr>',
            f'<tr><td>Views per 1,000 followers</td><td class="n">{escape(str(ratios["views_per_1000_followers"]["display"]))}</td></tr>',
            f'<tr><td>Clicks per 1,000 followers</td><td class="n">{escape(str(ratios["clicks_per_1000_followers"]["display"]))}</td></tr>',
        ]
    )
    if not section["platforms"]:
        platform_rows = '<tr><td colspan="7">not available</td></tr>'
    else:
        row_html: list[str] = []
        for row in section["platforms"]:
            as_of = row.get("as_of_date") or "not available"
            if row.get("as_of_display"):
                as_of_text = f"{row['as_of_display']} ({as_of} UTC)"
            else:
                as_of_text = f"{as_of} UTC" if as_of != "not available" else as_of
            if row.get("stale"):
                days = row.get("stale_days")
                fresh = f"stale ({days}d old)" if isinstance(days, int) else "stale"
            else:
                fresh = "fresh"
            ratio_state = row.get("views_per_1000_state")
            if row.get("views_per_1000") is not None:
                ratio_cell = str(row["views_per_1000"])
            elif ratio_state == "withheld":
                ratio_cell = "withheld"
            elif ratio_state == "below_floor":
                ratio_cell = BELOW
            else:
                ratio_cell = "not available"
            metric_label = str(row["metric"])
            if row.get("definition"):
                metric_label += f" ({row['definition']})"
            row_html.append(
                f"<tr><td>{escape(str(row['platform']))}</td>"
                f"<td>{escape(metric_label)}</td>"
                f'<td class="n">{escape(str(row["display"]))}</td>'
                f"<td>{escape(as_of_text)}</td>"
                f"<td>{escape(str(row['source_label']))}</td>"
                f"<td>{escape(fresh)}</td>"
                f'<td class="n">{escape(ratio_cell)}</td></tr>'
            )
        platform_rows = "".join(row_html)
    notes_html = "".join(
        f'<p class="note">{escape(str(note))}</p>' for note in section["notes"]
    )
    return (
        '<section class="ra-c-plate" style="margin-bottom:16px" '
        'aria-labelledby="audience-overview-heading">'
        '<h2 id="audience-overview-heading">Audience overview</h2>'
        f"{gap_note}"
        '<div class="grid cols2">'
        '<div class="ra-c-plate ra-c-plate--carbon">'
        "<h3>Combined audience and traffic ratios</h3>"
        '<div class="wrap"><table><thead><tr><th>Metric</th><th class="n">Value</th></tr></thead>'
        f"<tbody>{summary_rows}</tbody></table></div></div>"
        '<div class="ra-c-plate ra-c-plate--carbon">'
        "<h3>Platform audiences</h3>"
        '<div class="wrap"><table><thead><tr><th>Platform</th><th>Metric</th>'
        '<th class="n">Count</th><th>As of</th><th>Source</th><th>Freshness</th>'
        '<th class="n">Views per 1,000</th></tr></thead>'
        f"<tbody>{platform_rows}</tbody></table></div></div>"
        "</div>"
        f"{notes_html}</section>"
    )


def _anonymous(section: dict[str, Any]) -> str:
    def table(title: str, data: dict[str, Any]) -> str:
        adapted = {**data, "below_floor": data["other_below_floor"]}
        return _views_table(title, adapted, "Target").replace(
            '<th class="n">Views</th>', '<th class="n">Count</th>'
        )

    return (
        "<section><h2>Anonymous opted-out totals</h2>"
        f"<p>Input: {'supplied with rows' if section['status'] == 'supplied_with_rows' else 'supplied, zero rows'}</p>"
        + table("Page views", section["views"])
        + table("Link clicks", section["clicks"])
        + "</section>"
    )


def render_html(view: dict[str, Any], *, generated_at: datetime) -> str:
    """The whole page as one string."""
    stamp = generated_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    win = view["window"]
    span = (
        f"{win['since']} to {win['until']} (UTC days)"
        if win["since"]
        else "no data in this window"
    )
    if view["days_with_data"] is not None and view["window_days"]:
        # ad-hoc and owner-private only: a released period never says this
        span += f", {view['days_with_data']} of {view['window_days']} days have data"
    kind = f", released period: {view['period']}" if view["period"] else ""
    zone = ""
    if view.get("display"):
        zone = f" Display zone {view['display']['zone']}; counts stay per UTC day."
    era = view.get("era")
    era_verb = "" if era and era["window"] == "spans" else "is "
    era_html = (
        f'<p class="note">Cutover {escape(era["cutover_utc"])} UTC: this window {era_verb}{escape(era["text"])}.</p>'
        if era
        else ""
    )
    warn = (
        '<p class="note">Counting capacity warning: cell tables may be incomplete or biased.</p>'
        if view["capacity_warning"]
        else ""
    )
    nyet = view["not_yet"]
    geo = view["countries"]
    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        f'<meta http-equiv="Content-Security-Policy" content="{escape(CSP, quote=False)}">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<meta name="color-scheme" content="dark">',
        '<meta name="robots" content="noindex,nofollow">',
        "<title>Reach Around owner report</title>",
        f"<style>{CSS}</style></head><body><main>",
        "<header><h1>Link analytics</h1>",
        f"<p>Site {escape(view['site'])}. Window: {escape(span)}{escape(kind)}. "
        f"All days are UTC.{escape(zone)}</p>",
        f'<p class="note">Generated {escape(stamp)}. Counted classes: '
        f"{escape(', '.join(view['counted_classes']))}. No row under {view['floor']} "
        "views is shown; a figure marked below the privacy floor is withheld. "
        "Private to the owner: do not publish this file. Ranges: run the report with "
        "--days 7, 30 or 90, or --since and --until.</p>",
        (
            ""
            if view["released"]
            else '<p class="note">Owner-private ad-hoc figures for one requested window: '
            "the daily series, the previous window and the gap marks can be "
            "differenced against another window or release. Do not publish, share "
            "or post this page.</p>"
        ),
        era_html + warn + _coverage_note(view) + "</header>",
        '<section class="report-overview ra-c-ticks" aria-labelledby="overview-heading">',
        '<h2 id="overview-heading">Overview</h2>',
        '<div class="grid tiles">',
        _tile("views", view["tiles"]["views"], view),
        _tile("clicks", view["tiles"]["clicks"], view),
        _tile("click_rate", view["tiles"]["click_rate"], view),
        "</div>",
        "</section>",
        '<div class="report-details">',
        *([_anonymous(view["anonymous"])] if "anonymous" in view else []),
        *(
            [_audience_overview(view["audience_overview"])]
            if "audience_overview" in view
            else []
        ),
        _daily(view),
        _patterns(view),
        '<div class="grid cols" style="margin-top:16px">',
        _links(view),
        _views_table("Sources", view["sources"], "Source", nyet["sources"]),
        _views_table("Devices", view["devices"], "Device class", nyet["devices"]),
        "</div>",
        '<div class="grid cols" style="margin-top:16px">',
        _views_table("Browsers", view["browsers"], "Browser"),
        _views_table("Operating systems", view["systems"], "System"),
        _views_table(
            f"Countries (by {geo['level']})",
            geo,
            geo["level"].capitalize(),
            nyet["countries"],
        ),
        "</div>",
        '<section class="funnel" aria-labelledby="funnel-heading">',
        '<h2 id="funnel-heading">Funnel</h2>',
        '<p class="note">Source and country paths use released aggregate clicks. '
        "Percentages are ratios of the shown clicks for a destination, never rates. "
        "Landing and hop attribution are not collected.</p>",
        '<div class="grid cols2">',
        _clicks_table(
            "Clicks by source (released period)", view["clicks_by_source"], "Source"
        ),
        _clicks_table(
            "Clicks by country (released period)", view["clicks_by_country"], "Country"
        ),
        _pairs_table("Source to destination", view["source_by_destination"], "Source"),
        _pairs_table(
            "Country to destination", view["country_by_destination"], "Country"
        ),
        "</div>",
        "</section><!-- funnel -->",
        '<p class="note" style="margin-top:16px">Clicks are counts, not people. '
        "Human-likely is an estimate. The world map is not in this version "
        "(see docs/report.md).</p>",
        "</div>",
        "</main></body></html>",
    ]
    return "\n".join(parts) + "\n"
