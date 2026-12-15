"""Verlauf der letzten 7 Tage: Antwortzeiten je Projekt und CPU/RAM des Servers (eine Messung pro Minute)."""
import json
import os
from typing import Dict, List, Optional

KEEP = 7 * 86400


class History:
    def __init__(self, path: str):
        self.path = path
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        self.health: Dict[str, List[list]] = d.get("health", {})   # [Zeit, ms] (ms = -1: nicht erreichbar)
        self.host: List[list] = d.get("host", [])                  # [Zeit, CPU %, RAM %]

    def add_health(self, key: str, t: float, ms: Optional[int]):
        self.health.setdefault(key, []).append([int(t), -1 if ms is None else int(ms)])

    def add_host(self, t: float, cpu: Optional[float], mem: Optional[float]):
        self.host.append([int(t), None if cpu is None else round(cpu, 1), None if mem is None else round(mem, 1)])

    def prune(self, now: float):
        cut = now - KEEP
        for k, v in self.health.items():
            self.health[k] = [x for x in v if x[0] >= cut]
        self.host = [x for x in self.host if x[0] >= cut]

    def since(self, key: str, t: float) -> List[list]:
        return [x for x in self.health.get(key, []) if x[0] >= t]

    def uptime(self, key: str, t: float) -> Optional[float]:
        xs = self.since(key, t)
        return None if not xs else 100 * sum(x[1] >= 0 for x in xs) / len(xs)

    def avg_ms(self, key: str, t: float) -> Optional[float]:
        xs = [x[1] for x in self.since(key, t) if x[1] >= 0]
        return sum(xs) / len(xs) if xs else None

    def save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"health": self.health, "host": self.host}, f, separators=(",", ":"))
        os.replace(tmp, self.path)
