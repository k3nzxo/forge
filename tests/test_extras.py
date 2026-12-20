"""Forge 5: snapshots, expiry, visitors, status page, budget, quiet hours, inbox, thread commands, chains, screenshots."""
import asyncio
import io
import json
import os
import sys
import time
from datetime import datetime

import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from forge import deployer, extras, gate, statuspage

sys.path.insert(0, os.path.dirname(__file__))
from test_bot import P, make  # noqa: E402
from test_werkstatt import PROJ, User, setup  # noqa: E402


def test_forecast_and_expiry(tmp_path):
    day = 86400
    assert extras.forecast([[n * day, 100 + n * 10, 1000] for n in range(10)]) == pytest.approx((1000 - 190) / 10)
    assert extras.forecast([[n * day, 100, 1000] for n in range(10)]) is None
    assert extras.forecast([[0, 1, 2]]) is None
    b = make(tmp_path)
    now = time.time()
    b.state.data["expiry"] = {"certs": {"juiced.team": now + 5 * day, "kenzxo.dev": now + 60 * day},
                              "domains": {"juiced.team": now + 20 * day, "kenzxo.dev": now + 300 * day},
                              "space": {"storage box": [[now - (9 - n) * day, 500 + n * 50, 1000] for n in range(10)]}}
    keys = {k: crit for k, _, crit in b.expiry_problems()}
    assert keys == {"cert:juiced.team": False, "domain:juiced.team": False, "space:storage box": True}
    lines = b.expiry_lines()
    assert any("juiced.team paid until" in x for x in lines) and any("storage box 95 %" in x for x in lines)


def test_quiet_hours_and_alert_ping(tmp_path, monkeypatch):
    b = make(tmp_path)
    b.owner_id_value = 42
    monkeypatch.setattr(type(b), "owner_id", property(lambda self: 42))
    for hour, quiet in ((23, True), (3, True), (8, False), (14, False)):
        monkeypatch.setattr(extras, "datetime", type("D", (), {"now": staticmethod(lambda tz=None, h=hour: datetime(2026, 12, 15, h, 0, tzinfo=tz))}))
        assert b.quiet_now() is quiet
    monkeypatch.setattr(extras, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: datetime(2026, 12, 15, 2, 0, tzinfo=tz))}))
    import discord

    async def go():
        await b.alert(discord.Embed(title="x"), ping=True)
        await b.alert(discord.Embed(title="down"), ping=True, critical=True)
    asyncio.run(go())
    alerts = [s for s in b.sent if s[0] == "hq/alerts"]
    assert alerts[0][1] is None and alerts[1][1] == "<@42>"
    b.quiet["on"] = False
    assert b.quiet_now() is False


def test_budget(tmp_path):
    b = make(tmp_path)
    b.werkstatt.jobs["1"] = {"id": "1", "created": time.time(), "tokens": 30_000_000, "status": "merged", "project": "juiced"}
    assert not b.over_budget() and "no limit" in b.budget_text()
    b.budget["mtok"] = 25
    assert b.over_budget() and "30M of 25M tokens" in b.budget_text()
    asyncio.run(b.check_budget())
    asyncio.run(b.check_budget())
    warn = [s for s in b.sent if s[0] == "hq/alerts"]
    assert len(warn) == 1 and "reached" in warn[0][2].title          # once per month and level
    b.routines["1"] = {"id": "1", "next": 0, "paused": False, "schedule": {"every": "daily", "hour": 1, "minute": 0}}
    asyncio.run(b.check_routines())
    assert b.routines["1"]["next"] == 0                                # paused by the budget


def test_visitors(tmp_path):
    b = make(tmp_path)
    p = dict(P, access_log=["web"])

    def line(uri, status=200, ip="1.2.3.0", ua="Mozilla/5.0 Firefox"):
        return "2026-12-15T10:00:00Z " + json.dumps({"level": "info", "logger": "http.log.access.log0", "status": status, "request": {
            "client_ip": ip, "method": "GET", "uri": uri, "headers": {"User-Agent": [ua]}}})
    text = "\n".join([line("/en/"), line("/en/team/"), line("/de/team/", ip="5.6.7.0"), line("/_astro/app.js"), line("/api/health"),
                      line("/en/", ua="Googlebot/2.1"), line("/old-page", 404), line("/en/?x=1")])
    b.count_visits(p, text)
    day = datetime.now(extras.TZ).strftime("%Y-%m-%d")
    v = b.state.project("juiced")["visitors"][day]
    assert v["views"] == 4 and v["uniq"] == 2 and v["pages"] == {"/": 2, "/team/": 2} and v["missing"] == {"/old-page": 1}
    assert "**4** page views" in b.visitors_text(p) and "`/old-page` 1" in b.visitors_text(p)
    from forge import logscan
    assert logscan.scan(line("/x", 500)) == []                         # access lines are not errors (the api logs those)


def test_status_page(tmp_path, monkeypatch):
    b = make(tmp_path)
    b.last_health["juiced"] = (True, 120, "", time.time())
    for ok in (True, True, True, False):
        b.record_day("juiced", ok)
    b.write_status()
    data = json.load(open(tmp_path / "status.json", encoding="utf-8"))
    s = data["services"][0]
    assert s["name"] == "juiced.team" or s["name"] == "Juiced"
    assert s["state"] == "up" and s["days"][-1]["up"] == 75.0 and len(s["days"]) == 90
    html = statuspage.render(data)
    assert "All systems operational" in html and "75.00 %" in html

    async def go():
        monkeypatch.setattr(gate, "STATUS", str(tmp_path / "status.json"))
        monkeypatch.setattr(gate, "STATE", str(tmp_path / "none.json"))
        async with TestClient(TestServer(gate.app())) as c:
            r = await c.get("/", headers={"Host": "status.kenzxo.dev"})
            assert r.status == 200 and "KENZXO.DEV · STATUS" in await r.text()
            assert (await c.get("/x", headers={"Host": "status.kenzxo.dev"})).status == 404
            assert (await c.get("/", headers={"Host": "preview.juiced.team"})).status == 404
    asyncio.run(go())


def test_job_chain_and_memory(tmp_path, monkeypatch):
    bot, w, origin = setup(tmp_path, monkeypatch)

    async def go():
        a = await w.submit("job", PROJ, "First", User())
        b = await w.submit("job", PROJ, "Second", User(), after=a["id"])
        assert b["status"] == "waiting" and w.queue.qsize() == 1
        await w.release(b)
        assert b["status"] == "queued" and w.queue.qsize() == 2
        c = await w.submit("job", PROJ, "Look", User(), files=["/work/attachments/x/shot.png"])
        assert "/work/attachments/x/shot.png" in c["next"] and "Read tool" in c["next"]
        d = await w.submit("job", PROJ, "Third", User(), after="999")      # unknown: starts normally
        assert d["status"] == "queued"
    asyncio.run(go())
    bot.memory_prompt = lambda key: "Notes from the owner for this project (always follow them):\n- Orange buttons"
    cmd = w.command({"id": "1", "kind": "job", "next": "x"}, PROJ)
    assert "- Orange buttons" in cmd[cmd.index("--append-system-prompt") + 1]


class FakeChannel:
    def __init__(self):
        self.out = []
        self.id = 77

    async def send(self, content=None, **kw):
        self.out.append(content or kw)


class FakeMsg:
    def __init__(self, content, author=None):
        self.content, self.channel, self.author, self.attachments = content, FakeChannel(), author or User(), []


def test_thread_commands_and_inbox(tmp_path):
    b = make(tmp_path)
    job = {"id": "3", "project": "juiced", "status": "running", "thread": 77, "runs": 1, "cost": 0.5}
    b.werkstatt.jobs["3"] = job

    async def go():
        m = FakeMsg("!remember Never touch the raid helper sync")
        assert await b.thread_command(m, job)
        assert b.memory("juiced")[0]["text"] == "Never touch the raid helper sync" and "📌" in m.channel.out[0]
        m = FakeMsg("!merge")
        await b.thread_command(m, job)
        assert "Nothing" in m.channel.out[0]
        m = FakeMsg("!wat")
        await b.thread_command(m, job)
        assert "!merge" in m.channel.out[0]
        assert not await b.thread_command(FakeMsg("please also fix the footer"), job)
        b.inbox["9"] = {"text": "Add a FAQ page", "files": [], "at": time.time()}
        added = {}

        def add_task(key, text, by):
            added.update(key=key, text=text)
            return {"id": "4"}
        b.add_task = add_task

        class I:
            user = User()

            class response:
                @staticmethod
                async def edit_message(**kw):
                    added["reply"] = kw["content"]
        await b.inbox_button(I(), "task", "juiced", "9")
        assert added["text"] == "Add a FAQ page" and "task **#4**" in added["reply"] and "9" not in b.inbox
    asyncio.run(go())


def png(color, size=(400, 300)):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


def test_compare_shots(tmp_path):
    folder = tmp_path / "shots"
    folder.mkdir()
    for t, col in (("live", (10, 10, 10)), ("preview", (10, 10, 10))):
        (folder / f"{t}-0-desktop.png").write_bytes(png(col))
        (folder / f"{t}-0-mobile.png").write_bytes(png(col, (200, 400)))
    (folder / "preview-0-desktop.png").write_bytes(png((200, 50, 50)))
    report = {"pages": ["/en/"], "results": [
        {"target": "live", "n": 0, "size": "desktop", "status": 200, "ms": 400, "errors": ["old warning"]},
        {"target": "preview", "n": 0, "size": "desktop", "status": 200, "ms": 500, "errors": ["old warning", "TypeError: x is undefined"]},
        {"target": "live", "n": 0, "size": "mobile", "status": 200, "ms": 400, "errors": []},
        {"target": "preview", "n": 0, "size": "mobile", "status": 500, "ms": 300, "errors": []}]}
    files, lines, problems = extras.Extras.compare_shots(str(folder), report, P, {"id": "5"})
    assert len(files) == 2 and "desktop 100.0 %" in lines[0] and "mobile 0.0 %" in lines[0]
    assert problems == ["/en/ (desktop) JavaScript error: TypeError: x is undefined", "/en/ (mobile) answers HTTP 500 on the preview"]


def test_deployer_new_endpoints(tmp_path, monkeypatch):
    forge_dir = tmp_path / "forge"
    (forge_dir / "data" / "predeploy").mkdir(parents=True)
    (forge_dir / "projects.json").write_text(json.dumps([
        {"key": "juiced", "deploy": {"dir": "~/j", "cmd": "x"}, "db": {"container": "juiced-db-1", "user": "juiced", "name": "juiced"}},
        {"key": "bad", "deploy": {"dir": "~/b", "cmd": "x"}, "db": {"container": "a; rm -rf /", "user": "x", "name": "y"}}]))
    (forge_dir / "data" / "predeploy" / "juiced-20261215-101010-abc1234.dump").write_bytes(b"x" * 10)
    monkeypatch.setattr(deployer, "BUNDLED", str(forge_dir / "projects.json"))
    monkeypatch.setattr(deployer, "DYNAMIC", str(forge_dir / "data" / "none.json"))
    monkeypatch.setattr(deployer, "PREDEPLOY", str(forge_dir / "data" / "predeploy"))
    monkeypatch.setattr(deployer, "SECRET", "s")
    h = {"X-Forge-Secret": "s"}

    async def go():
        async with TestClient(TestServer(deployer.app())) as c:
            assert (await c.post("/dump/bad", headers=h, json={"tag": "x"})).status == 404        # unsafe names refused
            assert (await c.post("/dump/juiced", headers=h, json={"tag": "a b"})).status == 400
            lst = await (await c.get("/dumps/juiced", headers=h)).json()
            assert [d["file"] for d in lst] == ["juiced-20261215-101010-abc1234.dump"]
            for name in ("../../etc/passwd", "bad-20261215-101010-x.dump", "juiced-1.dump"):
                assert (await c.post("/restore/juiced", headers=h, json={"file": name})).status == 404
            assert (await c.post("/shots/juiced", headers=h, json={"job": "1", "pages": ["/"]})).status == 404   # no preview host
            assert (await c.post("/offsite/juiced", headers=h)).status == 404
            assert (await c.get("/hostinfo")).status == 403
    asyncio.run(go())


def test_snapshot_failure_blocks_deploy(tmp_path):
    b = make(tmp_path, projects=(dict(P, db={"container": "c", "user": "u", "name": "n"}, deploy={"dir": "~/j", "cmd": "x"}),))
    b.deployer = "http://deployer"
    calls = []

    async def deployer_call(method, path, body=None, on_line=None, timeout=0):
        calls.append(path)
        return 1, ["pg_dump: error: connection refused"]
    b.deployer_call = deployer_call

    class E:
        def __init__(self):
            self.title = self.description = ""
            self.color = 0

    class M:
        async def edit(self, **kw):
            M.kw = kw
    asyncio.run(b._stream_action(b.by_key["juiced"], "deploy/juiced", "Deploy juiced", E(), M(), snapshot=True))
    assert calls == ["dump/juiced"]                                    # the deploy itself never ran
    assert M.kw["embed"].title.startswith("❌") and M.kw["view"].children[0].custom_id == "forge:deploynosnap:juiced"


def test_restart_noise_is_not_an_error():
    from forge import logscan, docker as dk
    text = ('2026-12-15 17:28:25.111 UTC [38] FATAL:  terminating connection due to administrator command\n'
            'INFO:     1.2.3.4:0 - "POST /api/vods/321/notes HTTP/1.1" 503 Service Unavailable\n'
            'INFO:     1.2.3.4:0 - "GET /api/x HTTP/1.1" 500 Internal Server Error\n')
    assert [t for _, t, _ in logscan.scan(text)] == ["HTTP 500 on GET /api/x"]
    assert dk.fresh({"status": "Up 21 seconds"}) and dk.fresh({"status": "Up About a minute"}) and dk.fresh({"status": "Up 2 minutes"})
    assert not dk.fresh({"status": "Up 3 minutes"}) and not dk.fresh({"status": "Up 5 weeks (healthy)"})


def test_offsite_waits_while_deployer_is_busy(monkeypatch):
    import asyncio as aio
    from forge import extras
    calls = []

    class B(extras.Extras):
        def __init__(self):
            self.state = type("S", (), {"data": {}, "project": lambda s, k: s.data.setdefault(k, {}), "save": lambda s: None})()

        async def deployer_call(self, *a, **k):
            calls.append(1)
            return (None, ["deployer: 409 another action is running"]) if len(calls) < 3 else (0, ["OFFSITE_OK"])

        async def alert(self, *a, **k):
            raise AssertionError("no alert expected")

        def title(self, p):
            return p["key"]

    async def fast(_):
        return None
    monkeypatch.setattr(extras.asyncio, "sleep", fast)
    res = aio.run(B().offsite_backup({"key": "juiced"}))
    assert res["ok"] and len(calls) == 3


def test_full_rebuild(tmp_path, monkeypatch):
    forge_dir = tmp_path / "forge"
    (forge_dir / "data").mkdir(parents=True)
    (forge_dir / "data" / "rebuild.log").write_text("old")
    monkeypatch.setattr(deployer, "FORGE_DIR", str(forge_dir))
    monkeypatch.setattr(deployer, "SECRET", "s")
    seen = {}

    async def fake_stream(req, *cmd, **kw):
        seen["cmd"] = cmd
        return deployer.web.Response(text="abc123\n__EXIT__ 0\n")

    async def fake_image():
        return "forge-deployer"
    monkeypatch.setattr(deployer, "stream", fake_stream)
    monkeypatch.setattr(deployer, "own_image", fake_image)

    async def go():
        async with TestClient(TestServer(deployer.app())) as c:
            assert (await c.post("/rebuild")).status == 403
            assert (await c.post("/rebuild", headers={"X-Forge-Secret": "s"})).status == 200
    asyncio.run(go())
    cmd = seen["cmd"]
    assert cmd[:4] == ("docker", "run", "-d", "--rm") and "forge-deployer" in cmd and "--no-deps" not in cmd[-1]
    assert "docker compose up -d --remove-orphans" in cmd[-1] and "__EXIT__" in cmd[-1]
    assert not (forge_dir / "data" / "rebuild.log").exists()           # old result removed

    # Forge is back: report once
    b = make(tmp_path)
    b.state.set("rebuild", {"at": time.time(), "by": "kenzxo"})
    sent = []

    async def audit(text, embed=None):
        sent.append(embed.title)

    async def alert(embed, **kw):
        sent.append(embed.title)
    b.audit, b.alert, b.docker_api = audit, alert, ""
    log = os.path.join(os.path.dirname(b.state.path), "rebuild.log")
    asyncio.run(b.rebuild_report())
    assert sent == []                                                 # helper still running
    with open(log, "w") as f:
        f.write("started\nContainer forge-forge-1 Started\n__EXIT__ 1\n")
    asyncio.run(b.rebuild_report())
    asyncio.run(b.rebuild_report())
    assert sent == ["❌ Full rebuild of Forge had a problem"] and not b.state.get("rebuild")


def test_follow_up_offered_in_closed_thread(tmp_path):
    b = make(tmp_path)
    job = {"id": "5", "project": "juiced", "status": "merged", "thread": 77}
    b.werkstatt.jobs["5"] = job
    sent = []

    class T:
        async def send(self, text=None, view=None):
            sent.append((text, view))
    asyncio.run(b.werkstatt.follow(job, "also fix the footer", T()))
    text, view = sent[0]
    assert "merged" in text and view.children[0].custom_id == "forge:followup:5"
    assert job["followup"]["text"] == "also fix the footer" and job["status"] == "merged"


def test_forge_finishes_its_own_deploy_card_after_restart(tmp_path):
    import discord as d
    b = make(tmp_path, projects=(dict(P, key="forge", compose="forge", deploy={"dir": "~/forge", "cmd": "x"}),))
    b.state.set("open_action", {"msg": 9, "what": "Deploy Forge", "key": "forge", "path": "deploy/forge", "at": time.time() - 40})
    edited = {}

    class Msg:
        embeds = [d.Embed(title="🔨 Deploy Forge …")]

        async def edit(self, embed=None):
            edited["e"] = embed

    class Ch:
        async def fetch_message(self, mid):
            return Msg()
    b.chan_key = lambda ck, k: Ch()
    asyncio.run(b.finish_open_action())
    assert edited["e"].title == "✅ Deploy Forge done" and "open_action" not in b.state.data


def test_look_rules_and_job_dir(tmp_path):
    from forge import look, werkstatt
    assert "look up" in werkstatt.LOOK_RULES
    assert look.job_root("/work/jobs/12/web/src") == "/work/jobs/12"
    import json as j
    p = next(x for x in j.load(open("projects.json", encoding="utf-8")) if x["key"] == "juiced")
    assert {x["name"] for x in p["dev"]["procs"]} == {"api", "web"} and "{name}" in p["dev"]["login"]
    assert look.fill(p["dev"]["env"]["DATABASE_URL"], {"dev": "/work/jobs/3-dev"}) == "sqlite:////work/jobs/3-dev/dev.db"


def test_dockerprune_keeps_recent_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(deployer, "SECRET", "s")
    calls = []

    async def fake_stream(req, *cmd, **kw):
        calls.append((cmd, kw))
        return deployer.web.Response(text="Total reclaimed space: 1GB\n__EXIT__ 0\n")
    monkeypatch.setattr(deployer, "stream", fake_stream)

    async def go():
        async with TestClient(TestServer(deployer.app())) as c:
            assert (await c.post("/dockerprune")).status == 403
            assert (await c.post("/dockerprune", headers={"X-Forge-Secret": "s"})).status == 200
    asyncio.run(go())
    (cmd,), kw = calls[0]
    assert kw["shell"] and "until=168h" in cmd and "image prune -f" in cmd and "-a" not in cmd.split() and "volume" not in cmd


def test_backuptest_uses_a_host_folder_the_deployer_cannot_see(tmp_path, monkeypatch):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "backuptest.sh").write_text("")
    (tmp_path / "projects.json").write_text(json.dumps([
        {"key": "a", "preview": {"backups_host": "/mnt/only-on-the-host"}}, {"key": "b"}]))
    monkeypatch.setattr(deployer, "FORGE_DIR", str(tmp_path))
    monkeypatch.setattr(deployer, "BUNDLED", str(tmp_path / "projects.json"))
    monkeypatch.setattr(deployer, "DYNAMIC", str(tmp_path / "none.json"))
    monkeypatch.setattr(deployer, "SECRET", "s")
    calls = []

    async def fake_stream(req, *cmd, **kw):
        calls.append(cmd)
        return deployer.web.Response(text="RESTORE_OK\n__EXIT__ 0\n")
    monkeypatch.setattr(deployer, "stream", fake_stream)

    async def go():
        async with TestClient(TestServer(deployer.app())) as c:
            h = {"X-Forge-Secret": "s"}
            assert (await c.post("/backuptest/a", headers=h)).status == 200
            assert (await c.post("/backuptest/b", headers=h)).status == 404
    asyncio.run(go())
    assert len(calls) == 1 and "type=bind,source=/mnt/only-on-the-host,target=/b,readonly" in calls[0]
