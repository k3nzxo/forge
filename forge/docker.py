"""Container status and logs through the Docker socket proxy (read only)."""
import re
from typing import Dict, List, Optional

import aiohttp


def parse(raw: List[dict]) -> List[dict]:
    out = []
    for c in raw:
        labels = c.get("Labels") or {}
        status = c.get("Status") or ""
        m = re.search(r"\((healthy|unhealthy|health: starting)\)", status)
        out.append({
            "name": (c.get("Names") or ["?"])[0].lstrip("/"),
            "service": labels.get("com.docker.compose.service") or (c.get("Names") or ["?"])[0].lstrip("/"),
            "project": labels.get("com.docker.compose.project") or "",
            "state": c.get("State") or "",
            "health": m.group(1) if m else "",
            "status": status,
            "created": int(c.get("Created") or 0),
        })
    return sorted(out, key=lambda x: (x["project"], x["service"]))


def fresh(c: dict) -> bool:
    """Started in the last ~2 minutes: its first lines (and the shutdown lines before) are start-up noise."""
    return bool(re.match(r"Up (Less than a second|\d+ seconds?|About a minute|[12] minutes?)\b", c.get("status") or ""))


def bad(c: dict) -> bool:
    return c["state"] != "running" or c["health"] == "unhealthy"


def icon(c: dict) -> str:
    if c["state"] != "running":
        return "🔴"
    return {"unhealthy": "🔴", "health: starting": "🟡"}.get(c["health"], "🟢")


def group(cs: List[dict]) -> Dict[str, List[dict]]:
    g: Dict[str, List[dict]] = {}
    for c in cs:
        g.setdefault(c["project"] or "no project", []).append(c)
    return g


async def containers(session: aiohttp.ClientSession, base: str) -> Optional[List[dict]]:
    if not base:
        return None
    try:
        async with session.get(f"{base.rstrip('/')}/containers/json", params={"all": "1"},
                               timeout=aiohttp.ClientTimeout(total=8)) as r:
            if r.status != 200:
                return None
            return parse(await r.json())
    except Exception:
        return None


def uptime_text(status: str) -> str:
    """'Up 5 weeks (healthy)' -> '5 weeks'"""
    m = re.match(r"Up (.+?)(?: \(|$)", status)
    return m.group(1) if m else status


def started_after(cs: List[dict], project: str, t: float) -> bool:
    return any(c["project"] == project and c["created"] >= t for c in cs)




def demux(raw: bytes) -> str:
    """Docker log stream without TTY: 8-byte header per frame (stream, 0, 0, 0, size). With TTY: plain text."""
    if len(raw) >= 8 and raw[0] in (0, 1, 2) and raw[1:4] == b"\0\0\0":
        out, i = [], 0
        while i + 8 <= len(raw):
            size = int.from_bytes(raw[i + 4:i + 8], "big")
            out.append(raw[i + 8:i + 8 + size])
            i += 8 + size
        raw = b"".join(out)
    return raw.decode("utf-8", "replace")


async def logs(session: aiohttp.ClientSession, base: str, name: str, tail: int = 40, since: Optional[float] = None,
               until: Optional[float] = None) -> Optional[str]:
    """since/until are unix times with fractions; Docker includes lines at both ends."""
    if not base or not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$", name):
        return None
    try:
        async with session.get(f"{base.rstrip('/')}/containers/{name}/logs",
                               params={"stdout": "1", "stderr": "1", "tail": str(tail), **({"since": f"{since:.9f}"} if since else {}),
                                       **({"until": f"{until:.9f}"} if until else {})},
                               timeout=aiohttp.ClientTimeout(total=10)) as r:
            if r.status != 200:
                return None
            return demux(await r.read())
    except Exception:
        return None


async def inspect(session: aiohttp.ClientSession, base: str, name: str) -> Optional[dict]:
    if not base or not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$", name):
        return None
    try:
        async with session.get(f"{base.rstrip('/')}/containers/{name}/json", timeout=aiohttp.ClientTimeout(total=10)) as r:
            return await r.json() if r.status == 200 else None
    except Exception:
        return None
