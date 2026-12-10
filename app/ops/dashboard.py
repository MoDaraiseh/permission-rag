"""Cost / latency dashboard: one self-contained HTML page from request_metrics.

    python -m app.ops.dashboard                       # last 30 days -> reports/dashboard.html
    python -m app.ops.dashboard --days 7 --out /tmp/ops.html

Runs as rag_ops, which can read request_metrics and nothing else (no content,
questions, cache entries, audit log or users). Nothing is exposed over the API.
Costs are computed from list prices in app/answer/pricing.py and token usage,
not billed amounts. The page has no external assets or scripts.
"""
from __future__ import annotations

import argparse
import html
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg

from app.config import ROOT, get_settings

QUERY = """
SELECT ts, tenant_id, role, outcome, generator, route_rule, model, cache_hit,
       input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
       cost_usd::float8, latency_ms::float8
  FROM request_metrics
 WHERE ts >= now() - make_interval(days => %s)
 ORDER BY ts
"""

# Color follows the entity: a model keeps its slot whatever else is on the page.
MODEL_SLOTS = {"claude-sonnet-5-5": 1, "claude-opus-5-5": 2, "claude-haiku-5-5": 3}


@dataclass
class Row:
    ts: datetime
    tenant_id: str
    role: str
    outcome: str
    generator: str | None
    route_rule: str | None
    model: str | None
    cache_hit: bool
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float
    latency_ms: float


def load(days: int, dsn: str) -> list[Row]:
    with psycopg.connect(dsn) as conn:
        return [Row(*r) for r in conn.execute(QUERY, (days,)).fetchall()]


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile (no interpolation): an observed value, honest for small n."""
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(p / 100 * len(s)) - 1)]


def summarize(rows: list[Row], days: int, today: date | None = None) -> dict:
    today = today or datetime.now(UTC).date()
    ok = [r for r in rows if r.outcome == "ok"]
    lat = [r.latency_ms for r in ok]
    by_route: dict[tuple[str, bool], list[Row]] = defaultdict(list)
    by_model: dict[str, list[Row]] = defaultdict(list)
    by_tenant: dict[str, list[Row]] = defaultdict(list)
    for r in ok:
        by_route[(r.route_rule or "-", r.cache_hit)].append(r)
        if not r.cache_hit:
            by_model[r.model or "-"].append(r)
        by_tenant[r.tenant_id].append(r)
    day_list = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    daily: dict[date, dict[str, float]] = {d: defaultdict(float) for d in day_list}
    for r in ok:
        d = r.ts.astimezone(UTC).date()
        if d in daily and not r.cache_hit:
            daily[d][r.model or "-"] += r.cost_usd
    models = sorted({m for v in daily.values() for m in v}, key=lambda m: (MODEL_SLOTS.get(m, 9), m))
    return {
        "days": days, "requests": len(rows), "ok": len(ok),
        "failed": len(rows) - len(ok),
        "cost": sum(r.cost_usd for r in ok),
        "hit_rate": (sum(r.cache_hit for r in ok) / len(ok)) if ok else None,
        "p50": percentile(lat, 50), "p95": percentile(lat, 95),
        "daily": [(d, dict(daily[d])) for d in day_list], "models": models,
        "routes": sorted(
            [{"rule": k[0], "cache_hit": k[1], "n": len(v),
              "p50": percentile([r.latency_ms for r in v], 50), "p95": percentile([r.latency_ms for r in v], 95),
              "cost": sum(r.cost_usd for r in v)} for k, v in by_route.items()],
            key=lambda x: (x["rule"], x["cache_hit"])),
        "models_table": [
            {"model": m, "n": len(v), "in": sum(r.input_tokens for r in v), "out": sum(r.output_tokens for r in v),
             "cost": sum(r.cost_usd for r in v),
             "p50": percentile([r.latency_ms for r in v], 50), "p95": percentile([r.latency_ms for r in v], 95)}
            for m, v in sorted(by_model.items(), key=lambda kv: (MODEL_SLOTS.get(kv[0], 9), kv[0]))],
        "tenants": sorted(
            [{"tenant": t, "n": len(v), "cost": sum(r.cost_usd for r in v),
              "hit_rate": sum(r.cache_hit for r in v) / len(v)} for t, v in by_tenant.items()],
            key=lambda x: -x["cost"]),
    }


# ----------------------------------------------------------------- formatting
def _usd(x: float | None) -> str:
    if x is None:
        return "-"
    return f"${x:,.2f}" if x >= 1 or x == 0 else f"${x:,.4f}"


def _ms(x: float | None) -> str:
    if x is None:
        return "-"
    return f"{x / 1000:.2f} s" if x >= 1000 else f"{x:.0f} ms"


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{100 * x:.1f}%"


def _e(s: object) -> str:
    return html.escape(str(s), quote=True)


def _slot(model: str) -> int:
    return MODEL_SLOTS.get(model, 4)


def _nice_max(v: float) -> float:
    if v <= 0:
        return 1.0
    mag = 10 ** math.floor(math.log10(v))
    for m in (1, 2, 2.5, 5, 10):
        if v <= m * mag:
            return m * mag
    return 10 * mag


def _tick(v: float, step: float) -> str:
    """Axis label with as few decimals as the tick step needs ($0.25, $0.025, $10)."""
    if step >= 1:
        return f"${v:,.0f}"
    whole, frac = f"{v:,.6f}".split(".")
    return f"${whole}.{frac.rstrip('0').ljust(2, '0')}"


def daily_cost_svg(s: dict) -> str:
    """Stacked columns: generation cost per day by model. Cache hits cost nothing and are excluded."""
    days, models = s["daily"], s["models"]
    if not any(sum(v.values()) > 0 for _, v in days):
        return '<p class="empty">No model cost in this window (no paid model calls, or only cache hits).</p>'
    w, h, left, right, top, bottom = 760, 240, 56, 12, 12, 28
    pw, ph = w - left - right, h - top - bottom
    totals = [sum(v.values()) for _, v in days]
    ymax = _nice_max(max(totals, default=0))
    band = pw / max(len(days), 1)
    bw = max(2.0, min(24.0, band - 4))
    out = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="Generation cost per day by model" class="chart">']
    for i in range(5):  # gridlines + y ticks
        v = ymax * i / 4
        y = top + ph - ph * i / 4
        cls = "base" if i == 0 else "grid"
        out.append(f'<line x1="{left}" x2="{w - right}" y1="{y:.1f}" y2="{y:.1f}" class="{cls}"/>')
        label = _e(_tick(v, ymax / 4))
        out.append(f'<text x="{left - 6}" y="{y + 4:.1f}" class="tick" text-anchor="end">{label}</text>')
    step = max(1, len(days) // 8)
    for i, (d, vals) in enumerate(days):
        x = left + band * i + (band - bw) / 2
        y = top + ph
        stack = [(m, vals.get(m, 0.0)) for m in models if vals.get(m, 0.0) > 0]
        for j, (m, v) in enumerate(stack):
            seg = ph * v / ymax
            gap = 2 if j < len(stack) - 1 else 0  # 2px surface gap between stacked segments
            top_seg = j == len(stack) - 1
            y -= seg
            hgt = max(seg - (0 if top_seg else gap), 0.5)
            rx = ' rx="4"' if top_seg and seg > 6 else ""
            tip = f"{d.isoformat()} · {m}: {_usd(v)}"
            out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{hgt:.1f}"{rx} '
                       f'class="s{_slot(m)}" data-tip="{_e(tip)}"/>')
        hit = f'<rect x="{left + band * i:.1f}" y="{top}" width="{band:.1f}" height="{ph}" class="hit" ' \
              f'data-tip="{_e(d.isoformat())} · total {_e(_usd(totals[i]))}"/>'
        out.append(hit if not stack else "")
        if i % step == 0 or i == len(days) - 1:
            out.append(f'<text x="{left + band * i + band / 2:.1f}" y="{h - 8}" class="tick" '
                       f'text-anchor="middle">{d.strftime("%d %b")}</text>')
    out.append("</svg>")
    return "".join(out)


def tenant_bars_svg(s: dict) -> str:
    rows = s["tenants"]
    if not any(r["cost"] > 0 for r in rows):
        return '<p class="empty">No model cost in this window; see the table view for request counts.</p>'
    w, bar, gap, left, right = 760, 16, 10, 140, 90
    h = len(rows) * (bar + gap) + gap
    xmax = _nice_max(max(r["cost"] for r in rows))
    pw = w - left - right
    out = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="Generation cost per tenant" class="chart">']
    for i, r in enumerate(rows):
        y = gap + i * (bar + gap)
        bw = max(pw * r["cost"] / xmax, 1)
        tip = f'{r["tenant"]}: {_usd(r["cost"])} over {r["n"]} requests, cache hit rate {_pct(r["hit_rate"])}'
        out.append(f'<text x="{left - 8}" y="{y + bar - 4}" class="label" text-anchor="end">{_e(r["tenant"])}</text>')
        out.append(f'<rect x="{left}" y="{y}" width="{bw:.1f}" height="{bar}" rx="4" class="s1" data-tip="{_e(tip)}"/>')
        out.append(f'<text x="{left + bw + 6:.1f}" y="{y + bar - 4}" class="value">{_e(_usd(r["cost"]))}</text>')
    out.append("</svg>")
    return "".join(out)


def _table(headers: list[str], rows: list[list[str]], numeric_from: int = 1) -> str:
    th = "".join(f'<th class="{"num" if i >= numeric_from else ""}">{_e(x)}</th>' for i, x in enumerate(headers))
    body = "".join("<tr>" + "".join(f'<td class="{"num" if i >= numeric_from else ""}">{_e(c)}</td>'
                                    for i, c in enumerate(r)) + "</tr>" for r in rows)
    return f"<table><thead><tr>{th}</tr></thead><tbody>{body or '<tr><td>none</td></tr>'}</tbody></table>"


CSS = """
.viz-root{color-scheme:light;--surface-1:#fff;--page:#f9f9f9;--text-primary:#191919;--text-secondary:#666;
--grid:#e7e7e7;--base:#c2c2c2;--border:rgba(11,11,11,.10);--series-1:#257de0;--series-2:#f47230;
--series-3:#00b894;--series-4:#6a4ce2}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .viz-root{color-scheme:dark;
--surface-1:#191919;--page:#0b0b0b;--text-primary:#efefef;--text-secondary:#9c9c9c;--grid:#303030;--base:#474747;
--border:rgba(255,255,255,.10);--series-1:#338ced;--series-2:#e76624;--series-3:#00a888;--series-4:#9887ef}}
:root[data-theme="dark"] .viz-root{color-scheme:dark;--surface-1:#191919;--page:#0b0b0b;--text-primary:#efefef;
--text-secondary:#9c9c9c;--grid:#303030;--base:#474747;--border:rgba(255,255,255,.10);--series-1:#338ced;
--series-2:#e76624;--series-3:#00a888;--series-4:#9887ef}
body{margin:0}
.viz-root{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--page);color:var(--text-primary);
padding:24px;min-height:100vh;box-sizing:border-box}
main{max-width:820px;margin:0 auto}
h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:0 0 2px}
.empty{color:var(--text-secondary);font-size:13px;margin:16px 0}
.sub,.note,figcaption{color:var(--text-secondary);font-size:13px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(118px,1fr));gap:12px;margin:16px 0}
.tile,.card{background:var(--surface-1);border:1px solid var(--border);border-radius:8px;padding:12px 14px}
.card{margin:12px 0;padding:16px}
.tile .k{font-size:12px;color:var(--text-secondary)}.tile .v{font-size:24px;font-weight:600;margin-top:4px}
.chart{width:100%;height:auto;display:block;margin-top:8px}
.grid{stroke:var(--grid);stroke-width:1}.base{stroke:var(--base);stroke-width:1}
.tick,.label,.value{font-size:11px;fill:var(--text-secondary);font-variant-numeric:tabular-nums}
.label{fill:var(--text-primary)}
.s1{fill:var(--series-1)}.s2{fill:var(--series-2)}.s3{fill:var(--series-3)}.s4{fill:var(--series-4)}
.hit{fill:transparent}
.legend{display:flex;gap:16px;font-size:12px;color:var(--text-secondary);margin-top:6px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px;vertical-align:-1px}
table{border-collapse:collapse;width:100%;font-size:13px;margin-top:8px}
th,td{padding:6px 8px;border-bottom:1px solid var(--grid);text-align:left}
th{color:var(--text-secondary);font-weight:500}.num{text-align:right;font-variant-numeric:tabular-nums}
details{margin-top:8px;font-size:13px}summary{cursor:pointer;color:var(--text-secondary)}
#tip{position:fixed;pointer-events:none;background:var(--surface-1);color:var(--text-primary);
border:1px solid var(--border);border-radius:6px;padding:6px 8px;font-size:12px;display:none;
box-shadow:0 2px 8px rgba(0,0,0,.15)}
"""

JS = """
const tip=document.getElementById('tip');
document.querySelectorAll('[data-tip]').forEach(el=>{
 el.addEventListener('mousemove',e=>{tip.textContent=el.dataset.tip;tip.style.display='block';
  tip.style.left=Math.min(e.clientX+12,innerWidth-tip.offsetWidth-8)+'px';tip.style.top=(e.clientY+12)+'px'});
 el.addEventListener('mouseleave',()=>{tip.style.display='none'});
});
"""


def render(s: dict, generated: datetime | None = None) -> str:
    generated = generated or datetime.now(UTC)
    tiles = [("Requests", f'{s["requests"]:,}'), ("Generation cost", _usd(s["cost"])),
             ("Cache hit rate", _pct(s["hit_rate"])), ("p50 latency", _ms(s["p50"])),
             ("p95 latency", _ms(s["p95"])), ("Failed", f'{s["failed"]:,}')]
    tiles_html = "".join(f'<div class="tile"><div class="k">{_e(k)}</div><div class="v">{_e(v)}</div></div>'
                         for k, v in tiles)
    legend = "".join(f'<span><i class="s{_slot(m)}" style="background:var(--series-{_slot(m)})"></i>{_e(m)}</span>'
                     for m in s["models"]) if len(s["models"]) >= 2 else ""
    daily_rows = [[d.isoformat(), *[_usd(v.get(m, 0.0)) for m in s["models"]], _usd(sum(v.values()))]
                  for d, v in s["daily"] if v]
    route_rows = [[r["rule"], "hit" if r["cache_hit"] else "miss", f'{r["n"]:,}', _ms(r["p50"]), _ms(r["p95"]),
                   _usd(r["cost"])] for r in s["routes"]]
    model_rows = [[m["model"], f'{m["n"]:,}', f'{m["in"]:,}', f'{m["out"]:,}', _usd(m["cost"]), _ms(m["p50"]),
                   _ms(m["p95"])] for m in s["models_table"]]
    tenant_rows = [[t["tenant"], f'{t["n"]:,}', _usd(t["cost"]), _pct(t["hit_rate"])] for t in s["tenants"]]
    data = json.dumps({"generated": generated.isoformat(timespec="seconds"), "days": s["days"]})
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>permission-rag: cost and latency</title><style>{CSS}</style></head>
<body><div class="viz-root"><main data-meta='{_e(data)}'>
<h1>Answer cost and latency</h1>
<div class="sub">Last {s["days"]} days of POST /v1/answer, generated {_e(generated.strftime("%Y-%m-%d %H:%M UTC"))}.
Latency is end to end inside the service (retrieval, cache, generation, audit) for successful requests.</div>
<div class="tiles">{tiles_html}</div>

<section class="card"><h2>Generation cost per day, by model</h2>
<figcaption>Computed from token usage and list prices (app/answer/pricing.py), not billed amounts.
Cache hits make no model call and add no cost.</figcaption>
{daily_cost_svg(s)}<div class="legend">{legend}</div>
<details><summary>Table view</summary>{_table(["Day", *s["models"], "Total"], daily_rows)}</details></section>

<section class="card"><h2>Latency by route and cache result</h2>
<figcaption>Route = the router rule that picked the model. p50 / p95 are nearest-rank percentiles; read them
with n: with few requests p95 is close to the maximum.</figcaption>
{_table(["Route", "Cache", "Requests", "p50", "p95", "Cost"], route_rows, numeric_from=2)}</section>

<section class="card"><h2>Model calls</h2>
<figcaption>Cache misses only: the requests that called a model.</figcaption>
{_table(["Model", "Calls", "Input tok", "Output tok", "Cost", "p50", "p95"], model_rows)}</section>

<section class="card"><h2>Generation cost per tenant</h2>
{tenant_bars_svg(s)}
<details><summary>Table view</summary>{_table(["Tenant", "Requests", "Cost", "Cache hit rate"], tenant_rows)}</details>
</section>
<p class="note">Source: request_metrics, read as rag_ops (metrics only: no questions, answers or document content).</p>
</main><div id="tip" role="tooltip"></div></div><script>{JS}</script></body></html>
"""


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--out", type=Path, default=ROOT / "reports" / "dashboard.html")
    ap.add_argument("--db", default=None, help="database name (default: POSTGRES_DB)")
    args = ap.parse_args()
    if not 1 <= args.days <= 366:
        ap.error("--days must be between 1 and 366")
    rows = load(args.days, get_settings().dsn("ops", db=args.db))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(render(summarize(rows, args.days)))
    print(f"[dashboard] {len(rows)} requests over {args.days} days -> {args.out}")


if __name__ == "__main__":
    main()
