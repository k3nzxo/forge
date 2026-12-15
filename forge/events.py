"""Reine Logik: aus dem, was GitHub und der Server gerade melden, werden Ereignisse. Ohne Netz, damit testbar."""
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

FORCE_PUSH_SHOW = 5


def new_commits(commits: List[dict], last_sha: Optional[str]) -> Tuple[List[dict], bool]:
    """commits = neueste zuerst (wie von GitHub). -> (neue Commits, älteste zuerst; True = Verlauf umgeschrieben)."""
    if not commits or last_sha is None or commits[0]["sha"] == last_sha:
        return [], False
    shas = [c["sha"] for c in commits]
    if last_sha in shas:
        return list(reversed(commits[:shas.index(last_sha)])), False
    return list(reversed(commits[:FORCE_PUSH_SHOW])), True


def pr_state(pr: dict) -> str:
    if pr.get("merged_at"):
        return "merged"
    return pr.get("state", "open")


def item_changes(prev: Optional[Dict[str, str]], items: List[dict], state_of) -> Tuple[List[Tuple[str, dict]], Dict[str, str]]:
    """PRs oder Issues vergleichen. prev = None beim ersten Lauf: nur merken, nichts melden.

    -> ([(Art, Eintrag)], neuer Stand). Art: opened, closed, merged, reopened."""
    now = dict(prev or {})
    out = []
    for it in sorted(items, key=lambda x: x.get("updated_at") or ""):
        key, st = str(it["number"]), state_of(it)
        old = now.get(key)
        now[key] = st
        if prev is None or old == st:
            continue
        if old is None:
            out.append(("opened" if st == "open" else st, it))
        elif st == "open":
            out.append(("reopened", it))
        else:
            out.append((st, it))
    return out, now


@dataclass
class Health:
    """Seite erreichbar? Erst nach mehreren Fehlschlägen in Folge melden: ein Deploy dauert auch mal 30 s."""
    fails_needed: int = 3
    fails: int = 0
    down_since: Optional[float] = None
    first_fail: Optional[float] = None
    last_error: str = ""
    last_outage: float = 0.0     # wie lange die Seite zuletzt weg war (s)

    def update(self, ok: bool, now: float, error: str = "") -> Optional[str]:
        if ok:
            self.fails, self.first_fail = 0, None
            if self.down_since is not None:
                self.last_outage = now - self.down_since
                self.down_since = None
                return "up"
            return None
        self.fails += 1
        self.last_error = error
        if self.first_fail is None:
            self.first_fail = now
        if self.fails == self.fails_needed and self.down_since is None:
            self.down_since = self.first_fail
            return "down"
        return None
