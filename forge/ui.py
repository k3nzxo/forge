"""Small building blocks for messages."""
from typing import List, Optional

ORANGE, RED, GREEN, GREY, PURPLE, BLUE, YELLOW = 0xF26B1F, 0xF05252, 0x34C778, 0x80838D, 0xAA78F0, 0x60A0FF, 0xF5B932
SEP = " · "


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
            out.append(f"… and {len(lines) - i} more")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


def dur(sec: float) -> str:
    sec = int(max(0, sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m {sec % 60:02d}s"
    if sec < 86400:
        return f"{sec // 3600}h {sec % 3600 // 60:02d}m"
    return f"{sec // 86400}d {sec % 86400 // 3600}h"


def gb(n: float) -> str:
    return f"{n / 1e9:.0f} GB" if n >= 10e9 else f"{n / 1e9:.1f} GB"


def bar(frac: Optional[float], n: int = 10) -> str:
    if frac is None:
        return "▱" * n
    k = max(0, min(n, round(frac * n)))
    return "▰" * k + "▱" * (n - k)


def tok(n: float) -> str:
    """Token count, short: 850, 12k, 1.4M."""
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    return f"{n / 1000:.0f}k" if n >= 10_000 else (f"{n / 1000:.1f}k" if n >= 1000 else str(n))


def plural(n: int, one: str, many: Optional[str] = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def code(lines: List[str], limit: int = 3900, lang: str = "") -> str:
    body = "\n".join(lines).replace("```", "ˋˋˋ")
    if len(body) > limit:
        body = "…" + body[-limit:]
    return f"```{lang}\n{body or ' '}\n```"
