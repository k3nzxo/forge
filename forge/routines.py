"""Routines: jobs that run on a schedule. Schedules in plain words: "daily 06:00", "mon 09:00", "monthly 1 09:00"."""
import re
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Berlin")
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
TEMPLATES = {
    "deps": ("📦", "Dependency updates", "job", "mon 06:00",
             "Update the dependencies of this project to their latest compatible versions (minor and patch; major only if "
             "nothing breaks). Run the tests and the build. If everything passes, commit. If nothing needs an update, change "
             "nothing and say so."),
    "security": ("🔒", "Security review", "ask", "monthly 1 07:00",
                 "Do a security review of this project: authentication, permissions, input validation, injection, secrets in the "
                 "code, unsafe defaults, outdated packages with known issues. List concrete findings by severity with file:line "
                 "and a suggested fix. Change nothing."),
    "health": ("🧹", "Code health", "ask", "fri 07:00",
               "Look for the most valuable cleanups in this project: dead code, duplicated logic, slow queries, missing tests for "
               "important paths, confusing names. Give the top 5 with file:line and why. Change nothing."),
}


def parse(text: str) -> Optional[dict]:
    t = " ".join(text.lower().replace(",", " ").split())
    m = re.fullmatch(r"(daily|every day|\w{3})\w*\s+(\d{1,2})(?::(\d\d))?", t)
    if m:
        what, h, mi = m.group(1), int(m.group(2)), int(m.group(3) or 0)
        if h > 23 or mi > 59:
            return None
        if what in ("daily", "every day", "eve"):
            return {"every": "daily", "hour": h, "minute": mi}
        if what in DAYS:
            return {"every": "weekly", "day": DAYS.index(what), "hour": h, "minute": mi}
        return None
    m = re.fullmatch(r"monthly\s+(\d{1,2})(?:st|nd|rd|th)?\s+(\d{1,2})(?::(\d\d))?", t)
    if m:
        d, h, mi = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
        if 1 <= d <= 28 and h <= 23 and mi <= 59:
            return {"every": "monthly", "day": d, "hour": h, "minute": mi}
    return None


def describe(s: dict) -> str:
    at = f"{s['hour']:02d}:{s['minute']:02d}"
    if s["every"] == "daily":
        return f"daily {at}"
    if s["every"] == "weekly":
        return f"{DAYS[s['day']]} {at}"
    return f"monthly {s['day']} {at}"


def next_run(s: dict, after: float) -> float:
    now = datetime.fromtimestamp(after, TZ)
    t = now.replace(hour=s["hour"], minute=s["minute"], second=0, microsecond=0)
    if s["every"] == "daily":
        if t <= now:
            t += timedelta(days=1)
    elif s["every"] == "weekly":
        t += timedelta(days=(s["day"] - t.weekday()) % 7)
        if t <= now:
            t += timedelta(days=7)
    else:
        t = t.replace(day=s["day"])
        if t <= now:
            t = (t.replace(day=1) + timedelta(days=32)).replace(day=s["day"])
    return t.timestamp()
