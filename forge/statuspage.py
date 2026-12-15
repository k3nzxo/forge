"""Public status page (status.kenzxo.dev): rendered from data/status.json, which the bot writes every minute.
Only public facts: which sites are up, response time, uptime per day, past incidents. No internals."""
import html
import time
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Berlin")
STATE_TEXT = {"up": ("Operational", "#34c778"), "down": ("Down", "#f05252"), "unknown": ("Checking", "#80838d")}


def day_color(up):
    if up is None:
        return "#2a2c31"
    if up >= 99.9:
        return "#34c778"
    if up >= 99:
        return "#f5b932"
    return "#f05252"


def dur(sec: float) -> str:
    sec = int(sec)
    if sec < 90:
        return f"{sec}s"
    if sec < 5400:
        return f"{sec // 60}m"
    return f"{sec // 3600}h {sec % 3600 // 60}m"


def render(data: dict) -> str:
    services = data.get("services") or []
    stale = time.time() - data.get("updated", 0) > 600
    down = [s for s in services if s.get("state") == "down"]
    if stale or not services:
        head, colr = "Status unknown", "#80838d"
    elif down:
        head, colr = ("Major outage" if len(down) == len(services) else "Partial outage"), "#f05252"
    else:
        head, colr = "All systems operational", "#34c778"
    rows = []
    for s in services:
        label, c = STATE_TEXT.get(s.get("state"), STATE_TEXT["unknown"])
        bars = "".join(
            f"<i style='background:{day_color(d.get('up'))}' title='{html.escape(d['d'])}: "
            f"{'no data' if d.get('up') is None else format(d['up'], '.2f') + ' %'}'></i>" for d in s.get("days", []))
        ms = f"{s['ms']} ms · " if s.get("ms") else ""
        up = s.get("uptime_90")
        rows.append(f"""<section><div class=row><div><b>{html.escape(s['name'])}</b>
<a href="{html.escape(s.get('url') or '#')}">{html.escape((s.get('url') or '').replace('https://', ''))}</a></div>
<span class=pill style="color:{c};background:{c}22">● {label}</span></div>
<div class=bars>{bars}</div><div class=sub><span>90 days ago</span><span>{ms}{'' if up is None else format(up, '.2f') + ' % uptime'}</span><span>today</span></div></section>""")
    incs = []
    for s in services:
        for i in s.get("incidents", [])[:5]:
            incs.append((i["since"], s["name"], i))
    incs.sort(reverse=True)
    inc_html = "".join(
        f"<li><b>{html.escape(name)}</b> was unreachable for {dur(i.get('took') or 0)} · "
        f"{datetime.fromtimestamp(t, TZ).strftime('%d.%m.%Y %H:%M')}</li>" for t, name, i in incs[:8]) or "<li>No incidents in the last 90 days.</li>"
    updated = datetime.fromtimestamp(data.get("updated", time.time()), TZ).strftime("%d.%m.%Y %H:%M")
    return f"""<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<meta http-equiv=refresh content=60><title>Status · kenzxo.dev</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#0e0f11;color:#f0f1f4;font:15px/1.5 Inter,system-ui,sans-serif}}
main{{max-width:760px;margin:0 auto;padding:48px 20px}}h1{{font-size:14px;letter-spacing:.12em;color:#f26b1f;margin:0 0 8px}}
.hero{{background:{colr}1f;border:1px solid {colr}55;color:{colr};border-radius:14px;padding:18px 22px;font-size:20px;font-weight:700;margin:16px 0 28px}}
section{{background:#1b1c20;border-radius:14px;padding:18px 20px;margin-bottom:14px}}.row{{display:flex;justify-content:space-between;align-items:center;gap:12px}}
.row a{{color:#969aa3;text-decoration:none;font-size:13px;margin-left:10px}}.pill{{border-radius:99px;padding:4px 12px;font-size:13px;font-weight:600;white-space:nowrap}}
.bars{{display:flex;gap:2px;height:34px;margin:14px 0 6px}}.bars i{{flex:1;border-radius:3px}}
.sub{{display:flex;justify-content:space-between;color:#5f636c;font-size:12px}}h2{{font-size:15px;margin:34px 0 10px}}
ul{{padding-left:18px;color:#969aa3}}footer{{color:#5f636c;font-size:12px;margin-top:30px}}
</style><main><h1>KENZXO.DEV · STATUS</h1><div class=hero>{head}</div>{''.join(rows)}
<h2>Recent incidents</h2><ul>{inc_html}</ul><footer>Checked every minute · updated {updated}</footer></main></html>"""
