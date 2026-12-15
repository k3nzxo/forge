"""Bot-Abläufe mit nachgebautem GitHub und Discord (ohne Netz)."""
import asyncio
import time

import discord

from forge import bot as fb
from forge import docker
from forge.history import History
from forge.state import State

P = {"key": "juiced", "name": "JUICED", "repo": "k3nzxo/juiced", "branch": "main", "site": "https://juiced.team",
     "health": "https://juiced.team/api/health", "git_dir": "", "backups": "", "compose": "juiced"}
F = {"key": "forge", "name": "FORGE", "repo": "k3nzxo/forge", "branch": "main", "git_dir": "", "compose": "forge", "self": True}


def com(sha, msg="Änderung"):
    return {"sha": sha, "author": {"login": "k3nzxo"},
            "commit": {"message": msg, "author": {"name": "k"}, "committer": {"date": "2026-12-15T10:00:00Z"}}}


class FakeGH:
    def __init__(self):
        self.cs, self.prs, self.iss, self.cmp = [], [], [], None

    async def commits(self, repo, branch, n=30, since=None):
        return self.cs[:n]

    async def commit(self, repo, sha):
        return {"stats": {"additions": 3, "deletions": 1}, "commit": {"message": "Rollback"}}

    async def pulls(self, repo):
        return self.prs

    async def issues(self, repo):
        return self.iss

    async def compare(self, repo, a, b):
        return self.cmp


class Msg:
    _n = 100

    def __init__(self, **kw):
        Msg._n += 1
        self.id, self.kw, self.edits = Msg._n, kw, []


def make(tmp_path, projects=(P,)):
    b = fb.Forge(list(projects), State(str(tmp_path / "s.json")), History(str(tmp_path / "h.json")), "", "kenzxo.dev", None)
    b.gh = FakeGH()
    b.sent, b.edited = [], []

    async def send(ch, content=None, embed=None, view=None, file=None):
        m = Msg(content=content, embed=embed, view=view)
        b.sent.append((ch, content, embed))
        return m

    async def edit(ch, mid, **kw):
        if not mid:
            return None
        b.edited.append((ch, mid, kw))
        return True
    b.send, b.edit = send, edit
    for cat, chans in b.layout():
        for n, _ in chans:
            b.ch[(cat, n)] = f"{cat}/{n}"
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
    assert [s[0] for s in b.sent] == ["JUICED/commits", "ÜBERSICHT/feed", "JUICED/github", "ÜBERSICHT/feed"]
    e = b.sent[0][2]
    assert e.title == "2 neue Commits auf main" and e.description.index("Neu 2") < e.description.index("Neu 1")
    assert "`+3 −1`" in e.description and e.fields[0].value == "`+6 −2`"
    assert "compare/bbbbbbbbbbbb...dddddddddddd" in e.url
    assert "PR #1 gemergt" in b.sent[2][2].title


def test_deploy_is_live(tmp_path, monkeypatch):
    b = make(tmp_path)
    head = {"sha": "a" * 40}
    monkeypatch.setattr(fb.gitref, "head_sha", lambda d: head["sha"])
    up = {"ok": True}

    async def health(p):
        return up["ok"], 50, "" if up["ok"] else "HTTP 502"
    b.check_health = health
    asyncio.run(b.check_deploy(P))                           # erster Lauf: merken
    head["sha"] = "b" * 40
    b.gh.cmp = {"status": "ahead", "commits": [com("b" * 40, "Fix")]}
    t0 = time.time()
    b.containers = [{"project": "juiced", "service": "api", "state": "running", "health": "", "status": "Up 2 weeks", "created": int(t0 - 9999)}]
    asyncio.run(b.check_deploy(P))
    assert [s[0] for s in b.sent] == ["ÜBERSICHT/deploys", "ÜBERSICHT/feed"]
    assert b.sent[0][2].title == "🔨 JUICED wird deployed …" and "juiced" in b.deploying
    asyncio.run(b.check_deploy(P))                           # alter Container läuft noch: weiter warten
    assert len(b.sent) == 2 and not b.edited
    b.containers[0]["created"] = int(time.time()) + 1        # neu gebaut
    asyncio.run(b.check_deploy(P))
    ch, mid, kw = b.edited[-1]
    assert ch == "ÜBERSICHT/deploys" and kw["embed"].title == "🚀 JUICED ist live"
    assert "Fix" in b.sent[-1][1] and "juiced" not in b.deploying
    hist = b.state.project("juiced")["deploys"]
    assert hist[0]["n"] == 1 and hist[0]["ok"]
    n = len(b.sent)
    asyncio.run(b.check_deploy(P))
    assert len(b.sent) == n                                  # gleicher Stand: nichts Neues


def test_forge_self_deploy_reports_at_once(tmp_path, monkeypatch):
    b = make(tmp_path, (F,))
    head = {"sha": "a" * 40}
    monkeypatch.setattr(fb.gitref, "head_sha", lambda d: head["sha"])
    asyncio.run(b.check_deploy(F))
    head["sha"] = "c" * 40
    b.gh.cmp = {"status": "ahead", "commits": [com("c" * 40, "Neuer Bot")]}
    asyncio.run(b.check_deploy(F))
    assert b.sent[0][2].title == "🚀 FORGE ist live" and "Neuer Bot" in b.sent[1][1]


def test_incident_is_live(tmp_path):
    b = make(tmp_path)
    seq = iter([False] * 4 + [True])

    async def health(p):
        ok = next(seq)
        return ok, 40, "" if ok else "HTTP 502"
    b.check_health = health
    t = 1000.0
    for k in range(5):
        asyncio.run(b.watch_site(P, t + 60 * k))
    titles = [s[2].title if s[2] else s[1] for s in b.sent]
    assert titles[0] == "🔴 juiced.team antwortet nicht"
    assert b.edited[0][2]["embed"].title == "🔴 juiced.team antwortet nicht"      # zählt live mit
    assert b.edited[-1][2]["embed"].title == "✅ juiced.team ist wieder erreichbar"
    assert b.state.project("juiced")["incidents"][0]["took"] == 240
    assert "incident" not in b.state.project("juiced")


def test_container_alerts(tmp_path):
    b = make(tmp_path)
    c = {"project": "juiced", "service": "api", "state": "exited", "health": "", "status": "Exited (1)", "created": 0}
    b.containers = [c]
    asyncio.run(b.watch_containers())
    assert b.sent == []                                      # erst beim zweiten Mal
    asyncio.run(b.watch_containers())
    assert b.sent[0][2].title == "🔴 Container juiced/api läuft nicht sauber"
    asyncio.run(b.watch_containers())
    assert len([s for s in b.sent if s[2]]) == 1
    c.update(state="running", status="Up 3 seconds")
    asyncio.run(b.watch_containers())
    assert b.sent[-2][2].title == "✅ Container juiced/api läuft wieder"


def test_only_on_own_server(tmp_path):
    b = make(tmp_path)

    class G:
        def __init__(self, name, gid):
            self.name, self.id = name, gid
    assert b.ours(G("kenzxo.dev", 1)) and b.ours(G("KENZXO.DEV ", 2))
    assert not b.ours(G("JUICED", 3)) and not b.ours(None)
    b.guild_id = 5
    assert b.ours(G("egal", 5)) and not b.ours(G("kenzxo.dev", 1))


def test_dashboard_and_status(tmp_path):
    b = make(tmp_path, (P, F))
    now = time.time()
    st = b.state.project("juiced")
    st.update(deployed={"sha": "f" * 40, "at": now}, deploys=[{"sha": "f" * 40, "msg": "Multi-POV", "n": 3, "at": now, "took": 74}],
              prs={"1": "open", "2": "merged"}, issues={"3": "closed"}, activity={"week": 18, "today": 3},
              heat=[{"week": int(now - 86400 * 7 * (52 - i)), "days": [i % 3] * 7, "total": 7 * (i % 3)} for i in range(52)])
    for k in range(120):
        b.history.add_health("juiced", now - 7200 + 60 * k, 100 + k % 7 if k != 50 else None)
        b.history.add_host(now - 7200 + 60 * k, 5.0, 50.0)
    b.last_health["juiced"] = (True, 98, "", now)
    b.host_now = {"cpu": 12.0, "mem": (2e9, 4e9), "load": (0.1, 0.1, 0.1), "uptime": 3600 * 30}
    b.containers = docker.parse([{"Names": ["/juiced-api-1"], "State": "running", "Status": "Up 5 weeks (healthy)",
                                  "Labels": {"com.docker.compose.project": "juiced", "com.docker.compose.service": "api"}, "Created": 1}])
    e = b.dashboard_embed()
    f = {x.name: x.value for x in e.fields}
    assert e.description.startswith("🟢 **Alles läuft**")
    assert "🟢 **98 ms**" in f["🌐 juiced.team"] and "24 h 99.17 %" in f["🌐 juiced.team"] and "heute 3 · 7 T 18" in f["🌐 juiced.team"]
    assert "⚒️ Forge" in f and "CPU `▰▱▱▱▱▱▱▱▱▱` 12 %" in f["🖥️ Server"] and "🟢 **juiced** 1/1" in f["📦 Container"]
    assert len(e) < 6000
    png = b.dashboard_png()
    assert png[:4] == b"\x89PNG"
    pe = b.project_embed(P)
    pf = {x.name: x.value for x in pe.fields}
    assert "Multi-POV" in pf["🚀 Letzte Deploys"] and "1:14 min" in pf["🚀 Letzte Deploys"]
    assert "api · 5 weeks" in pf["📦 Container"] and "1 offener PR" in pf["🐙 GitHub"]
    b.state.project("juiced")["incident"] = {"since": now, "msg": 1}
    assert b.dashboard_embed().description.startswith("🔴 **1 Problem**")


def test_commands_registered(tmp_path):
    b = make(tmp_path, (P, F))
    from forge.commands import add_commands
    add_commands(b)
    cmds = {c.name: c for c in b.tree.get_commands()}
    assert set(cmds) == {"status", "commits", "deploys", "deploy", "auftrag", "frage", "review", "werkstatt", "weiter", "hilfe"}
    assert [p.name for p in cmds["auftrag"].parameters] == ["beschreibung", "projekt"]


def test_docker_parse():
    cs = docker.parse([{"Names": ["/x"], "State": "running", "Status": "Up 1 hour (unhealthy)", "Labels": {}, "Created": 5}])
    assert cs[0]["health"] == "unhealthy" and docker.bad(cs[0]) and docker.icon(cs[0]) == "🔴"
    assert docker.uptime_text("Up 5 weeks (healthy)") == "5 weeks" and docker.started_after(cs, "", 4)
    assert isinstance(discord.Embed(), discord.Embed)
