"""Container-Status über den Docker-Socket-Proxy (nur lesen, nur Container-Liste)."""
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


def bad(c: dict) -> bool:
    return c["state"] != "running" or c["health"] == "unhealthy"


def icon(c: dict) -> str:
    if c["state"] != "running":
        return "🔴"
    return {"unhealthy": "🔴", "health: starting": "🟡"}.get(c["health"], "🟢")


def group(cs: List[dict]) -> Dict[str, List[dict]]:
    g: Dict[str, List[dict]] = {}
    for c in cs:
        g.setdefault(c["project"] or "ohne Projekt", []).append(c)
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


