"""Werte des Servers aus /proc. Im Container zeigt /proc die Werte des ganzen Servers (CPU, RAM, Laufzeit)."""
import os
from typing import Optional, Tuple


def _read(path: str) -> str:
    with open(path, encoding="ascii") as f:
        return f.read()


class Host:
    def __init__(self, proc: str = "/proc"):
        self.proc = proc
        self._cpu: Optional[Tuple[int, int]] = None

    def cpu(self) -> Optional[float]:
        """CPU-Auslastung in % seit dem letzten Aufruf (erster Aufruf: None)."""
        try:
            nums = [int(x) for x in _read(os.path.join(self.proc, "stat")).splitlines()[0].split()[1:9]]
        except (OSError, ValueError, IndexError):
            return None
        total, idle = sum(nums), nums[3] + nums[4]
        prev, self._cpu = self._cpu, (total, idle)
        if prev is None or total <= prev[0]:
            return None
        return max(0.0, min(100.0, 100 * (1 - (idle - prev[1]) / (total - prev[0]))))

    def mem(self) -> Optional[Tuple[int, int]]:
        """(belegt, gesamt) in Bytes."""
        try:
            info = {}
            for line in _read(os.path.join(self.proc, "meminfo")).splitlines():
                k, v = line.split(":", 1)
                info[k] = int(v.split()[0]) * 1024
            return info["MemTotal"] - info["MemAvailable"], info["MemTotal"]
        except (OSError, ValueError, KeyError):
            return None

    def load(self) -> Optional[Tuple[float, float, float]]:
        try:
            a, b, c = _read(os.path.join(self.proc, "loadavg")).split()[:3]
            return float(a), float(b), float(c)
        except (OSError, ValueError):
            return None

    def uptime(self) -> Optional[float]:
        try:
            return float(_read(os.path.join(self.proc, "uptime")).split()[0])
        except (OSError, ValueError, IndexError):
            return None

    def cores(self) -> int:
        return os.cpu_count() or 1
