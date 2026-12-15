"""Images for Discord (Pillow): the live status board and the commit heatmap. Dark, calm, one accent colour."""
import glob
import io
import os
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

from . import ui

TZ = ZoneInfo("Europe/Berlin")
BG, CARD, CARD2, GRID, TEXT, MUTED, FAINT = (14, 15, 17), (27, 28, 32), (35, 37, 42), (48, 50, 56), (240, 241, 244), (150, 154, 163), (95, 99, 108)
ORANGE, GREEN, RED, YELLOW, BLUE, PURPLE = (242, 107, 31), (52, 199, 120), (240, 82, 82), (245, 185, 50), (96, 160, 255), (170, 120, 240)
LINE_COLORS = [ORANGE, BLUE, PURPLE, GREEN]
S = 2  # draw at 2x and scale down: smooth edges
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

FONT_GLOBS = {
    "regular": ["/usr/share/fonts/opentype/inter/Inter-Regular.otf", "/usr/share/fonts/**/Inter-Regular.*",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "C:/Windows/Fonts/segoeui.ttf"],
    "medium": ["/usr/share/fonts/opentype/inter/Inter-Medium.otf", "/usr/share/fonts/**/Inter-Medium.*",
               "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "C:/Windows/Fonts/seguisb.ttf"],
    "bold": ["/usr/share/fonts/opentype/inter/Inter-Bold.otf", "/usr/share/fonts/**/Inter-Bold.*",
             "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "C:/Windows/Fonts/segoeuib.ttf"],
}


@lru_cache(maxsize=8)
def _font_path(weight: str) -> Optional[str]:
    env = os.environ.get(f"FORGE_FONT_{weight.upper()}")
    for pattern in ([env] if env else []) + FONT_GLOBS[weight]:
        hits = glob.glob(pattern, recursive=True)
        if hits:
            return hits[0]
    return None


@lru_cache(maxsize=64)
def font(size: int, weight: str = "regular"):
    path = _font_path(weight)
    return ImageFont.truetype(path, size * S) if path else ImageFont.load_default(size=size * S)


def _mix(c, bg=CARD, a: float = 0.25):
    return tuple(int(bg[i] + (c[i] - bg[i]) * a) for i in range(3))


class Canvas:
    def __init__(self, w: int, h: int, bg=BG):
        self.w, self.h = w, h
        self.img = Image.new("RGB", (w * S, h * S), bg)
        self.d = ImageDraw.Draw(self.img)

    def rect(self, box, fill, r: int = 0, outline=None):
        x0, y0, x1, y1 = (v * S for v in box)
        if r:
            self.d.rounded_rectangle((x0, y0, x1, y1), radius=r * S, fill=fill, outline=outline, width=S if outline else 0)
        else:
            self.d.rectangle((x0, y0, x1, y1), fill=fill)

    def text(self, xy, s: str, size: int = 13, fill=TEXT, anchor: str = "la", weight: str = "regular"):
        self.d.text((xy[0] * S, xy[1] * S), s, font=font(size, weight), fill=fill, anchor=anchor)

    def width(self, s: str, size: int, weight: str = "regular") -> float:
        return self.d.textlength(s, font=font(size, weight)) / S

    def line(self, pts, fill, width: float = 2):
        if len(pts) > 1:
            self.d.line([(x * S, y * S) for x, y in pts], fill=fill, width=int(width * S), joint="curve")

    def poly(self, pts, fill):
        if len(pts) > 2:
            self.d.polygon([(x * S, y * S) for x, y in pts], fill=fill)

    def circle(self, c, r, fill):
        self.d.ellipse(((c[0] - r) * S, (c[1] - r) * S, (c[0] + r) * S, (c[1] + r) * S), fill=fill)

    def arc(self, c, r, start, end, fill, width):
        box = ((c[0] - r) * S, (c[1] - r) * S, (c[0] + r) * S, (c[1] + r) * S)
        self.d.arc(box, start, end, fill=fill, width=int(width * S))

    def pill(self, xy, s: str, fg, bg, size: int = 12, anchor_right: bool = False, dot: bool = True):
        w = self.width(s, size, "bold") + 24 + (14 if dot else 0)
        x0 = xy[0] - w if anchor_right else xy[0]
        y0 = xy[1]
        h = size + 14
        self.rect((x0, y0, x0 + w, y0 + h), bg, h // 2)
        tx = x0 + 12
        if dot:
            self.circle((tx + 4, y0 + h / 2), 4, fg)
            tx += 14
        self.text((tx, y0 + h / 2), s, size, fg, "lm", "bold")
        return w

    def png(self) -> bytes:
        out = io.BytesIO()
        self.img.resize((self.w, self.h), Image.LANCZOS).save(out, "PNG", optimize=True)
        return out.getvalue()


# ---------------------------------------------------------------- series helpers
def smooth(series, step: int = 300, key: int = 1):
    """Mean per time window; a window containing an outage (-1) becomes a gap."""
    out, cur, vals, bad = [], None, [], False
    for row in series:
        b = int(row[0] // step)
        if b != cur and cur is not None:
            out.append([cur * step + step / 2, -1 if bad or not vals else sum(vals) / len(vals)])
            vals, bad = [], False
        cur = b
        v = row[key]
        if v is None:
            continue
        if v < 0:
            bad = True
        else:
            vals.append(v)
    if cur is not None:
        out.append([cur * step + step / 2, -1 if bad or not vals else sum(vals) / len(vals)])
    return out


def _xy(series, t0, t1, box, vmax):
    x0, y0, x1, y1 = box
    pts = []
    for t, v in series:
        if v is None or v < 0:
            pts.append(None)
            continue
        pts.append((x0 + (t - t0) / (t1 - t0) * (x1 - x0), y1 - min(v, vmax) / vmax * (y1 - y0)))
    return pts


def _segments(pts):
    seg = []
    for p in pts:
        if p is None:
            if seg:
                yield seg
            seg = []
        else:
            seg.append(p)
    if seg:
        yield seg


def _blocks(series, t0, t1, n) -> List[Optional[float]]:
    size = (t1 - t0) / n
    ok, tot = [0] * n, [0] * n
    for t, ms in series:
        i = int((t - t0) / size)
        if 0 <= i < n:
            tot[i] += 1
            ok[i] += ms >= 0
    return [None if not tot[i] else ok[i] / tot[i] for i in range(n)]


def _hours(c: Canvas, x0, x1, y, t0, t1, every_h=3, size=11):
    t = datetime.fromtimestamp(t0, TZ).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    while t.timestamp() < t1:
        if t.hour % every_h == 0:
            c.text((x0 + (t.timestamp() - t0) / (t1 - t0) * (x1 - x0), y), t.strftime("%H:%M"), size, FAINT, "ma")
        t += timedelta(hours=1)


def _label(c: Canvas, x, y, s):
    c.text((x, y), s.upper(), 11, MUTED, "la", "bold")


def _status_color(kind: str):
    return {"ok": GREEN, "warn": YELLOW, "down": RED, "busy": BLUE}.get(kind, MUTED)


# ---------------------------------------------------------------- status board
def board(data: dict) -> bytes:
    """The #dashboard image. data keys: status, title, now, projects, server, health, host, containers, jobs."""
    W, H, P, G = 1280, 1004, 28, 20
    c = Canvas(W, H)
    now = data["now"]
    t1, t0 = now, now - 86400

    # header
    c.text((P, 30), data.get("title", "kenzxo.dev"), 30, TEXT, "la", "bold")
    tw = c.width(data.get("title", "kenzxo.dev"), 30, "bold")
    c.text((P + tw + 14, 44), "WORKSTATION", 13, FAINT, "la", "bold")
    kind, label = data["status"]
    col = _status_color(kind)
    c.pill((W - P, 30), label.upper(), col, _mix(col, BG, 0.16), 13, anchor_right=True)
    c.text((W - P, 74), "Updated " + datetime.fromtimestamp(now, TZ).strftime("%a %d %b · %H:%M %Z"), 12, FAINT, "ra")

    # row 1: project cards + server gauges
    y0, y1 = 104, 328
    projects = data["projects"][:2]
    cols = len(projects) + 1
    cw = (W - 2 * P - (cols - 1) * G) / cols
    for i, p in enumerate(projects):
        x0 = P + i * (cw + G)
        _project_card(c, (x0, y0, x0 + cw, y1), p, now)
    sx = P + len(projects) * (cw + G)
    _server_card(c, (sx, y0, sx + cw, y1), data["server"])

    # row 2: response time
    y0, y1 = 348, 608
    c.rect((P, y0, W - P, y1), CARD, 16)
    _label(c, P + 22, y0 + 20, "Response time · 24 h")
    box = (P + 62, y0 + 58, W - P - 26, y1 - 40)
    series = data["health"]
    allms = sorted(ms for _, (_, s) in series.items() for t, ms in s if ms >= 0 and t >= t0)
    p95 = allms[int(len(allms) * 0.95)] if allms else 100
    vmax = max(100, -(-p95 * 1.3 // 100) * 100)            # round up to 100 so the four steps are round numbers
    vmax = int(vmax)
    for k in range(5):
        y = box[3] - k / 4 * (box[3] - box[1])
        c.line([(box[0], y), (box[2], y)], GRID, 1)
        c.text((box[0] - 10, y), f"{int(vmax * k / 4)}", 11, FAINT, "rm")
    _hours(c, box[0], box[2], box[3] + 12, t0, t1)
    lx = W - P - 22
    for n, (key, (name, s)) in enumerate(series.items()):
        colr = LINE_COLORS[n % len(LINE_COLORS)]
        s = [r for r in s if r[0] >= t0]
        for t, ms in s:
            if ms < 0:
                x = box[0] + (t - t0) / (t1 - t0) * (box[2] - box[0])
                c.rect((x - 1.5, box[1], x + 1.5, box[3]), _mix(RED, CARD, 0.55))
        for seg in _segments(_xy(smooth(s), t0, t1, box, vmax)):
            if n == 0 and len(seg) > 1:
                c.poly(seg + [(seg[-1][0], box[3]), (seg[0][0], box[3])], _mix(colr, CARD, 0.14))
            c.line(seg, colr, 2.2)
        okms = sorted(ms for _, ms in s if ms >= 0)
        if okms:
            txt = f"{name}   avg {int(sum(okms) / len(okms))} ms · p95 {okms[int(len(okms) * 0.95)]} ms"
        else:
            txt = f"{name}   no data yet"
        c.text((lx, y0 + 20), txt, 12, colr, "ra", "medium")
        lx -= c.width(txt, 12, "medium") + 28

    # row 3: availability strip
    y0, y1 = 628, 714
    c.rect((P, y0, W - P, y1), CARD, 16)
    first = next(iter(series.values()), ("", []))
    s24 = [r for r in first[1] if r[0] >= t0]
    blocks = _blocks(s24, t0, t1, 96)
    up = 100 * sum(1 for _, ms in s24 if ms >= 0) / len(s24) if s24 else None
    _label(c, P + 22, y0 + 18, "Availability · 24 h")
    if up is not None:
        c.text((W - P - 22, y0 + 16), f"{up:.2f} %", 14, GREEN if up >= 99.9 else (YELLOW if up >= 99 else RED), "ra", "bold")
    bx0, bx1, by = P + 22, W - P - 22, y0 + 46
    bw = (bx1 - bx0) / 96
    for i, b in enumerate(blocks):
        colr = GRID if b is None else (GREEN if b >= 0.999 else (YELLOW if b >= 0.5 else RED))
        c.rect((bx0 + i * bw + 1.5, by, bx0 + (i + 1) * bw - 1.5, by + 24), colr, 3)

    # row 4: cpu/ram history + containers + workshop
    y0, y1 = 734, H - P
    wl = (W - 2 * P - 2 * G) * 0.46
    wm = (W - 2 * P - 2 * G) * 0.30
    wr = (W - 2 * P - 2 * G) - wl - wm
    _host_chart(c, (P, y0, P + wl, y1), data["host"], t0, t1)
    _containers_card(c, (P + wl + G, y0, P + wl + G + wm, y1), data.get("containers"))
    _jobs_card(c, (P + wl + wm + 2 * G, y0, W - P, y1), data.get("jobs") or {})
    return c.png()


def _spark(c: Canvas, box, values: List[float], colr):
    k = max(1, len(values) // 30)            # ~30 Punkte: ruhige Linie
    chunks = [values[i:i + k] for i in range(0, len(values), k)]
    values = [None if any(v is None or v < 0 for v in ch) else sum(ch) / len(ch) for ch in chunks]
    vals = [v for v in values if v is not None and v >= 0]
    if len(vals) < 2:
        return
    lo, hi = min(vals), max(vals)
    hi = max(hi, lo + 10)
    x0, y0, x1, y1 = box
    n = len(values)
    pts = []
    for i, v in enumerate(values):
        if v is None or v < 0:
            pts.append(None)
            continue
        pts.append((x0 + i / (n - 1) * (x1 - x0), y1 - (v - lo) / (hi - lo) * (y1 - y0)))
    for seg in _segments(pts):
        if len(seg) > 1:
            c.poly(seg + [(seg[-1][0], y1), (seg[0][0], y1)], _mix(colr, CARD, 0.12))
        c.line(seg, colr, 1.8)


def _project_card(c: Canvas, box, p: dict, now: float):
    x0, y0, x1, y1 = box
    c.rect(box, CARD, 16)
    kind = p.get("state", "ok")
    col = _status_color(kind)
    c.circle((x0 + 28, y0 + 30), 11, _mix(col, CARD, 0.25))
    c.circle((x0 + 28, y0 + 30), 5.5, col)
    c.text((x0 + 46, y0 + 30), p["name"], 17, TEXT, "lm", "bold")
    c.text((x1 - 20, y0 + 30), p.get("state_text", ""), 12, col, "rm", "bold")
    if p.get("ms") is not None:
        c.text((x0 + 22, y0 + 58), f"{p['ms']}", 40, TEXT, "la", "bold")
        c.text((x0 + 26 + c.width(f"{p['ms']}", 40, "bold"), y0 + 80), "ms", 14, MUTED, "la", "medium")
        _spark(c, (x0 + 150, y0 + 64, x1 - 22, y0 + 108), p.get("spark") or [], ORANGE)
    else:
        c.text((x0 + 22, y0 + 62), p.get("big", "–"), 34, TEXT, "la", "bold")
        c.text((x0 + 22, y0 + 104), p.get("big_label", ""), 12, MUTED)
    stats = p.get("stats") or []
    sw = (x1 - x0 - 44) / max(1, len(stats))
    for i, (val, lab) in enumerate(stats):
        sx = x0 + 22 + i * sw
        c.text((sx, y0 + 136), val, 16, TEXT, "la", "bold")
        c.text((sx, y0 + 162), lab.upper(), 10, FAINT, "la", "bold")
    c.line([(x0 + 22, y1 - 40), (x1 - 22, y1 - 40)], CARD2, 1)
    if p.get("footer"):
        c.text((x0 + 22, y1 - 16), p["footer"], 11, MUTED, "ls")


def _gauge(c: Canvas, center, r, frac: Optional[float], label: str, value: str):
    c.arc(center, r, 135, 405, GRID, 9)
    if frac is not None:
        f = max(0.0, min(1.0, frac))
        col = GREEN if f < 0.7 else (YELLOW if f < 0.9 else RED)
        if f > 0.005:
            c.arc(center, r, 135, 135 + 270 * f, col, 9)
    c.text((center[0], center[1] - 2), value, 17, TEXT, "mm", "bold")
    c.text((center[0], center[1] + r - 2), label.upper(), 10, MUTED, "mm", "bold")


def _server_card(c: Canvas, box, s: dict):
    x0, y0, x1, y1 = box
    c.rect(box, CARD, 16)
    _label(c, x0 + 22, y0 + 22, "Server")
    w = x1 - x0
    cy = y0 + 112
    r = min(44, (w - 60) / 6.6)
    vals = [("CPU", s.get("cpu_frac"), s.get("cpu_text", "–")), ("RAM", s.get("ram_frac"), s.get("ram_text", "–")),
            ("Disk", s.get("disk_frac"), s.get("disk_text", "–"))]
    for i, (lab, frac, txt) in enumerate(vals):
        _gauge(c, (x0 + w * (i + 0.5) / 3, cy), r, frac, lab, txt)
    c.line([(x0 + 22, y1 - 40), (x1 - 22, y1 - 40)], CARD2, 1)
    c.text((x0 + 22, y1 - 16), s.get("footer", ""), 11, MUTED, "ls")


def _host_chart(c: Canvas, box, host, t0, t1):
    x0, y0, x1, y1 = box
    c.rect(box, CARD, 16)
    _label(c, x0 + 22, y0 + 20, "CPU / RAM · 24 h")
    hb = (x0 + 52, y0 + 56, x1 - 22, y1 - 40)
    for k in range(3):
        y = hb[3] - k / 2 * (hb[3] - hb[1])
        c.line([(hb[0], y), (hb[2], y)], GRID, 1)
        c.text((hb[0] - 8, y), f"{50 * k}%", 11, FAINT, "rm")
    hs = [r for r in host if r[0] >= t0]
    for idx, col in ((2, PURPLE), (1, BLUE)):
        for seg in _segments(_xy(smooth(hs, 300, idx), t0, t1, hb, 100)):
            c.line(seg, col, 2)
    last = hs[-1] if hs else [0, None, None]
    c.text((x1 - 22, y0 + 20), f"RAM {last[2]:.0f}%" if last[2] is not None else "RAM –", 12, PURPLE, "ra", "bold")
    c.text((x1 - 100, y0 + 20), f"CPU {last[1]:.0f}%" if last[1] is not None else "CPU –", 12, BLUE, "ra", "bold")
    _hours(c, hb[0], hb[2], hb[3] + 10, t0, t1, 6)


def _containers_card(c: Canvas, box, cs):
    x0, y0, x1, y1 = box
    c.rect(box, CARD, 16)
    _label(c, x0 + 22, y0 + 20, "Containers")
    if cs is None:
        c.text((x0 + 22, y0 + 60), "not available", 13, FAINT)
        return
    ok = sum(1 for x in cs if x["ok"])
    c.text((x1 - 22, y0 + 20), f"{ok}/{len(cs)} up", 12, GREEN if ok == len(cs) else RED, "ra", "bold")
    y = y0 + 56
    for x in cs[:9]:
        if y > y1 - 24:
            break
        c.circle((x0 + 28, y + 8), 4.5, GREEN if x["ok"] else RED)
        c.text((x0 + 42, y + 8), x["name"], 13, TEXT if x["ok"] else RED, "lm", "medium")
        c.text((x1 - 22, y + 8), x.get("note", ""), 11, FAINT, "rm")
        y += 26


def _jobs_card(c: Canvas, box, jobs: dict):
    x0, y0, x1, y1 = box
    c.rect(box, CARD, 16)
    _label(c, x0 + 22, y0 + 20, "Workshop")
    if not jobs.get("ready", True):
        c.text((x0 + 22, y0 + 60), "not set up", 13, FAINT)
        return
    run, q = jobs.get("running", 0), jobs.get("queued", 0)
    c.text((x0 + 22, y0 + 50), str(run), 34, BLUE if run else TEXT, "la", "bold")
    c.text((x0 + 22, y0 + 92), "RUNNING", 10, FAINT, "la", "bold")
    c.text((x0 + 110, y0 + 50), str(q), 34, TEXT, "la", "bold")
    c.text((x0 + 110, y0 + 92), "QUEUED", 10, FAINT, "la", "bold")
    y = y0 + 124
    colors = {"running": BLUE, "queued": MUTED, "done": PURPLE, "merged": GREEN, "answered": GREEN, "failed": RED, "stopped": FAINT, "dropped": FAINT}
    for jid, title, status in (jobs.get("recent") or [])[:4]:
        if y > y1 - 22:
            break
        col = colors.get(status, MUTED)
        c.circle((x0 + 27, y + 8), 4, col)
        t = title if len(title) <= 26 else title[:25] + "…"
        c.text((x0 + 40, y + 8), f"#{jid} {t}", 12, TEXT, "lm")
        y += 24


# ---------------------------------------------------------------- live charts (dashboard, readable inline)
def live(health: Dict[str, Tuple[str, list]], host: list, now: float) -> bytes:
    """Charts only, with big type: Discord shows images at ~550 px, so everything here must survive scaling down."""
    W, H, P, G = 800, 500, 16, 14
    c = Canvas(W, H)
    t1, t0 = now, now - 86400
    big, mid, small = 19, 16, 14

    # response time
    y0, y1 = P, 282
    c.rect((P, y0, W - P, y1), CARD, 14)
    c.text((P + 18, y0 + 16), "RESPONSE TIME · 24H", mid, MUTED, "la", "bold")
    box = (P + 58, y0 + 56, W - P - 18, y1 - 38)
    allms = sorted(ms for _, (_, s_) in health.items() for t, ms in s_ if ms >= 0 and t >= t0)
    p95 = allms[int(len(allms) * 0.95)] if allms else 100
    vmax = int(max(100, -(-p95 * 1.3 // 100) * 100))
    for k in range(3):
        y = box[3] - k / 2 * (box[3] - box[1])
        c.line([(box[0], y), (box[2], y)], GRID, 1)
        c.text((box[0] - 10, y), f"{int(vmax * k / 2)}", small, FAINT, "rm")
    _hours(c, box[0], box[2], box[3] + 10, t0, t1, 6, small)
    lx = W - P - 18
    for n, (key, (name, s_)) in enumerate(health.items()):
        colr = LINE_COLORS[n % len(LINE_COLORS)]
        s_ = [r for r in s_ if r[0] >= t0]
        for t, ms in s_:
            if ms < 0:
                x = box[0] + (t - t0) / (t1 - t0) * (box[2] - box[0])
                c.rect((x - 2, box[1], x + 2, box[3]), _mix(RED, CARD, 0.6))
        for seg in _segments(_xy(smooth(s_, 600), t0, t1, box, vmax)):
            if n == 0 and len(seg) > 1:
                c.poly(seg + [(seg[-1][0], box[3]), (seg[0][0], box[3])], _mix(colr, CARD, 0.16))
            c.line(seg, colr, 3)
        ok = sorted(ms for _, ms in s_ if ms >= 0)
        txt = f"{name}  avg {int(sum(ok) / len(ok))} ms" if ok else f"{name}  no data yet"
        c.text((lx, y0 + 16), txt, mid, colr, "ra", "bold")
        lx -= c.width(txt, mid, "bold") + 24

    # availability
    y0, y1 = 282 + G, 282 + G + 82
    c.rect((P, y0, W - P, y1), CARD, 14)
    first = next(iter(health.values()), ("", []))
    s24 = [r for r in first[1] if r[0] >= t0]
    up = 100 * sum(1 for _, ms in s24 if ms >= 0) / len(s24) if s24 else None
    c.text((P + 18, y0 + 14), "AVAILABILITY · 24H", mid, MUTED, "la", "bold")
    if up is not None:
        c.text((W - P - 18, y0 + 12), f"{up:.2f} %", big, GREEN if up >= 99.9 else (YELLOW if up >= 99 else RED), "ra", "bold")
    n = 48
    bx0, bx1, by = P + 18, W - P - 18, y0 + 44
    bw = (bx1 - bx0) / n
    for i, b in enumerate(_blocks(s24, t0, t1, n)):
        colr = GRID if b is None else (GREEN if b >= 0.999 else (YELLOW if b >= 0.5 else RED))
        c.rect((bx0 + i * bw + 2, by, bx0 + (i + 1) * bw - 2, by + 24), colr, 4)

    # cpu / ram
    y0, y1 = 282 + 2 * G + 82, H - P
    c.rect((P, y0, W - P, y1), CARD, 14)
    c.text((P + 18, y0 + 14), "CPU / RAM · 24H", mid, MUTED, "la", "bold")
    hb = (P + 18, y0 + 44, W - P - 18, y1 - 14)
    c.line([(hb[0], hb[1]), (hb[2], hb[1])], GRID, 1)
    c.line([(hb[0], hb[3]), (hb[2], hb[3])], GRID, 1)
    hs = [r for r in host if r[0] >= t0]
    for idx, col in ((2, PURPLE), (1, BLUE)):
        for seg in _segments(_xy(smooth(hs, 600, idx), t0, t1, hb, 100)):
            c.line(seg, col, 2.6)
    last = hs[-1] if hs else [0, None, None]
    ram = f"RAM {last[2]:.0f} %" if last[2] is not None else "RAM –"
    c.text((W - P - 18, y0 + 14), ram, mid, PURPLE, "ra", "bold")
    c.text((W - P - 18 - c.width(ram, mid, "bold") - 20, y0 + 14), f"CPU {last[1]:.0f} %" if last[1] is not None else "CPU –",
           mid, BLUE, "ra", "bold")
    return c.png()


# ---------------------------------------------------------------- heatmap
def heatmap(weeks: Sequence[dict], title: str) -> bytes:
    """weeks = GitHub /stats/commit_activity: [{"week": unix, "days": [Sun..Sat], "total": n}, ...]."""
    cell, gap = 15, 4
    n = len(weeks) or 52
    W, H = 70 + n * (cell + gap) + 30, 70 + 7 * (cell + gap) + 46
    c = Canvas(W, H)
    c.rect((8, 8, W - 8, H - 8), CARD, 16)
    total = sum(w.get("total", 0) for w in weeks)
    _label(c, 30, 26, f"{title} · activity")
    c.text((W - 30, 24), f"{total} commits in the last year", 13, TEXT, "ra", "medium")
    mx = max([d for w in weeks for d in w.get("days", [])] + [1])
    levels = [GRID, _mix(ORANGE, CARD, 0.3), _mix(ORANGE, CARD, 0.55), _mix(ORANGE, CARD, 0.8), ORANGE]
    x0, y0 = 60, 64
    last_month = None
    for i, w in enumerate(weeks):
        x = x0 + i * (cell + gap)
        mon = datetime.fromtimestamp(w["week"], TZ)
        if mon.month != last_month and mon.day <= 7:
            c.text((x, y0 - 18), MONTHS[mon.month - 1], 11, FAINT)
            last_month = mon.month
        for d, v in enumerate(w.get("days", [0] * 7)):
            lvl = 0 if v == 0 else min(4, 1 + int(3 * v / mx))
            c.rect((x, y0 + d * (cell + gap), x + cell, y0 + d * (cell + gap) + cell), levels[lvl], 3)
    for d, name in ((1, "Mon"), (3, "Wed"), (5, "Fri")):
        c.text((x0 - 10, y0 + d * (cell + gap) + cell / 2), name, 11, FAINT, "rm")
    lx = W - 76 - 5 * (cell + gap)
    ly = H - 36
    c.text((lx - 8, ly + cell / 2), "less", 11, FAINT, "rm")
    for i, col in enumerate(levels):
        c.rect((lx + i * (cell + gap), ly, lx + i * (cell + gap) + cell, ly + cell), col, 3)
    c.text((lx + 5 * (cell + gap) + 4, ly + cell / 2), "more", 11, FAINT, "lm")
    return c.png()


# ---------------------------------------------------------------- live vs preview
def compare(live_png: Optional[bytes], preview_png: Optional[bytes], title: str, sub: str) -> Tuple[bytes, float]:
    """Live | Preview | changes (red) side by side. -> (png, share of changed pixels 0..1)."""
    from PIL import ImageChops, ImageFilter
    imgs = [Image.open(io.BytesIO(b)).convert("RGB") if b else None for b in (live_png, preview_png)]
    w = max((i.width for i in imgs if i), default=390)
    h = max((i.height for i in imgs if i), default=300)
    h = min(h, 2400)
    blank = Image.new("RGB", (w, h), CARD)
    a, b = [(i or blank).crop((0, 0, w, h)) if i else blank for i in imgs]
    diff = ImageChops.difference(a, b).convert("L").point(lambda v: 255 if v > 24 else 0)
    changed = sum(diff.histogram()[255:]) / max(1, w * h)
    mask = diff.filter(ImageFilter.MaxFilter(9))
    overlay = Image.blend(b, Image.new("RGB", (w, h), (0, 0, 0)), 0.55)
    overlay.paste(Image.new("RGB", (w, h), RED), (0, 0), mask)
    scale = min(1.0, 520 / w)
    tw, th = int(w * scale), int(h * scale)
    pad, head = 16, 64
    out = Image.new("RGB", (pad + 3 * (tw + pad), head + th + pad), BG)
    d = ImageDraw.Draw(out)
    f_title, f_sub, f_lbl = font(11, "bold"), font(8), font(8, "bold")
    d.text((pad, 14), title, font=f_title, fill=TEXT)
    d.text((pad, 38), sub, font=f_sub, fill=MUTED)
    for n, (label, img, colr) in enumerate((("LIVE", a, MUTED), ("PREVIEW", b, ORANGE), (f"CHANGED {changed * 100:.1f} %", overlay, RED))):
        x = pad + n * (tw + pad)
        out.paste(img.resize((tw, th), Image.LANCZOS), (x, head))
        d.text((x + tw, 40), label, font=f_lbl, fill=colr, anchor="ra")
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue(), changed


# ---------------------------------------------------------------- monthly report card
def monthly(data: dict) -> bytes:
    """data: month, projects [{name, emoji?, commits, deploys, uptime, incidents, errors, color?}], jobs, merged, cost,
    tasks, days [commits per day]."""
    W, H = 1200, 675
    c = Canvas(W, H)
    c.text((48, 44), "FORGE · MONTHLY REPORT", 13, ORANGE, weight="bold")
    c.text((48, 66), data["month"], 40, TEXT, weight="bold")
    tiles = [("Commits", str(sum(p["commits"] for p in data["projects"]))), ("Deploys", str(sum(p["deploys"] for p in data["projects"]))),
             ("Jobs", f"{data['jobs']} · {data['merged']} merged"), ("Tasks done", str(data["tasks"])),
             ("Claude", f"{ui.tok(data['cost'])} tokens")]
    tw = (W - 96 - 4 * 16) / 5
    for n, (label, value) in enumerate(tiles):
        x = 48 + n * (tw + 16)
        c.rect((x, 140, x + tw, 228), CARD, 14)
        c.text((x + 18, 158), label.upper(), 11, MUTED, weight="bold")
        c.text((x + 18, 182), value, 26 if len(value) < 9 else 20, TEXT, weight="bold")
    # commits per day
    days = data.get("days") or []
    c.rect((48, 248, W - 48, 420), CARD, 14)
    c.text((66, 266), "COMMITS PER DAY", 11, MUTED, weight="bold")
    if days:
        top = max(max(days), 1)
        bw = (W - 96 - 36 - (len(days) - 1) * 4) / len(days)
        for n, v in enumerate(days):
            x = 66 + n * (bw + 4)
            bh = 0 if not v else max(4, 108 * v / top)
            c.rect((x, 400 - 108, x + bw, 400), CARD2, 3)
            if bh:
                c.rect((x, 400 - bh, x + bw, 400), ORANGE, 3)
    # projects
    ps = data["projects"][:4]
    pw = (W - 96 - (len(ps) - 1) * 16) / max(1, len(ps))
    for n, p in enumerate(ps):
        x = 48 + n * (pw + 16)
        c.rect((x, 440, x + pw, 627), CARD, 14)
        c.text((x + 20, 458), p["name"], 18, TEXT, weight="bold")
        up = p.get("uptime")
        colr = GREEN if up is None or up >= 99.9 else (YELLOW if up >= 99 else RED)
        c.text((x + 20, 492), "—" if up is None else f"{up:.2f} %", 30, colr if up is not None else MUTED, weight="bold")
        c.text((x + 20, 534), "uptime" if up is not None else "no health check", 11, MUTED)
        rows = [f"{p['commits']} commits · {p['deploys']} deploys", f"{p['incidents']} incident{'' if p['incidents'] == 1 else 's'} · {p['errors']} new error{'' if p['errors'] == 1 else 's'}"]
        for k, row in enumerate(rows):
            c.text((x + 20, 562 + k * 22), row, 13, MUTED)
    c.text((W - 48, H - 22), datetime.now(TZ).strftime("made %d.%m.%Y"), 11, FAINT, "rs")
    return c.png()
