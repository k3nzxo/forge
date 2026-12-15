"""Finds errors in container logs: Python tracebacks, ERROR/CRITICAL lines and HTTP 5xx answers. No network, testable.

Every error gets a signature without numbers, ids and quoted values, so the same error seen 100 times is one entry."""
import hashlib
import re
from typing import List, Tuple

TS = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ")
ACCESS_5XX = re.compile(r'"(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) (\S+) HTTP/[\d.]+" (5\d\d)')
LEVEL = re.compile(r"(^|\s|\[)(ERROR|CRITICAL|FATAL)(\]|:|\s)")
EXC = re.compile(r"^([A-Za-z_][\w.]*(Error|Exception|Exit|Interrupt|Warning)|[A-Za-z_][\w.]*\.\w+Error)\b")
IGNORE = re.compile(r"rate limited|PrivilegedIntents|CancelledError|ConnectionResetError: \[Errno 104\]"
                    # Postgres stopping or starting (deploy, reboot): expected, outages come from the health check
                    r"|terminating connection due to administrator command|the database system is (shutting down|starting up)", re.I)
# 503 = deliberately unavailable (maintenance mode, a feature not configured); real outages come from the health check
SKIP_STATUS = {"503"}


def normalize(s: str) -> str:
    s = re.sub(r"0x[0-9a-f]+", "#", s, flags=re.I)
    s = re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27,}", "#", s, flags=re.I)
    s = re.sub(r"'[^']*'|\"[^\"]*\"", "'…'", s)
    s = re.sub(r"\d+", "N", s)
    return re.sub(r"\s+", " ", s).strip()[:200]


def sig_id(container: str, sig: str) -> str:
    return hashlib.sha1(f"{container}|{sig}".encode()).hexdigest()[:10]


def scan(text: str) -> List[Tuple[str, str, str]]:
    """-> [(signature, title, block)] in order of appearance."""
    lines = [TS.sub("", line.rstrip("\r")) for line in text.splitlines()]
    out: List[Tuple[str, str, str]] = []
    i, had_tb = 0, False
    while i < len(lines):
        line = lines[i]
        if '"http.log.access' in line:          # Caddy access log (JSON): counted as visits, errors come from the api
            i += 1
            continue
        if "Traceback (most recent call last):" in line:
            start = i
            j = i + 1
            exc = None
            while j < len(lines) and j - start < 200:
                cur = lines[j]
                stripped = cur.strip()
                if cur.startswith((" ", "\t")) or not stripped or stripped.startswith(("Traceback", "During handling", "The above exception")) \
                        or stripped.startswith(("+", "|")):
                    j += 1
                    continue
                if EXC.match(stripped):
                    exc = stripped
                    j += 1
                break
            block = lines[max(0, start - 1):j]
            title = exc or "Traceback"
            frames = [x.strip() for x in block if x.strip().startswith("File ")]
            where = frames[-1] if frames else ""
            if not IGNORE.search(title):
                out.append((normalize(f"{title.split(':')[0]} {where}"), title[:200], "\n".join(block[-30:])))
                had_tb = True
            i = j
            continue
        m = ACCESS_5XX.search(line)
        if m and not had_tb and m.group(3) not in SKIP_STATUS:
            path = re.sub(r"\?.*$", "", m.group(2))
            out.append((normalize(f"HTTP {m.group(3)} {m.group(1)} {path}"), f"HTTP {m.group(3)} on {m.group(1)} {path}"[:200], line))
        elif not m and LEVEL.search(line) and not IGNORE.search(line) and "Traceback" not in line:
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            if "Traceback (most recent call last):" in nxt:
                i += 1
                continue
            out.append((normalize(line), line.strip()[:200], line))
        i += 1
    return out
