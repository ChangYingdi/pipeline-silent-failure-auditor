#!/usr/bin/env python3
"""Render captured local spans as an SVG waterfall (NOT a Sentry UI screenshot).
Usage: python3 tools/make_waterfall.py traces/captured-spans.json screenshots/local-trace-waterfall.svg"""
import json, sys, html
spans = json.load(open(sys.argv[1]))
# group by trace, roots first
traces = {}
for s in spans: traces.setdefault(s["trace_id"], []).append(s)
rows = []
for tid, ss in traces.items():
    ss.sort(key=lambda s: s["start_timestamp"])
    t0 = min(s["start_timestamp"] for s in ss); t1 = max(s["end_timestamp"] for s in ss)
    mode = next((s["attributes"].get("audit.mode",{}).get("value","?") for s in ss if "audit.mode" in s["attributes"]), "?")
    rows.append((mode, tid[:8], t0, max(t1-t0, 1e-6), ss))
rows.sort(key=lambda r: r[0])
W, row_h, label_w = 1100, 18, 340
H = 70 + sum(30 + len(r[4])*row_h for r in rows)
colors = {"gen_ai.invoke_agent":"#6c5ce7","gen_ai.chat":"#00b894","gen_ai.execute_tool":"#0984e3"}
out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" font-family="monospace" font-size="12">',
       f'<rect width="{W}" height="{H}" fill="#111318"/>',
       f'<text x="16" y="28" fill="#fff" font-size="16">PipelineSilentFailureAuditor — LOCAL captured spans (mock transport, not Sentry UI)</text>',
       f'<text x="16" y="48" fill="#fdcb6e">No SENTRY_DSN was set for this capture. Re-run with a real DSN and replace with Sentry Agents screenshots.</text>']
y = 70
for mode, tid, t0, dur, ss in rows:
    out.append(f'<text x="16" y="{y+14}" fill="#fff" font-size="14">{mode} trace {tid}…  {dur*1000:.0f} ms  {len(ss)} spans</text>'); y += 30
    for s in ss:
        op = s["attributes"].get("sentry.op",{}).get("value","")
        x = label_w + (s["start_timestamp"]-t0)/dur*(W-label_w-20)
        w = max(2, (s["end_timestamp"]-s["start_timestamp"])/dur*(W-label_w-20))
        label = html.escape(s["name"])[:44]
        out.append(f'<text x="16" y="{y+13}" fill="#dfe6e9">{label}</text>')
        out.append(f'<rect x="{x:.1f}" y="{y+3}" width="{w:.1f}" height="11" rx="2" fill="{colors.get(op,"#636e72")}"/>')
        y += row_h
    y += 6
out.append('</svg>')
open(sys.argv[2],"w").write("\n".join(out))
print(f"wrote {sys.argv[2]} traces={len(rows)} spans={len(spans)}")
