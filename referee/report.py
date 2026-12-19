"""Turns the saved runs into the things people read.

- runs/summary.md and runs/summary.json: the numbers, side by side
- docs/index.html: the demo page (a replay of the real runs)
- POST.md: the submission post, with the numbers filled into POST.template.md

Everything here is computed from the local copy of the spans, which holds the
same values that were sent to Sentry. Runs made with the scripted test model
are refused unless --allow-mock is given, so test numbers cannot end up in a post.
"""

from __future__ import annotations

import html
import json
import os
import re
from pathlib import Path

from .dataset import VERDICT_MEANINGS
from .tracing import OP_CHAT, OP_TOOL

VARIANT_LABEL = {"naive": "First cut", "lean": "After the fix"}


def _latest_runs(runs_dir: Path, allow_mock: bool) -> dict[str, dict]:
    latest: dict[str, dict] = {}
    for path in sorted(runs_dir.glob("*.json")):
        if path.name == "summary.json":
            continue
        try:
            run = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if "variant" not in run or "spans" not in run:
            continue
        if run.get("mock") and not allow_mock:
            continue
        current = latest.get(run["variant"])
        if current is None or run["started_at"] >= current["started_at"]:
            run["_file"] = path.name
            latest[run["variant"]] = run
    return latest


def _stats(run: dict) -> dict:
    chats = [s for s in run["spans"] if s["op"] == OP_CHAT]
    tools = [s for s in run["spans"] if s["op"] == OP_TOOL]
    t = run["totals"]
    biggest_tool = max(tools, key=lambda s: s["attrs"].get("referee.result_chars", 0), default=None)
    evidence = [s for s in tools if s["attrs"].get("gen_ai.tool.name") in ("get_events", "robots_summary")]
    slowest = max(chats, key=lambda s: s["duration_ms"], default=None)
    stats = {
        "label": VARIANT_LABEL.get(run["variant"], run["variant"]),
        "model": run["response_model"] or run["model"],
        "provider": run["provider"],
        "dataset": run["dataset"],
        "stop_reason": run["stop_reason"],
        "correct": run["correct"],
        "groups": run["groups"],
        "verdicts_given": sum(1 for v in run["verdicts"] if v["verdict"]),
        "chat_calls": t["chat_calls"],
        "tool_calls": t["tool_calls"],
        "broken_tool_calls": t["broken_tool_calls"],
        "recovered_tool_calls": t["recovered_tool_calls"],
        "input_tokens": t["input_tokens"],
        "output_tokens": t["output_tokens"],
        "total_tokens": t["input_tokens"] + t["output_tokens"],
        "largest_prompt_tokens": t["largest_prompt_tokens"],
        "wall_s": round(run["wall_ms"] / 1000, 1),
        "model_s": round(run["model_ms"] / 1000, 1),
        "tool_ms": round(run["tool_ms"], 1),
        "avg_call_s": round(run["model_ms"] / 1000 / max(1, len(chats)), 2),
        "slowest_call_s": round(slowest["duration_ms"] / 1000, 1) if slowest else 0,
        "slowest_call_turn": slowest["attrs"].get("referee.turn") if slowest else None,
        "tokens_per_correct_verdict": round((t["input_tokens"] + t["output_tokens"]) / run["correct"]) if run["correct"] else None,
        "biggest_tool_result_chars": biggest_tool["attrs"].get("referee.result_chars", 0) if biggest_tool else 0,
        "biggest_tool_result_tool": biggest_tool["attrs"].get("gen_ai.tool.name") if biggest_tool else None,
        "evidence_result_chars": sum(s["attrs"].get("referee.result_chars", 0) for s in evidence),
        "usage_estimated": run["usage_estimated"],
        "trace_id": run.get("trace_id"),
        "conversation_id": run.get("conversation_id"),
        "started_at": run["started_at"],
        "mock": run.get("mock", False),
    }
    price_in, price_out = os.environ.get("PRICE_IN_PER_M"), os.environ.get("PRICE_OUT_PER_M")
    if price_in and price_out:
        stats["cost_usd"] = round(t["input_tokens"] / 1e6 * float(price_in) + t["output_tokens"] / 1e6 * float(price_out), 4)
    return stats


def _n(value) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


ROWS = [
    ("Verdicts right", lambda s: f"{s['correct']} of {s['groups']}"),
    ("How the run ended", lambda s: s["stop_reason"].replace("_", " ")),
    ("Model calls", lambda s: _n(s["chat_calls"])),
    ("Tool calls", lambda s: _n(s["tool_calls"])),
    ("Broken tool calls", lambda s: _n(s["broken_tool_calls"])),
    ("Input tokens, all calls", lambda s: _n(s["input_tokens"])),
    ("Output tokens, all calls", lambda s: _n(s["output_tokens"])),
    ("Largest single prompt (tokens)", lambda s: _n(s["largest_prompt_tokens"])),
    ("Tokens per correct verdict", lambda s: _n(s["tokens_per_correct_verdict"])),
    ("Wall time", lambda s: f"{s['wall_s']} s"),
    ("Time inside model calls", lambda s: f"{s['model_s']} s"),
    ("Slowest model call", lambda s: f"{s['slowest_call_s']} s (turn {s['slowest_call_turn']})"),
    ("Time inside tools", lambda s: f"{s['tool_ms']} ms"),
    ("Evidence the tools sent back (characters)", lambda s: _n(s["evidence_result_chars"])),
]


def _summary_md(stats: dict[str, dict], runs: dict[str, dict]) -> str:
    order = [v for v in ("naive", "lean") if v in stats]
    any_run = runs[order[0]]
    lines = ["# Run summary", ""]
    lines.append(f"Model `{stats[order[0]]['model']}` via {stats[order[0]]['provider']}. Dataset `{any_run['dataset']}` ({any_run['dataset_events']} requests, {any_run['groups']} groups).")
    if any(s["mock"] for s in stats.values()):
        lines += ["", "**These numbers come from the scripted test model. They are not real results.**"]
    if any(s["usage_estimated"] for s in stats.values()):
        lines += ["", "The endpoint did not report token usage for at least one call, so those counts are estimates (4 characters per token)."]
    lines += ["", "| | " + " | ".join(f"{stats[v]['label']} (`{v}`)" for v in order) + " |", "|---|" + "---|" * len(order)]
    for title, fn in ROWS:
        lines.append(f"| {title} | " + " | ".join(fn(stats[v]) for v in order) + " |")
    if all("cost_usd" in stats[v] for v in order):
        lines.append("| Cost at the configured price | " + " | ".join(f"${stats[v]['cost_usd']}" for v in order) + " |")
    lines.append("| Sentry trace id | " + " | ".join(f"`{stats[v]['trace_id']}`" if stats[v]["trace_id"] else "not sent" for v in order) + " |")
    lines += ["", "## Verdicts", "", "| Group | Answer key | " + " | ".join(stats[v]["label"] for v in order) + " |", "|---|---|" + "---|" * len(order)]
    by_variant = {v: {r["group"]: r for r in runs[v]["verdicts"]} for v in order}
    for row in any_run["verdicts"]:
        cells = []
        for v in order:
            r = by_variant[v][row["group"]]
            cells.append(f"{r['verdict'] or 'none'} {'✓' if r['correct'] else '✗'}")
        lines.append(f"| {row['group']} | {row['truth']} | " + " | ".join(cells) + " |")
    lines += ["", "## Broken tool calls", ""]
    found = False
    for v in order:
        for s in runs[v]["spans"]:
            if s["op"] == OP_TOOL and s["status"] == "error":
                found = True
                lines.append(f"- {stats[v]['label']}, turn {s['attrs'].get('referee.turn')}: `{s['attrs'].get('gen_ai.tool.name')}` with `{s['attrs'].get('arguments', '')}` answered: {s['attrs'].get('error.message')}")
    if not found:
        lines.append("None in these runs.")
    lines += ["", "## Prompt size per model call (input tokens)", ""]
    for v in order:
        sizes = [s["attrs"].get("gen_ai.usage.input_tokens", 0) for s in runs[v]["spans"] if s["op"] == OP_CHAT]
        lines.append(f"- {stats[v]['label']}: " + ", ".join(_n(x) for x in sizes))
    return "\n".join(lines) + "\n"


# ---- demo page ---------------------------------------------------------------------------

CSS = """
:root{color-scheme:light;--bg:#f6f5f2;--surface:#fff;--text:#191919;--muted:#666;--border:#dedcd6;--grid:#ebe9e4;
--naive:#f47230;--lean:#257de0;--tool:#9a9a9a;--bad:#c62828;--good:#1b7a2f}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#121212;--surface:#191919;--text:#efefef;--muted:#9c9c9c;--border:#333;--grid:#2a2a2a;
--naive:#e76624;--lean:#338ced;--tool:#777;--bad:#ef6b6b;--good:#4cc267}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:16px/1.55 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1040px;margin:0 auto;padding:32px 20px 64px}h1{font-size:2rem;line-height:1.2;margin:0 0 8px}h2{font-size:1.25rem;margin:40px 0 12px}
p{margin:0 0 12px;max-width:70ch}.muted{color:var(--muted)}.note{border:1px solid var(--border);background:var(--surface);border-radius:8px;padding:12px 16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px}.card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:16px}
.card h3{margin:0 0 4px;font-size:1rem;display:flex;align-items:center;gap:8px}.dot{width:12px;height:12px;border-radius:3px;display:inline-block}
.tiles{display:grid;grid-template-columns:repeat(2,1fr);gap:12px;margin-top:12px}.tile b{display:block;font-size:1.5rem;line-height:1.2}.tile span{color:var(--muted);font-size:.85rem}
table{border-collapse:collapse;width:100%;background:var(--surface);border:1px solid var(--border);border-radius:10px;overflow:hidden}th,td{text-align:left;padding:8px 12px;border-bottom:1px solid var(--grid);vertical-align:top}
th{font-size:.85rem;color:var(--muted);font-weight:600}tr:last-child td{border-bottom:0}.ok{color:var(--good);font-weight:600}.bad{color:var(--bad);font-weight:600}
svg{display:block;width:100%;height:auto}svg text{fill:var(--muted);font-size:11px}.scroll{overflow-x:auto}
details{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:10px 14px;margin-top:12px}summary{cursor:pointer;font-weight:600}
code{font:13px ui-monospace,SFMono-Regular,Consolas,monospace;overflow-wrap:anywhere}ol.steps{padding-left:20px;margin:10px 0 0}ol.steps li{margin-bottom:6px}
.legend{display:flex;gap:16px;flex-wrap:wrap;color:var(--muted);font-size:.85rem;margin:6px 0}.legend span{display:inline-flex;align-items:center;gap:6px}
"""


def _e(value) -> str:
    return html.escape(str(value), quote=True)


def _compact(n: int) -> str:
    if n >= 10_000:
        return f"{n / 1000:.0f}k"
    if n >= 1_000:
        return f"{n / 1000:.1f}k"
    return str(n)


def _bars(run: dict, color: str, y_max: int) -> str:
    """Input tokens per model call. Both variants share y_max so the panels compare honestly."""
    sizes = [(s["attrs"].get("referee.turn"), s["attrs"].get("gen_ai.usage.input_tokens", 0)) for s in run["spans"] if s["op"] == OP_CHAT]
    width, height, left, bottom, top = 480, 190, 52, 24, 10
    plot_w, plot_h = width - left - 8, height - bottom - top
    slot = plot_w / max(1, len(sizes))
    bar_w = max(2.0, min(22.0, slot - 2))
    parts = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Input tokens per model call">']
    for frac in (0, 0.5, 1):
        y = top + plot_h * (1 - frac)
        parts.append(f'<line x1="{left}" x2="{width - 8}" y1="{y:.1f}" y2="{y:.1f}" style="stroke:var(--grid)"/>')
        parts.append(f'<text x="{left - 6}" y="{y + 4:.1f}" text-anchor="end">{_compact(int(y_max * frac))}</text>')
    for i, (turn, tokens) in enumerate(sizes):
        h = plot_h * tokens / y_max if y_max else 0
        x = left + i * slot + (slot - bar_w) / 2
        parts.append(f'<rect x="{x:.1f}" y="{top + plot_h - h:.1f}" width="{bar_w:.1f}" height="{max(h, 1):.1f}" rx="2" style="fill:{color}"><title>Call {turn}: {tokens:,} input tokens</title></rect>')
    if sizes:
        parts.append(f'<text x="{left}" y="{height - 6}">call 1</text><text x="{width - 8}" y="{height - 6}" text-anchor="end">call {len(sizes)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _timeline(run: dict, color: str) -> str:
    spans = [s for s in run["spans"] if s["op"] in (OP_CHAT, OP_TOOL)]
    if not spans:
        return ""
    total = max(s["start_ms"] + s["duration_ms"] for s in spans) or 1
    width, row, left = 960, 16, 8
    height = 34
    parts = [f'<svg viewBox="0 0 {width} {height + 18}" role="img" aria-label="Timeline of model calls and tool calls">']
    for s in spans:
        x = left + (width - 2 * left) * s["start_ms"] / total
        w = max(1.5, (width - 2 * left) * s["duration_ms"] / total)
        is_chat = s["op"] == OP_CHAT
        fill = color if is_chat else ("var(--bad)" if s["status"] == "error" else "var(--tool)")
        y = 2 if is_chat else 2 + row
        label = s["name"] + (" (broken)" if s["status"] == "error" else "")
        parts.append(f'<rect x="{x:.1f}" y="{y}" width="{w:.1f}" height="{row - 3}" rx="2" style="fill:{fill}"><title>{_e(label)}: {s["duration_ms"]:,} ms</title></rect>')
    parts.append(f'<text x="{left}" y="{height + 12}">0 s</text><text x="{width - left}" y="{height + 12}" text-anchor="end">{total / 1000:.1f} s</text></svg>')
    return "".join(parts)


def _steps(run: dict) -> str:
    items = []
    for s in run["spans"]:
        a = s["attrs"]
        if s["op"] == OP_CHAT:
            said = f' It said: “{_e(a.get("preview"))}”' if a.get("preview") else ""
            items.append(f'<li><b>Model call {a.get("referee.turn")}</b>: {a.get("gen_ai.usage.input_tokens", 0):,} tokens in, {a.get("gen_ai.usage.output_tokens", 0):,} out, {s["duration_ms"] / 1000:.1f} s.{said}</li>')
        elif s["op"] == OP_TOOL:
            if s["status"] == "error":
                tail = f'<span class="bad">✗ broken:</span> {_e(a.get("error.message"))}'
            else:
                tail = f'sent back {a.get("referee.result_chars", 0):,} characters: <code>{_e(a.get("result_preview", ""))}</code>'
            items.append(f'<li>Tool <code>{_e(a.get("gen_ai.tool.name"))}</code> <code>{_e(a.get("arguments", ""))}</code> {tail}</li>')
    return '<ol class="steps">' + "".join(items) + "</ol>"


def _demo_html(stats: dict[str, dict], runs: dict[str, dict]) -> str:
    order = [v for v in ("naive", "lean") if v in stats]
    first = runs[order[0]]
    y_max = max((s["attrs"].get("gen_ai.usage.input_tokens", 0) for v in order for s in runs[v]["spans"] if s["op"] == OP_CHAT), default=1) or 1
    repo = os.environ.get("REPO_URL", "")
    out = ['<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
           "<title>Robots Referee: replay of a traced agent run</title><style>" + CSS + "</style></head><body><main>"]
    out.append("<h1>Robots Referee</h1>")
    out.append('<p>An AI agent reads crawler logs from a honeypot wiki and rules on which crawlers respected <code>robots.txt</code>. Every model call and tool call is traced with Sentry Agent Tracing.</p>')
    out.append(f'<p class="note">This page is a replay of real runs on {_e(first["started_at"][:10])}: model <code>{_e(stats[order[0]]["model"])}</code> via {_e(stats[order[0]]["provider"])}, dataset <code>{_e(first["dataset"])}</code> ({first["dataset_events"]:,} requests, {first["groups"]} crawler groups). The numbers are the same ones sent to Sentry. The same agent ran twice with the same prompt. Only its tools changed between the runs.</p>')
    if any(s["mock"] for s in stats.values()):
        out.append('<p class="note bad">Test build: these runs used the scripted test model, not a real one.</p>')

    out.append('<h2>The two runs</h2><div class="grid">')
    for v in order:
        s = stats[v]
        out.append(f'<div class="card"><h3><span class="dot" style="background:var(--{v})"></span>{_e(s["label"])} <span class="muted">(<code>{v}</code> tools)</span></h3>')
        out.append(f'<p class="muted">Ended: {_e(s["stop_reason"].replace("_", " "))}</p><div class="tiles">')
        for big, small in ((f'{s["correct"]} of {s["groups"]}', "verdicts right"), (f'{s["input_tokens"]:,}', "input tokens"), (f'{s["wall_s"]} s', "wall time"), (f'{s["broken_tool_calls"]}', "broken tool calls"), (f'{s["chat_calls"]}', "model calls"), (f'{s["largest_prompt_tokens"]:,}', "largest prompt (tokens)")):
            out.append(f'<div class="tile"><b>{_e(big)}</b><span>{_e(small)}</span></div>')
        out.append("</div></div>")
    out.append("</div>")

    out.append("<h2>Prompt size, call by call</h2><p>Each bar is one model call, and its height is the input tokens of that call. Both charts use the same scale.</p>")
    out.append('<div class="grid">')
    for v in order:
        out.append(f'<div class="card"><h3><span class="dot" style="background:var(--{v})"></span>{_e(stats[v]["label"])}</h3>{_bars(runs[v], f"var(--{v})", y_max)}</div>')
    out.append("</div><details><summary>The same numbers as a table</summary><div class=\"scroll\"><table><tr><th>Call</th>" + "".join(f"<th>{_e(stats[v]['label'])}</th>" for v in order) + "</tr>")
    series = {v: [s["attrs"].get("gen_ai.usage.input_tokens", 0) for s in runs[v]["spans"] if s["op"] == OP_CHAT] for v in order}
    for i in range(max(len(x) for x in series.values())):
        out.append(f"<tr><td>{i + 1}</td>" + "".join(f"<td>{series[v][i]:,}</td>" if i < len(series[v]) else "<td></td>" for v in order) + "</tr>")
    out.append("</table></div></details>")

    out.append("<h2>Where the time went</h2>")
    out.append('<div class="legend"><span><span class="dot" style="background:var(--naive)"></span><span class="dot" style="background:var(--lean)"></span>model call (top row)</span><span><span class="dot" style="background:var(--tool)"></span>tool call (bottom row)</span><span><span class="dot" style="background:var(--bad)"></span>✗ broken tool call</span></div>')
    for v in order:
        out.append(f'<div class="card" style="margin-bottom:12px"><h3>{_e(stats[v]["label"])}: {stats[v]["model_s"]} s in the model, {stats[v]["tool_ms"]} ms in tools</h3><div class="scroll">{_timeline(runs[v], f"var(--{v})")}</div></div>')

    out.append('<h2>The verdicts</h2><div class="scroll"><table><tr><th>Crawler group</th><th>Answer key</th>' + "".join(f"<th>{_e(stats[v]['label'])}</th>" for v in order) + "</tr>")
    by_variant = {v: {r["group"]: r for r in runs[v]["verdicts"]} for v in order}
    for row in first["verdicts"]:
        cells = ""
        for v in order:
            r = by_variant[v][row["group"]]
            mark = '<span class="ok">✓ right</span>' if r["correct"] else '<span class="bad">✗ wrong</span>'
            cells += f'<td>{_e(r["verdict"] or "no verdict")} {mark}<br><span class="muted">{_e(r["reason"])}</span></td>'
        out.append(f'<tr><td><code>{_e(row["group"])}</code></td><td>{_e(row["truth"])}</td>{cells}</tr>')
    out.append("</table></div>")
    out.append('<p class="muted" style="margin-top:12px">The answer key is computed by plain Python from the same logs. ' + " ".join(f"<b>{k}</b>: {_e(v)}." for k, v in VERDICT_MEANINGS.items()) + "</p>")

    out.append("<h2>Every step</h2>")
    for v in order:
        out.append(f'<details><summary>{_e(stats[v]["label"])}: {stats[v]["chat_calls"]} model calls, {stats[v]["tool_calls"]} tool calls</summary>{_steps(runs[v])}</details>')
    if repo:
        out.append(f'<p style="margin-top:32px">Code: <a href="{_e(repo)}">{_e(repo)}</a></p>')
    out.append("</main></body></html>")
    return "".join(out)


# ---- the post ----------------------------------------------------------------------------


def _fill(template: str, values: dict) -> str:
    def replace(match):
        key = match.group(1)
        return _n(values[key]) if key in values else match.group(0)

    return re.sub(r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}", replace, template)


def build_report(root: Path, allow_mock: bool = False) -> int:
    runs = _latest_runs(root / "runs", allow_mock)
    if not runs:
        print("No real runs found in runs/. Run `python -m referee run` first.")
        return 1
    stats = {v: _stats(r) for v, r in runs.items()}
    (root / "runs" / "summary.md").write_text(_summary_md(stats, runs), encoding="utf-8")
    (root / "runs" / "summary.json").write_text(json.dumps(stats, indent=1), encoding="utf-8")
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs" / "index.html").write_text(_demo_html(stats, runs), encoding="utf-8")
    print("wrote runs/summary.md, runs/summary.json, docs/index.html")

    template = root / "POST.template.md"
    if template.exists() and {"naive", "lean"} <= set(stats):
        values = {f"{v}.{k}": val for v, s in stats.items() for k, val in s.items()}
        n, l = stats["naive"], stats["lean"]
        values["input_ratio"] = round(n["input_tokens"] / l["input_tokens"], 1) if l["input_tokens"] else None
        values["wall_ratio"] = round(n["wall_s"] / l["wall_s"], 1) if l["wall_s"] else None
        values["evidence_ratio"] = round(n["evidence_result_chars"] / l["evidence_result_chars"]) if l["evidence_result_chars"] else None
        values["dataset"] = runs["naive"]["dataset"]
        values["dataset_events"] = runs["naive"]["dataset_events"]
        values["groups"] = runs["naive"]["groups"]
        values["repo_url"] = os.environ.get("REPO_URL", "{{repo_url}}")
        values["demo_url"] = os.environ.get("DEMO_URL", "{{demo_url}}")
        summary = (root / "runs" / "summary.md").read_text(encoding="utf-8")
        values_table = summary.split("\n\n", 2)[-1].split("\n## Verdicts")[0].strip()
        verdict_table = summary.split("## Verdicts\n\n", 1)[1].split("\n\n## ")[0].strip()
        filled = _fill(template.read_text(encoding="utf-8"), values)
        filled = filled.replace("<!-- NUMBERS_TABLE -->", values_table).replace("<!-- VERDICT_TABLE -->", verdict_table)
        (root / "POST.md").write_text(filled, encoding="utf-8")
        print("wrote POST.md from POST.template.md")
    elif template.exists():
        print("POST.md not written: it needs one real run of each variant (naive and lean).")
    missing = [v for v in ("naive", "lean") if v not in stats]
    if missing:
        print("Missing a real run for: " + ", ".join(missing))
        return 1
    return 0
