"""Bot flows with a fake GitHub and Discord (no network)."""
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


def com(sha, msg="Change"):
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


class Ch(str):
    """Fake channel: compares like its name, has an id and a guild for links."""
    guild = type("G", (), {"id": 1})()

    @property
    def id(self):
        return abs(hash(str(self))) % 10**9


class Msg:
    _n = 100

    def __init__(self, **kw):
        Msg._n += 1
        self.id, self.kw, self.edits = Msg._n, kw, []


def make(tmp_path, projects=(P,)):
    b = fb.Forge(list(projects), State(str(tmp_path / "s.json")), History(str(tmp_path / "h.json")), "", "kenzxo.dev", None)
    b.gh = FakeGH()
    b.sent, b.edited = [], []

    async def send(ch, content=None, embed=None, view=None, file=None, ping=False):
        m = Msg(content=content, embed=embed, view=view)
        b.sent.append((ch, content, embed))
        return m

    async def edit(ch, mid, **kw):
        if not mid:
            return None
        b.edited.append((ch, mid, kw))
        return True
    b.send, b.edit = send, edit

    async def smoke(p):
        return True, "✅ 1/1 pages OK"
    b.smoke = smoke
    for cat, _, _, chans in b.layout():
        for n, *_ in chans:
            b.ch[(cat, n)] = Ch(f"{cat}/{n}")
    return b


def test_github_flow(tmp_path):
    b = make(tmp_path)
    b.gh.cs = [com("b" * 40), com("a" * 40)]
    b.gh.prs = [{"number": 1, "state": "open", "merged_at": None, "updated_at": "1", "title": "x", "html_url": "u", "user": {"login": "k"}}]
    asyncio.run(b.check_github(P))
    assert b.sent == []                                      # first run reports nothing
    b.gh.cs = [com("d" * 40, "New 2\n\nText"), com("c" * 40, "New 1")] + b.gh.cs
    b.gh.prs[0].update(state="closed", merged_at="t", updated_at="2")
    asyncio.run(b.check_github(P))
    assert [s[0] for s in b.sent] == ["juiced/commits", "hq/feed", "juiced/github", "hq/feed"]
    e = b.sent[0][2]
    assert e.title == "2 new commits on main" and e.description.index("New 2") < e.description.index("New 1")
    assert "`+3 −1`" in e.description and e.fields[0].value == "`+6 −2`"
    assert "compare/bbbbbbbbbbbb...dddddddddddd" in e.url
    assert "PR #1 merged" in b.sent[2][2].title


def test_deploy_is_live(tmp_path, monkeypatch):
    b = make(tmp_path)
    head = {"sha": "a" * 40}
    monkeypatch.setattr(fb.gitref, "head_sha", lambda d: head["sha"])

    async def health(p):
        return True, 50, ""
    b.check_health = health
    asyncio.run(b.check_deploy(P))                           # first run: remember
    head["sha"] = "b" * 40
    b.gh.cmp = {"status": "ahead", "commits": [com("b" * 40, "Fix")]}
    t0 = time.time()
    b.containers = [{"project": "juiced", "service": "api", "state": "running", "health": "", "status": "Up 2 weeks", "created": int(t0 - 9999)}]
    asyncio.run(b.check_deploy(P))
    assert [s[0] for s in b.sent] == ["hq/deploys", "hq/feed"]
    assert b.sent[0][2].title == "🔨 Deploying Juiced …" and "juiced" in b.deploying
    asyncio.run(b.check_deploy(P))                           # old container still running: keep waiting
    assert len(b.sent) == 2 and not b.edited
    b.containers[0]["created"] = int(time.time()) + 1        # rebuilt
    asyncio.run(b.check_deploy(P))
    ch, mid, kw = b.edited[-1]
    assert ch == "hq/deploys" and kw["embed"].title == "🚀 Juiced is live"
    assert "Fix" in b.sent[-1][1] and "juiced" not in b.deploying
    hist = b.state.project("juiced")["deploys"]
    assert hist[0]["n"] == 1 and hist[0]["ok"]
    n = len(b.sent)
    asyncio.run(b.check_deploy(P))
    assert len(b.sent) == n                                  # same version: nothing new


def test_forge_self_deploy_reports_at_once(tmp_path, monkeypatch):
    b = make(tmp_path, (F,))
    head = {"sha": "a" * 40}
    monkeypatch.setattr(fb.gitref, "head_sha", lambda d: head["sha"])
    asyncio.run(b.check_deploy(F))
    head["sha"] = "c" * 40
    b.gh.cmp = {"status": "ahead", "commits": [com("c" * 40, "New bot")]}
    asyncio.run(b.check_deploy(F))
    assert b.sent[0][2].title == "🚀 Forge is live" and "New bot" in b.sent[1][1]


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
    assert titles[0] == "🔴 juiced.team is down"
    assert b.edited[0][2]["embed"].title == "🔴 juiced.team is down"           # counts up live
    assert b.edited[-1][2]["embed"].title == "✅ juiced.team is back up"
    assert b.state.project("juiced")["incidents"][0]["took"] == 240
    assert "incident" not in b.state.project("juiced")


def test_container_alerts(tmp_path):
    b = make(tmp_path)
    c = {"project": "juiced", "service": "api", "state": "exited", "health": "", "status": "Exited (1)", "created": 0}
    b.containers = [c]
    asyncio.run(b.watch_containers())
    assert b.sent == []                                      # only the second time
    asyncio.run(b.watch_containers())
    assert b.sent[0][2].title == "🔴 Container juiced/api is not running cleanly"
    asyncio.run(b.watch_containers())
    assert len([s for s in b.sent if s[2]]) == 1
    c.update(state="running", status="Up 3 seconds")
    asyncio.run(b.watch_containers())
    assert b.sent[-2][2].title == "✅ Container juiced/api is running again"


def test_only_on_own_server(tmp_path):
    b = make(tmp_path)

    class G:
        def __init__(self, name, gid):
            self.name, self.id = name, gid
    assert b.ours(G("kenzxo.dev", 1)) and b.ours(G("KENZXO.DEV ", 2))
    assert not b.ours(G("JUICED", 3)) and not b.ours(None)
    b.guild_id = 5
    assert b.ours(G("whatever", 5)) and not b.ours(G("kenzxo.dev", 1))


def filled(tmp_path):
    PJ = dict(P, title="juiced.team", emoji="🧃")
    FJ = dict(F, title="Forge", emoji="⚒️")
    b = make(tmp_path, (PJ, FJ))
    now = time.time()
    st = b.state.project("juiced")
    st.update(deployed={"sha": "f" * 40, "at": now - 7200}, deploys=[{"sha": "f" * 40, "msg": "Multi-POV", "n": 3, "at": now, "took": 74}],
              prs={"1": "open", "2": "merged"}, issues={"3": "closed"}, activity={"week": 18, "today": 3},
              heat=[{"week": int(now - 86400 * 7 * (52 - i)), "days": [i % 3] * 7, "total": 7 * (i % 3)} for i in range(52)])
    b.state.project("forge").update(deployed={"sha": "4" * 40, "at": now - 600})
    for k in range(120):
        b.history.add_health("juiced", now - 7200 + 60 * k, 100 + k % 7 if k != 50 else None)
        b.history.add_host(now - 7200 + 60 * k, 5.0, 50.0)
    b.last_health["juiced"] = (True, 98, "", now)
    b.host_now = {"cpu": 12.0, "mem": (2e9, 4e9), "load": (0.1, 0.1, 0.1), "uptime": 3600 * 30}
    b.containers = docker.parse([{"Names": ["/juiced-api-1"], "State": "running", "Status": "Up 5 weeks (healthy)",
                                  "Labels": {"com.docker.compose.project": "juiced", "com.docker.compose.service": "api"}, "Created": 1}])
    return b, PJ, now


def test_dashboard_and_status(tmp_path):
    b, PJ, now = filled(tmp_path)
    assert b.overall() == ("ok", "All systems operational", [])
    line = b.project_line(PJ)
    assert "🟢 **Online** · 98 ms" in line and "99.17 % (24h)" in line and "📦 1/1 up" in line
    assert "3 commits today · 18 this week" in line and "1 open PR" in line
    lines = b.dashboard_lines()
    assert "🧃 **juiced.team**" in lines and "🖥️ **Server** · CPU 12 % · RAM 2.0 GB / 4.0 GB" in lines and "Workshop" in lines
    data = b.board_data()
    j, f = data["projects"]
    assert j["ms"] == 98 and j["state"] == "ok" and j["stats"][0] == ("99.17 %", "uptime 24h") and "deployed 2h 00m ago" in j["footer"]
    assert f["big"] == "4444444" and f["state_text"] == "RUNNING"
    assert data["containers"] == [{"name": "juiced/api", "ok": True, "note": "5 weeks"}]
    png = fb.charts.board(data)
    assert png[:4] == b"\x89PNG"
    assert fb.charts.live(data["health"], data["host"], now)[:4] == b"\x89PNG"
    block = b.dashboard_block(PJ)
    assert "### 🧃 juiced.team  ·  🟢 Online" in block and "**98 ms** · **99.17 %** 24h" in block and "🟢 api" in block
    assert "CPU **12 %**" in b.server_block()
    pe = b.project_embed(PJ)
    pf = {x.name: x.value for x in pe.fields}
    assert "Multi-POV" in pf["🚀 Recent deploys"] and "1m 14s" in pf["🚀 Recent deploys"]
    assert "api · 5 weeks" in pf["📦 Containers"] and "1 open PR" in pf["🐙 GitHub"]
    b.state.project("juiced")["incident"] = {"since": now - 300, "msg": 1, "error": "HTTP 502"}
    assert b.overall()[:2] == ("down", "juiced.team is down")
    assert "🔴 **Down** for 5m 00s · HTTP 502" in b.project_line(PJ)
    assert b.board_data()["projects"][0]["state"] == "down"


def test_layouts_and_tasks(tmp_path):
    asyncio.run(layouts_and_tasks(tmp_path))


async def layouts_and_tasks(tmp_path):
    b, PJ, now = filled(tmp_path)

    class U:
        id, display_name = 1, "kenzxo"
    for k in range(7):
        b.add_task("juiced", f"Task number {k}", U())
    b.add_task("forge", "Bot thing", U())
    t = b.tasks["2"]
    b.werkstatt.jobs["9"] = {"id": "9", "kind": "job", "project": "juiced", "prompt": "Task number 1", "thread": 77, "status": "running",
                             "created": now, "by": 1}
    t["job"] = "9"
    b.sync_tasks()
    assert t["status"] == "doing"
    for build in (lambda: fb.panels.dashboard(b, "board-1.png"), lambda: fb.panels.control(b), lambda: fb.panels.board(b)):
        v = build()
        comps = v.to_components()
        assert v.total_children_count <= 40 and comps
    text = str(fb.panels.board(b).to_components())
    assert "forge:taskopen:2" in text and "and 3 more" in text and "🔄 working in <#77>" in text
    ctl = str(fb.panels.control(b).to_components())
    assert "forge:new:job:juiced" in ctl and "forge:svc:juiced" in ctl and "#9" in ctl
    b.werkstatt.jobs["9"]["status"] = "merged"
    b.sync_tasks()
    assert t["status"] == "done" and t["done_at"]
    e, v = fb.panels.task_card(b, b.tasks["3"])
    assert e.title == "📋 Task #3" and {c.custom_id for c in v.children} == {"forge:taskrun:3", "forge:taskedit:3", "forge:taskdone:3", "forge:taskdel:3"}


def test_commands_registered(tmp_path):
    b = make(tmp_path, (P, F))
    from forge.commands import add_commands
    add_commands(b)
    cmds = {c.name: c for c in b.tree.get_commands()}
    assert set(cmds) == {"status", "commits", "deploys", "deploy", "logs", "job", "ask", "review", "jobs", "continue", "task", "tasks", "help", "project", "usage", "backuptest", "errors", "preview", "budget", "quiet", "remember", "memory", "server", "snapshot", "snapshots", "slowqueries", "visitors", "lighthouse", "report", "offsite", "tidy", "rebuild"}
    assert [p.name for p in cmds["job"].parameters] == ["task", "project", "screenshot", "after"]


def test_docker_parse_and_logs():
    cs = docker.parse([{"Names": ["/x"], "State": "running", "Status": "Up 1 hour (unhealthy)", "Labels": {}, "Created": 5}])
    assert cs[0]["health"] == "unhealthy" and docker.bad(cs[0]) and docker.icon(cs[0]) == "🔴"
    assert docker.uptime_text("Up 5 weeks (healthy)") == "5 weeks" and docker.started_after(cs, "", 4)
    frame = lambda s, t: bytes([s, 0, 0, 0]) + len(t).to_bytes(4, "big") + t
    assert docker.demux(frame(1, b"hello\n") + frame(2, b"oops\n")) == "hello\noops\n"
    assert docker.demux(b"plain tty output\n") == "plain tty output\n"
    assert isinstance(discord.Embed(), discord.Embed)


def test_info_cards(tmp_path):
    async def go():
        b, PJ, now = filled(tmp_path)
        b.gh_cache["juiced"] = {"commits": [com("a" * 40, "Fix upload")], "pulls": [{"number": 4, "html_url": "u", "title": "Dark mode"}], "issues": []}
        texts = {}
        for ck, _, _, chans in b.layout():
            for key, *_ in chans:
                if (ck, key) in fb.panels.OWN_MESSAGE or key == "status":
                    continue
                texts[(ck, key)] = str(fb.panels.info(b, ck, key, b.by_key.get(ck)).to_components())
        assert len(texts) == 12
        assert "Fix upload" in texts[("juiced", "commits")] and "#4" in texts[("juiced", "github")]
        assert "no problems" in texts[("hq", "alerts")] and "/job" in texts[("system", "commands")]
        assert "Multi-POV" in texts[("hq", "deploys")]
    asyncio.run(go())


def test_minute_loop_retries_red_backup_test_and_prunes_daily(tmp_path, monkeypatch):
    J = {**P, "preview": {"backups_host": "/mnt/b"}}
    b = make(tmp_path, (J,))
    clock = {"now": fb.datetime(2026, 12, 21, 6, 0, tzinfo=fb.TZ)}       # Monday, no weekly test

    class D(fb.datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]
    monkeypatch.setattr(fb, "datetime", D)
    calls, tests = [], []

    async def nothing():
        return None

    async def call(method, path, timeout=0, **kw):
        calls.append(path)
        return (None, ["deployer: 409 busy"]) if len(calls) == 1 else (0, ["Total reclaimed space: 2GB"])

    async def backup_test(p, by=None):
        tests.append(p["key"])
    b.check_routines, b.daily, b.deployer_call, b.backup_test = nothing, nothing, call, backup_test
    run = lambda: asyncio.run(b.minute_loop.coro(b))

    b.state.project("juiced")["backuptest"] = {"ok": True, "at": time.time() - 30 * 3600}
    run()
    assert tests == [] and calls == ["dockerprune"]                    # green test is left alone; deploy running -> retry
    run()
    run()
    assert calls == ["dockerprune", "dockerprune"]                     # then once a day only
    b.state.project("juiced")["backuptest"] = {"ok": False, "at": time.time() - 2 * 3600}
    run()
    assert tests == []                                                 # failed just now: not straight away again
    b.state.project("juiced")["backuptest"] = {"ok": False, "at": time.time() - 21 * 3600}
    run()
    assert tests == ["juiced"]                                         # red since yesterday: repeated
    clock["now"] = fb.datetime(2026, 12, 27, 5, 1, tzinfo=fb.TZ)       # Sunday: weekly test as before
    b.state.project("juiced")["backuptest"] = {"ok": True, "at": time.time()}
    run()
    run()
    assert tests == ["juiced", "juiced"]
