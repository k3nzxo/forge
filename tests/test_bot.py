"""Bot-Abläufe mit nachgebautem GitHub und Discord (ohne Netz)."""
import asyncio
import time

import discord

from forge import bot as fb
from forge.state import State

P = {"key": "juiced", "name": "JUICED", "repo": "k3nzxo/juiced", "branch": "main", "site": "https://juiced.team",
     "health": "https://juiced.team/api/health", "git_dir": "", "backups": ""}


def com(sha, msg="Änderung"):
    return {"sha": sha, "author": {"login": "k3nzxo"}, "commit": {"message": msg, "author": {"name": "k"}, "committer": {"date": "2026-12-15T10:00:00Z"}}}


class FakeGH:
    def __init__(self):
        self.cs, self.prs, self.iss, self.cmp = [], [], [], None

    async def commits(self, repo, branch, n=30):
        return self.cs[:n]

    async def pulls(self, repo):
        return self.prs

    async def issues(self, repo):
        return self.iss

    async def compare(self, repo, a, b):
        return self.cmp

    async def get(self, path, **kw):
        return {"commit": {"message": "Rollback"}}


def make(tmp_path):
    b = fb.Forge([P], State(str(tmp_path / "s.json")), "", "kenzxo.dev", None)
    b.gh = FakeGH()
    b.sent = []

    async def send(ch, content=None, embed=None):
        b.sent.append((ch, content, embed))
    b.send = send
    b.ch = {(cat, n): f"{cat}/{n}" for cat, chans in ((fb.OVERVIEW, fb.OVERVIEW_CHANNELS), ("JUICED", fb.PROJECT_CHANNELS)) for n, _ in chans}
    return b


def test_github_flow(tmp_path):
    b = make(tmp_path)
    b.gh.cs = [com("b" * 40), com("a" * 40)]
    b.gh.prs = [{"number": 1, "state": "open", "merged_at": None, "updated_at": "1", "title": "x", "html_url": "u", "user": {"login": "k"}}]
    asyncio.run(b.check_github(P))
    assert b.sent == []                                      # erster Lauf meldet nichts
    b.gh.cs = [com("d" * 40, "Neu 2\n\nText"), com("c" * 40, "Neu 1")] + b.gh.cs
    b.gh.prs[0].update(state="closed", merged_at="t", updated_at="2")
    asyncio.run(b.check_github(P))
    chans = [s[0] for s in b.sent]
    assert chans == ["JUICED/commits", "ÜBERSICHT/feed", "JUICED/github", "ÜBERSICHT/feed"]
    e = b.sent[0][2]
    assert e.title == "2 neue Commits auf main" and e.description.index("Neu 2") < e.description.index("Neu 1")
    assert "compare/bbbbbbbbbbbb...dddddddddddd" in e.url
    assert "Neu 2" in b.sent[1][1] and "PR #1 gemergt" in b.sent[2][2].title


def test_deploy_waits_for_site(tmp_path, monkeypatch):
    b = make(tmp_path)
    head = {"sha": "a" * 40}
    monkeypatch.setattr(fb.gitref, "head_sha", lambda d: head["sha"])
    up = {"ok": False}

    async def health(p):
        return up["ok"], 50, "" if up["ok"] else "HTTP 502"
    b.check_health = health
    asyncio.run(b.check_deploy(P))                           # erster Lauf: merken
    head["sha"] = "b" * 40
    b.gh.cmp = {"status": "ahead", "commits": [com("b" * 40, "Fix")]}
    asyncio.run(b.check_deploy(P))
    assert b.sent == []                                      # Seite baut noch
    up["ok"] = True
    asyncio.run(b.check_deploy(P))
    assert [s[0] for s in b.sent] == ["ÜBERSICHT/deploys", "ÜBERSICHT/feed"]
    assert b.sent[0][2].title == "JUICED ist live: bbbbbbb" and "Fix" in b.sent[1][1]
    hist = b.state.project("juiced")["deploys"]
    assert hist[0]["n"] == 1 and hist[0]["ok"]
    asyncio.run(b.check_deploy(P))
    assert len(b.sent) == 2                                  # gleicher Stand: nichts Neues


def test_only_on_own_server(tmp_path):
    b = make(tmp_path)

    class G:
        def __init__(self, name, gid):
            self.name, self.id = name, gid
    assert b.ours(G("kenzxo.dev", 1)) and b.ours(G("KENZXO.DEV ", 2))
    assert not b.ours(G("JUICED", 3)) and not b.ours(None)
    b.guild_id = 5
    assert b.ours(G("egal", 5)) and not b.ours(G("kenzxo.dev", 1))


def test_status_embed(tmp_path):
    b = make(tmp_path)
    st = b.state.project("juiced")
    st.update(deployed={"sha": "f" * 40, "at": time.time()}, deploys=[{"sha": "f" * 40, "msg": "Multi-POV", "n": 3, "at": 1}],
              prs={"1": "open", "2": "merged"}, issues={"3": "closed"})
    b.last_health["juiced"] = (True, 120, "", time.time())
    p = dict(P, git_dir=str(tmp_path), backups=str(tmp_path))
    e = b.status_embed(p)
    f = {x.name: x.value for x in e.fields}
    assert f["Seite"] == "🟢 läuft · 120 ms" and "Multi-POV" in f["Live"] and "1 offene PRs" in f["GitHub"]
    assert "keins gefunden" in f["Backup"] and "frei von" in f["Speicher Server"]
    assert len(e) < 6000


def test_commands_registered(tmp_path):
    b = make(tmp_path)
    b.add_commands()
    cmds = {c.name: c for c in b.tree.get_commands()}
    assert set(cmds) == {"status", "commits", "deploys"}
    assert [p.name for p in cmds["commits"].parameters] == ["projekt", "anzahl"]
