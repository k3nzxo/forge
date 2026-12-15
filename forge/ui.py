"""Kleine Bausteine für Nachrichten."""
from typing import List, Optional

ORANGE, RED, GREEN, GREY, PURPLE, BLUE, YELLOW = 0xF26B1F, 0xE5484D, 0x30A46C, 0x80838D, 0x8E4EC6, 0x5896FF, 0xF5B428


def first_line(msg: Optional[str], n: int = 90) -> str:
    s = (msg or "").strip()
    s = s.splitlines()[0] if s else ""
    return s if len(s) <= n else s[:n - 1] + "…"


def ts(t: float, style: str = "R") -> str:
    return f"<t:{int(t)}:{style}>"


def commit_link(repo: str, sha: str) -> str:
    return f"[`{sha[:7]}`](https://github.com/{repo}/commit/{sha})"


def author(c: dict) -> str:
    return (c.get("author") or {}).get("login") or c["commit"]["author"]["name"]


def lines_capped(lines: List[str], limit: int = 3800) -> str:
    out, size = [], 0
    for i, line in enumerate(lines):
        if size + len(line) + 1 > limit:
            out.append(f"… und {len(lines) - i} weitere")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


def dur(sec: float) -> str:
    sec = int(max(0, sec))
    if sec < 60:
        return f"{sec} s"
    if sec < 3600:
        return f"{sec // 60}:{sec % 60:02d} min"
    if sec < 86400:
        return f"{sec // 3600} h {sec % 3600 // 60:02d} min"
    return f"{sec // 86400} T {sec % 86400 // 3600} h"


def gb(n: float) -> str:
    return f"{n / 1e9:.0f} GB" if n >= 10e9 else f"{n / 1e9:.1f} GB"


def bar(frac: Optional[float], n: int = 10) -> str:
    if frac is None:
        return "▱" * n
    k = max(0, min(n, round(frac * n)))
    return "▰" * k + "▱" * (n - k)


def plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"
