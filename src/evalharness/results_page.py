"""A self-contained HTML results page (no JavaScript, no external assets).

One row per model: its most recent run. The page follows the same rules as every other report
(D15): a pass rate always appears with its 95% interval and sample size, harness errors are
excluded and shown separately, mock rows are labeled, incomplete runs are flagged, and models
are listed alphabetically. Nothing on the page ranks models or says one is better.

Every value that came from the database is HTML-escaped: model output is untrusted, and the
page must not become a way to run it in a browser.
"""

from __future__ import annotations

import datetime as dt
from html import escape

from . import __version__
from .metrics import summarize_samples
from .scoring import Category
from .store import ResultsStore

_CSS = """
:root { --bg:#fff; --fg:#1d1f23; --muted:#5d6470; --line:#dde1e6; --band:#cfe0ff;
        --point:#1f5fbf; --warn-bg:#fff4d6; --warn:#7a5200; --mock:#b3261e; --ok:#1e7a3c; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#15171a; --fg:#e7e9ec; --muted:#9aa1ab; --line:#2c3036; --band:#26406b;
          --point:#8ab4ff; --warn-bg:#3a2f12; --warn:#f2c46b; --mock:#ff8a80; --ok:#7fd69a; }
}
body { background:var(--bg); color:var(--fg); margin:0;
       font:15px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width:1100px; margin:0 auto; padding:24px 16px 48px; }
h1 { font-size:1.5rem; margin:0 0 4px; } h2 { font-size:1.15rem; margin:32px 0 8px; }
.sub, .note { color:var(--muted); font-size:.9rem; }
.banner { background:var(--warn-bg); color:var(--warn); padding:10px 14px; border-radius:6px;
          margin:16px 0; }
.scroll { overflow-x:auto; }
table { border-collapse:collapse; width:100%; font-variant-numeric:tabular-nums; }
th, td { text-align:left; padding:6px 10px; border-bottom:1px solid var(--line);
         white-space:nowrap; }
th { font-weight:600; font-size:.85rem; color:var(--muted); }
td.num { text-align:right; }
.tag { font-size:.75rem; font-weight:700; padding:1px 6px; border-radius:4px;
       border:1px solid currentColor; }
.tag.mock { color:var(--mock); } .tag.real { color:var(--ok); } .tag.inc { color:var(--warn); }
.ci { position:relative; width:160px; height:14px; background:transparent;
      border-left:1px solid var(--line); border-right:1px solid var(--line); }
.ci .band { position:absolute; top:3px; height:8px; background:var(--band); border-radius:2px; }
.ci .pt { position:absolute; top:0; width:2px; height:14px; background:var(--point); }
details { margin:8px 0 0; } summary { cursor:pointer; color:var(--muted); }
"""


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.1f}%"


def _ci_bar(s: dict) -> str:
    if s["pass_rate"] is None:
        return ""
    lo, hi, p = (100 * s["ci_low"], 100 * s["ci_high"], 100 * s["pass_rate"])
    return (
        f'<div class="ci" role="img" aria-label="95% interval {lo:.1f}% to {hi:.1f}%">'
        f'<div class="band" style="left:{lo:.2f}%;width:{max(hi - lo, 0.5):.2f}%"></div>'
        f'<div class="pt" style="left:calc({p:.2f}% - 1px)"></div></div>'
    )


def _kind(doc: dict) -> str:
    if doc.get("is_mock"):
        return '<span class="tag mock">MOCK</span>'
    tag = '<span class="tag real">real</span>'
    if doc.get("incomplete"):
        tag += ' <span class="tag inc">INCOMPLETE</span>'
    return tag


def _money(x: float | None) -> str:
    return "—" if not x else f"${x:.4f}" if x < 1 else f"${x:.2f}"


def benchmark_label(task_ids: list[str]) -> str:
    """Which task set a run used, from its task ids (run records predate a benchmark field)."""
    ids = set(task_ids)
    if ids and all(t.startswith("HumanEval_") for t in ids):
        return f"HumanEval+ ({len(ids)} tasks)"
    return f"sample tasks ({len(ids)})"


def _pass1(m: dict) -> str:
    pk = (m.get("pass_at_k") or {}).get("1")
    if not pk or pk["estimate"] is None:
        return "<td></td><td></td>"
    return (
        f'<td class="num"><strong>{_pct(pk["estimate"])}</strong></td>'
        f'<td class="num">{_pct(pk["ci_low"])} – {_pct(pk["ci_high"])}</td>'
    )


def _row(doc: dict, m: dict) -> str:
    s = m["overall"]
    totals = doc.get("totals") or {}
    cost = totals.get("cost_usd")
    per_pass = cost / s["passed"] if cost and s["passed"] else None
    tokens = (
        f"{totals.get('input_tokens', 0):,} / {totals.get('output_tokens', 0):,}" if totals else "—"
    )
    return (
        f"<tr><td>{escape(doc['model']['id'])}</td><td>{_kind(doc)}</td>"
        f"<td>{escape(benchmark_label(list(m['by_task'])))}</td>{_pass1(m)}"
        f'<td class="num">{_pct(s["pass_rate"])}</td>'
        f'<td class="num">{_pct(s["ci_low"])} – {_pct(s["ci_high"])}</td><td>{_ci_bar(s)}</td>'
        f'<td class="num">{s["passed"]}/{s["n_scored"]}</td>'
        f'<td class="num">{s["n_excluded"]}</td>'
        f'<td class="num">{s["counts"].get(Category.REFUSED.value, 0)}</td>'
        f'<td class="num">{tokens}</td><td class="num">{_money(cost)}</td>'
        f'<td class="num">{_money(per_pass)}</td></tr>'
    )


def _detail(doc: dict, m: dict) -> str:
    cats = [c.value for c in Category]
    head = "".join(f"<th>{escape(c)}</th>" for c in cats)
    rows = []
    for label, s in [*m["by_task"].items(), ("OVERALL", m["overall"])]:
        cells = "".join(f'<td class="num">{s["counts"][c] or ""}</td>' for c in cats)
        rows.append(
            f"<tr><td>{escape(label)}</td><td class='num'>{_pct(s['pass_rate'])}</td>"
            f"<td class='num'>{_pct(s['ci_low'])} – {_pct(s['ci_high'])}</td>"
            f"<td class='num'>{s['passed']}/{s['n_scored']}</td>{cells}</tr>"
        )
    warn = ""
    if doc.get("incomplete"):
        inc = doc["incomplete"]
        warn = (
            f'<p class="banner">Incomplete run ({escape(inc["reason"])}): '
            f"{escape(inc['detail'])}. These rates are partial.</p>"
        )
    params = escape(str(doc["model"].get("params") or {}))
    return (
        f"<h2>{escape(doc['model']['id'])} {_kind(doc)}</h2>"
        f'<p class="sub">run {escape(doc["run_id"])} · started {escape(doc["started_at"])} · '
        f"{doc.get('samples_per_task')} samples per task · harness "
        f"{escape(str((doc.get('harness') or {}).get('version')))} · params {params}</p>"
        f'{warn}<div class="scroll"><table><tr><th>task</th><th>pass rate</th><th>95% CI</th>'
        f"<th>pass/n</th>{head}</tr>{''.join(rows)}</table></div>"
    )


def build_results_page(store: ResultsStore) -> str:
    docs = []
    for r in store.latest_runs_by_model():
        doc = store.get_run(r["run_id"])
        if doc is not None:
            docs.append((doc, summarize_samples(store.sample_results(r["run_id"]))))
    any_mock = any(d.get("is_mock") for d, _ in docs)
    banner = (
        '<p class="banner"><strong>Rows labeled MOCK are synthetic output from a mock model, '
        "not a measurement of any real model.</strong></p>"
        if any_mock
        else ""
    )
    now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    table = (
        "<tr><th>model</th><th></th><th>benchmark</th><th>pass@1</th>"
        "<th>95% CI (tasks)</th><th>sample pass rate</th><th>95% CI (Wilson)</th><th></th>"
        "<th>passed/scored</th><th>harness errors (excluded)</th><th>refused</th>"
        "<th>tokens in / out</th><th>cost</th><th>cost per pass</th></tr>"
        + "".join(_row(d, m) for d, m in docs)
    )
    empty = "" if docs else "<p>No runs stored yet.</p>"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>evalharness results</title><style>{_CSS}</style></head>
<body><main>
<h1>evalharness results</h1>
<p class="sub">Latest run per model · generated {now} · harness {__version__}</p>
{banner}{empty}
<div class="scroll"><table>{table}</table></div>
<p class="note">pass@1 is the unbiased estimator averaged over tasks; its interval treats
tasks as the independent units (DECISIONS.md D28). Sample pass rate = passed ÷ scored samples.
Harness errors (infrastructure failures, including model API outages) are excluded from n and
listed separately. A refusal counts as a failure. The Wilson interval treats every sample as
independent; samples of the same task are
correlated, so the true uncertainty is wider. Models are listed alphabetically: this page does
not rank them, and overlapping intervals mean the data can't separate them.</p>
{"".join(_detail(d, m) for d, m in docs)}
</main></body></html>
"""


def build_results_markdown(store: ResultsStore) -> str:
    """The same latest-run-per-model results as a Markdown table, for the README."""
    rows = []
    for r in store.latest_runs_by_model():
        doc = store.get_run(r["run_id"])
        if doc is None:
            continue
        m = summarize_samples(store.sample_results(r["run_id"]))
        pk = m["pass_at_k"]["1"]
        o = m["overall"]
        c = o["counts"]
        other = sum(
            v
            for k, v in c.items()
            if k not in ("passed", "wrong_answer", "runtime_error", "syntax_error", "timeout")
        )
        totals = doc.get("totals") or {}
        kind = "MOCK" if doc.get("is_mock") else "real"
        flag = " (INCOMPLETE)" if doc.get("incomplete") else ""
        rows.append(
            f"| `{doc['model']['id']}`{flag} | {kind} | {benchmark_label(list(m['by_task']))} "
            f"| **{_pct(pk['estimate'])}** | {_pct(pk['ci_low'])} – {_pct(pk['ci_high'])} "
            f"| {_pct(m['humaneval_base']['estimate']) if m.get('humaneval_base') else '—'} "
            f"| {o['passed']}/{o['n_scored']} | {c.get('wrong_answer', 0)} "
            f"| {c.get('runtime_error', 0)} | {c.get('syntax_error', 0)} | {c.get('timeout', 0)} "
            f"| {other} | {_money(totals.get('cost_usd'))} | `{doc['run_id']}` |"
        )
    head = (
        "| model | data | benchmark | pass@1 | 95% CI (tasks) | HumanEval (base) pass@1 "
        "| passed/scored | wrong answer "
        "| runtime error | syntax error | timeout | other | cost | run |\n"
        "|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|"
    )
    return head + "\n" + "\n".join(rows) + "\n"


_SVG_CSS = """
  .surface { fill: #ffffff; }
  .text { fill: #191919; font: 13px -apple-system, "Segoe UI", Helvetica, Arial, sans-serif; }
  .muted { fill: #666666; font: 12px -apple-system, "Segoe UI", Helvetica, Arial, sans-serif; }
  .grid { stroke: #e3e3e3; stroke-width: 1; }
  .ci { stroke: #257de0; stroke-width: 2; stroke-linecap: round; }
  .dot { fill: #257de0; stroke: #ffffff; stroke-width: 2; }
  .ring { fill: #ffffff; stroke: #257de0; stroke-width: 2; }
  @media (prefers-color-scheme: dark) {
    .surface { fill: #191919; }
    .text { fill: #efefef; }
    .muted { fill: #9c9c9c; }
    .grid { stroke: #333333; }
    .ci { stroke: #338ced; }
    .dot { fill: #338ced; stroke: #191919; }
    .ring { fill: #191919; stroke: #338ced; }
  }
"""


def build_pass_at_1_svg(store: ResultsStore) -> str:
    """A dot-and-interval chart of pass@1 per model (latest real run per model), with the
    HumanEval base-input score as a hollow ring. Static SVG for the README; light and dark."""
    rows = []
    for r in store.latest_runs_by_model():
        doc = store.get_run(r["run_id"])
        if doc is None or doc.get("is_mock"):
            continue  # a chart is too easy to screenshot without its MOCK label
        m = summarize_samples(store.sample_results(r["run_id"]))
        pk = m["pass_at_k"]["1"]
        if pk["estimate"] is None:
            continue
        base = (m.get("humaneval_base") or {}).get("estimate")
        rows.append((doc["model"]["id"], benchmark_label(list(m["by_task"])), pk, base))
    rows.sort(key=lambda row: row[0])  # alphabetical: the chart doesn't rank
    left, top, row_h = 250, 64, 46
    width, plot_w = 760, 760 - 250 - 40
    height = top + row_h * max(len(rows), 1) + 40

    def x(v: float) -> float:
        return round(left + v * plot_w, 1)

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-labelledby="t d">',
        '<title id="t">pass@1 per model with 95% intervals</title>',
        '<desc id="d">'
        + escape(
            "; ".join(
                f"{mid}: pass@1 {pk['estimate']:.1%} (95% CI {pk['ci_low']:.1%} to "
                f"{pk['ci_high']:.1%})" + (f", original inputs only {b:.1%}" if b else "")
                for mid, _, pk, b in rows
            )
            or "No real runs published yet."
        )
        + "</desc>",
        f"<style>{_SVG_CSS}</style>",
        f'<rect class="surface" width="{width}" height="{height}" rx="6"/>',
        # Legend: filled dot = HumanEval+ pass@1 with its interval; ring = original inputs.
        f'<line class="ci" x1="{left}" x2="{left + 28}" y1="24" y2="24"/>',
        f'<circle class="dot" cx="{left + 14}" cy="24" r="5"/>',
        f'<text class="muted" x="{left + 36}" y="28">HumanEval+ pass@1, 95% CI over tasks</text>',
        f'<circle class="ring" cx="{left + 300}" cy="24" r="5"/>',
        f'<text class="muted" x="{left + 312}" y="28">original HumanEval inputs only</text>',
    ]
    axis_y = top + row_h * max(len(rows), 1)
    for tick in (0, 0.25, 0.5, 0.75, 1.0):
        out.append(
            f'<line class="grid" x1="{x(tick)}" x2="{x(tick)}" y1="{top - 8}" y2="{axis_y}"/>'
        )
        out.append(
            f'<text class="muted" x="{x(tick)}" y="{axis_y + 18}" text-anchor="middle">'
            f"{tick:.0%}</text>"
        )
    for i, (mid, bench, pk, base) in enumerate(rows):
        cy = top + row_h * i + row_h / 2
        out.append(f'<text class="text" x="16" y="{cy - 2}">{escape(mid)}</text>')
        out.append(f'<text class="muted" x="16" y="{cy + 14}">{escape(bench)}</text>')
        tip = f"{mid}: pass@1 {pk['estimate']:.1%} [{pk['ci_low']:.1%}, {pk['ci_high']:.1%}]"
        out.append(
            f'<g><title>{escape(tip)}</title><line class="ci" x1="{x(pk["ci_low"])}" '
            f'x2="{x(pk["ci_high"])}" y1="{cy}" y2="{cy}"/></g>'
        )
        if base is not None:
            out.append(
                f"<g><title>{escape(f'{mid}: original inputs only {base:.1%}')}</title>"
                f'<circle class="ring" cx="{x(base)}" cy="{cy}" r="5"/></g>'
            )
        out.append(
            f"<g><title>{escape(tip)}</title>"
            f'<circle class="dot" cx="{x(pk["estimate"])}" cy="{cy}" r="6"/></g>'
        )
        out.append(
            f'<text class="text" x="{x(pk["ci_high"]) + 10}" y="{cy + 4}">'
            f"{pk['estimate']:.1%}</text>"
        )
    out.append("</svg>")
    return "\n".join(out) + "\n"
