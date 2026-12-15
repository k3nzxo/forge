"""Diagramme als PNG (Pillow), im Discord-Dunkel-Look."""
import io
import os
from functools import lru_cache
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

TZ = ZoneInfo("Europe/Berlin")
BG, CARD, GRID, TEXT, MUTED = (17, 18, 20), (30, 31, 34), (48, 50, 55), (235, 236, 240), (148, 152, 160)
ORANGE, GREEN, RED, YELLOW, BLUE, PURPLE = (242, 107, 31), (48, 164, 108), (229, 72, 77), (245, 180, 40), (88, 150, 255), (160, 110, 230)
LINE_COLORS = [ORANGE, BLUE, PURPLE, GREEN]
S = 2  # alles doppelt so groß zeichnen und am Ende verkleinern: glatte Linien


FONTS = {
    False: [os.environ.get("FORGE_FONT", ""), "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "C:/Windows/Fonts/segoeui.ttf"],
    True: [os.environ.get("FORGE_FONT_BOLD", ""), "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "C:/Windows/Fonts/segoeuib.ttf"],
}
MONTHS = ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"]


@lru_cache(maxsize=32)
def font(size: int, bold: bool = False):
    for path in FONTS[bold]:
        if path and os.path.exists(path):
            return ImageFont.truetype(path, size * S)
    return ImageFont.load_default(size=size * S)


class Canvas:
    def __init__(self, w: int, h: int):
        self.w, self.h = w, h
        self.img = Image.new("RGB", (w * S, h * S), BG)
        self.d = ImageDraw.Draw(self.img)

    def rect(self, box, fill, r: int = 0):
        x0, y0, x1, y1 = (v * S for v in box)
        if r:
            self.d.rounded_rectangle((x0, y0, x1, y1), radius=r * S, fill=fill)
        else:
            self.d.rectangle((x0, y0, x1, y1), fill=fill)

    def text(self, xy, s: str, size: int = 13, fill=TEXT, anchor: str = "la", bold: bool = False):
        self.d.text((xy[0] * S, xy[1] * S), s, font=font(size, bold), fill=fill, anchor=anchor)

    def line(self, pts, fill, width: int = 2):
        if len(pts) > 1:
            self.d.line([(x * S, y * S) for x, y in pts], fill=fill, width=width * S, joint="curve")

    def poly(self, pts, fill):
        if len(pts) > 2:
            self.d.polygon([(x * S, y * S) for x, y in pts], fill=fill)

    def png(self) -> bytes:
        out = io.BytesIO()
        self.img.resize((self.w, self.h), Image.LANCZOS).save(out, "PNG", optimize=True)
        return out.getvalue()


def _mix(c, bg=CARD, a: float = 0.25):
    return tuple(int(bg[i] + (c[i] - bg[i]) * a) for i in range(3))


def _hours(c: Canvas, x0, x1, y, t0, t1, every_h=3):
    start = datetime.fromtimestamp(t0, TZ).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    t = start
    while t.timestamp() < t1:
        if t.hour % every_h == 0:
            x = x0 + (t.timestamp() - t0) / (t1 - t0) * (x1 - x0)
            c.text((x, y), t.strftime("%H:%M"), 11, MUTED, "ma")
        t += timedelta(hours=1)


def smooth(series, step: int = 300, key: int = 1):
    """Mittel je Zeitfenster; ein Fenster mit Ausfall (-1) bleibt Lücke."""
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


def _series_xy(series, t0, t1, box, vmax, key=1):
    x0, y0, x1, y1 = box
    pts = []
    for row in series:
        v = row[key]
        if v is None or v < 0:
            pts.append(None)
            continue
        x = x0 + (row[0] - t0) / (t1 - t0) * (x1 - x0)
        y = y1 - min(v, vmax) / vmax * (y1 - y0)
        pts.append((x, y))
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
    """Anteil erreichbar je Zeitblock (None = keine Messung)."""
    size = (t1 - t0) / n
    ok, tot = [0] * n, [0] * n
    for t, ms in series:
        i = int((t - t0) / size)
        if 0 <= i < n:
            tot[i] += 1
            ok[i] += ms >= 0
    return [None if not tot[i] else ok[i] / tot[i] for i in range(n)]


def dashboard(health: Dict[str, Tuple[str, List[list]]], host: List[list], now: float, hours: int = 24) -> bytes:
    """health = {key: (Anzeigename, [[t, ms], ...])}, host = [[t, cpu, ram], ...]."""
    W, H = 1100, 520
    c = Canvas(W, H)
    t1, t0 = now, now - hours * 3600
    # --- Antwortzeit
    c.rect((16, 16, W - 16, 286), CARD, 14)
    c.text((36, 32), f"ANTWORTZEIT · {hours} H", 13, MUTED, "la", True)
    box = (56, 64, W - 40, 250)
    allms = sorted(ms for _, (_, s) in health.items() for t, ms in s if ms >= 0 and t >= t0)
    p95 = allms[int(len(allms) * 0.95)] if allms else 100
    vmax = max(100, int(p95 * 1.4 / 50 + 1) * 50)
    for i in range(5):
        y = box[3] - i / 4 * (box[3] - box[1])
        c.line([(box[0], y), (box[2], y)], GRID, 1)
        c.text((box[0] - 8, y), f"{int(vmax * i / 4)}", 11, MUTED, "rm")
    _hours(c, box[0], box[2], box[3] + 10, t0, t1)
    legend_x = W - 40
    for n, (key, (name, series)) in enumerate(health.items()):
        col = LINE_COLORS[n % len(LINE_COLORS)]
        s = [r for r in series if r[0] >= t0]
        for t, ms in s:                          # Ausfälle als rote Streifen
            if ms < 0:
                x = box[0] + (t - t0) / (t1 - t0) * (box[2] - box[0])
                c.rect((x - 1, box[1], x + 2, box[3]), _mix(RED, CARD, 0.7))
        pts = _series_xy(smooth(s), t0, t1, box, vmax)
        for seg in _segments(pts):
            if n == 0 and len(seg) > 1:
                c.poly(seg + [(seg[-1][0], box[3]), (seg[0][0], box[3])], _mix(col, CARD, 0.18))
            c.line(seg, col, 2)
        okms = [ms for _, ms in s if ms >= 0]
        label = f"{name}  Ø {int(sum(okms) / len(okms))} ms" if okms else f"{name}  –"
        c.text((legend_x, 32), label, 13, col, "ra")
        legend_x -= 220
    # --- Verfügbarkeit
    c.rect((16, 300, W - 16, 372), CARD, 14)
    first = next(iter(health.values()), ("", []))
    blocks = _blocks([r for r in first[1] if r[0] >= t0], t0, t1, 96)
    known = [b for b in blocks if b is not None]
    up = 100 * sum(1 for _, ms in first[1] if ms >= 0 and _ >= t0) / max(1, sum(1 for _, ms in first[1] if _ >= t0))
    c.text((36, 314), f"VERFÜGBARKEIT · {hours} H", 13, MUTED, "la", True)
    c.text((W - 36, 314), f"{up:.2f} %" if known else "–", 13, GREEN if up >= 99.9 else (YELLOW if up >= 99 else RED), "ra")
    bx0, bx1, by = 36, W - 36, 338
    bw = (bx1 - bx0) / 96
    for i, b in enumerate(blocks):
        col = GRID if b is None else (GREEN if b >= 0.999 else (YELLOW if b >= 0.5 else RED))
        c.rect((bx0 + i * bw + 1, by, bx0 + (i + 1) * bw - 1, by + 22), col, 2)
    # --- CPU / RAM
    c.rect((16, 386, W - 16, H - 16), CARD, 14)
    c.text((36, 400), "SERVER · CPU / RAM", 13, MUTED, "la", True)
    hb = (56, 426, W - 40, H - 50)
    for i in range(3):
        y = hb[3] - i / 2 * (hb[3] - hb[1])
        c.line([(hb[0], y), (hb[2], y)], GRID, 1)
        c.text((hb[0] - 8, y), f"{50 * i}%", 11, MUTED, "rm")
    hs = [r for r in host if r[0] >= t0]
    for idx, col, name in ((2, PURPLE, "RAM"), (1, BLUE, "CPU")):
        pts = _series_xy(smooth(hs, 300, idx), t0, t1, hb, 100)
        for seg in _segments(pts):
            c.line(seg, col, 2)
    last = hs[-1] if hs else [0, None, None]
    c.text((W - 36, 400), f"CPU {last[1] if last[1] is not None else '–'}%", 13, BLUE, "ra")
    c.text((W - 150, 400), f"RAM {last[2] if last[2] is not None else '–'}%", 13, PURPLE, "ra")
    _hours(c, hb[0], hb[2], hb[3] + 8, t0, t1)
    return c.png()


def heatmap(weeks: Sequence[dict], title: str) -> bytes:
    """weeks = GitHub /stats/commit_activity: [{"week": unix, "days": [So..Sa], "total": n}, ...] (52 Wochen)."""
    cell, gap = 15, 4
    n = len(weeks) or 52
    W, H = 60 + n * (cell + gap) + 30, 64 + 7 * (cell + gap) + 40
    c = Canvas(W, H)
    c.rect((8, 8, W - 8, H - 8), CARD, 14)
    total = sum(w.get("total", 0) for w in weeks)
    c.text((28, 22), title.upper(), 13, MUTED, "la", True)
    c.text((W - 28, 22), f"{total} Commits im letzten Jahr", 13, TEXT, "ra")
    mx = max([d for w in weeks for d in w.get("days", [])] + [1])
    levels = [GRID, _mix(ORANGE, CARD, 0.3), _mix(ORANGE, CARD, 0.55), _mix(ORANGE, CARD, 0.8), ORANGE]
    x0, y0 = 50, 56
    last_month = None
    for i, w in enumerate(weeks):
        x = x0 + i * (cell + gap)
        mon = datetime.fromtimestamp(w["week"], TZ)
        if mon.month != last_month and mon.day <= 7:
            c.text((x, y0 - 18), MONTHS[mon.month - 1], 11, MUTED)
            last_month = mon.month
        for d, v in enumerate(w.get("days", [0] * 7)):
            lvl = 0 if v == 0 else min(4, 1 + int(3 * v / mx))
            c.rect((x, y0 + d * (cell + gap), x + cell, y0 + d * (cell + gap) + cell), levels[lvl], 3)
    for d, name in ((1, "Mo"), (3, "Mi"), (5, "Fr")):
        c.text((x0 - 8, y0 + d * (cell + gap) + cell / 2), name, 11, MUTED, "rm")
    lx = W - 70 - 5 * (cell + gap)
    c.text((lx - 8, H - 30 + cell / 2), "weniger", 11, MUTED, "rm")
    for i, col in enumerate(levels):
        c.rect((lx + i * (cell + gap), H - 30, lx + i * (cell + gap) + cell, H - 30 + cell), col, 3)
    c.text((lx + 5 * (cell + gap) + 2, H - 30 + cell / 2), "mehr", 11, MUTED, "lm")
    return c.png()
