"""Server-Werte, die Forge selbst lesen kann: Speicherplatz und Alter des letzten Backups."""
import os
import shutil
import time
from typing import Optional, Tuple


def disk(path: str) -> Optional[Tuple[int, int]]:
    """(frei, gesamt) in Bytes oder None."""
    try:
        u = shutil.disk_usage(path)
        return u.free, u.total
    except OSError:
        return None


def newest_backup(path: str) -> Optional[Tuple[str, float]]:
    """(Dateiname, Zeitpunkt) des neuesten Backups oder None."""
    try:
        files = [e for e in os.scandir(path) if e.is_file() and not e.name.startswith(".")]
    except OSError:
        return None
    if not files:
        return None
    f = max(files, key=lambda e: e.stat().st_mtime)
    return f.name, f.stat().st_mtime


def backup_age_h(path: str, now: Optional[float] = None) -> Optional[float]:
    b = newest_backup(path)
    return None if b is None else ((now or time.time()) - b[1]) / 3600


def gb(n: float) -> str:
    return f"{n / 1e9:.0f} GB" if n >= 10e9 else f"{n / 1e9:.1f} GB"
