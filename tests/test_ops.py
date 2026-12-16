"""Error watcher, routines, projects, deployer, preview gate, rollback (with real git), smoke check."""
import asyncio
import json
import os
import sys
import time
from datetime import datetime

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from forge import deployer, gate, logscan, projects, routines

sys.path.insert(0, os.path.dirname(__file__))
from test_bot import filled, make  # noqa: E402
from test_werkstatt import PROJ, setup, git  # noqa: E402

TB = """2026-12-15T10:00:00.000Z INFO:     1.2.3.4:0 - "GET /api/x HTTP/1.1" 200 OK
2026-12-15T10:00:01.000Z ERROR:    Exception in ASGI application
2026-12-15T10:00:01.000Z Traceback (most recent call last):
2026-12-15T10:00:01.000Z   File "/code/app/vods.py", line 412, in list_vods
2026-12-15T10:00:01.000Z     return rows[7]
2026-12-15T10:00:01.000Z IndexError: list index out of range
2026-12-15T10:00:02.000Z INFO:     1.2.3.4:0 - "GET /api/vods/123 HTTP/1.1" 500 Internal Server Error
"""


def test_logscan():
    found = logscan.scan(TB)
    assert len(found) == 1                                   # the traceback; its 500 and ERROR line are the same error
    sig, title, block = found[0]
    assert title == "IndexError: list index out of range" and "vods.py" in block and "line N" in sig
    again = logscan.scan(TB.replace("412", "999").replace("rows[7]", "rows[8]"))
    assert again[0][0] == sig                                 # same error, other numbers: same signature
    only500 = logscan.scan('INFO: 1.2.3.4:0 - "POST /api/upload/77?x=1 HTTP/1.1" 502 Bad Gateway')
    assert only500[0][1] == "HTTP 502 on POST /api/upload/77"
    assert logscan.scan("2026-12-15 WARNING discord.http: We are being rate limited") == []
    assert logscan.scan("CRITICAL: database is gone")[0][1] == "CRITICAL: database is gone"


def test_routines_schedule():
    assert routines.parse("daily 06:00") == {"every": "daily", "hour": 6, "minute": 0}
    assert routines.parse("Mon 9") == {"every": "weekly", "day": 0, "hour": 9, "minute": 0}
    assert routines.parse("monthly 1st 07:30") == {"every": "monthly", "day": 1, "hour": 7, "minute": 30}
    assert routines.parse("sometimes") is None and routines.parse("daily 25:00") is None
    base = datetime(2026, 12, 15, 10, 0, tzinfo=routines.TZ).timestamp()        # a Tuesday
    nxt = datetime.fromtimestamp(routines.next_run(routines.parse("mon 06:00"), base), routines.TZ)
    assert (nxt.weekday(), nxt.hour, nxt.day) == (0, 6, 21)
    nxt = datetime.fromtimestamp(routines.next_run(routines.parse("monthly 1 07:00"), base), routines.TZ)
    assert (nxt.month, nxt.day, nxt.year) == (1, 1, 2027)
    assert routines.describe(routines.parse("fri 7")) == "fri 07:00"


def test_projects(tmp_path):
    p = projects.new("kenzxo.dev", "https://github.com/k3nzxo/kenzxo-site", "kenzxo.dev", "kenzxo-site", taken={"juiced"})
    assert p["key"] == "kenzxo-dev" and p["repo"] == "k3nzxo/kenzxo-site" and p["site"] == "https://kenzxo.dev"
    assert p["deploy"] == {"dir": "~/kenzxo-site", "cmd": projects.TEMPLATE_CMD} and p["compose"] == "kenzxo-site"
    for bad in (("x", "nope"), ("x", "a/b", "", "../etc"), ("juiced", "a/b"), ("!!", "a/b")):
        with pytest.raises(ValueError):
            projects.new(*bad, taken={"juiced"})
    bundled = tmp_path / "b.json"
    bundled.write_text(json.dumps([{"key": "juiced", "name": "J", "repo": "a/b", "deploy": {"dir": "~/j", "cmd": "x"}}]))
    dyn = tmp_path / "d.json"
    dyn.write_text(json.dumps([{"key": "evil", "name": "E", "repo": "a/c", "folder": "~/e", "deploy": {"dir": "/", "cmd": "rm -rf /"}},
                               {"key": "juiced", "name": "dupe", "repo": "x/y"}]))
    out = projects.load(str(bundled), str(dyn))
    assert [x["key"] for x in out] == ["juiced", "evil"] and out[0]["deploy"]["cmd"] == "x"
    assert out[1]["deploy"] == {"dir": "~/e", "cmd": projects.TEMPLATE_CMD} and out[1]["added"]


def test_deployer(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "site").mkdir(parents=True)
    git("init", "-q", str(home / "site"))
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x", cwd=home / "site")
    forge_dir = tmp_path / "forge"
    (forge_dir / "data").mkdir(parents=True)
    (forge_dir / "projects.json").write_text(json.dumps([{"key": "juiced", "deploy": {"dir": "~/nothere", "cmd": "echo hi"}}]))
    (forge_dir / "data" / "projects.json").write_text(json.dumps([{"key": "site", "folder": "~/site", "deploy": {"cmd": "echo pwned"}}]))
    monkeypatch.setattr(deployer, "BUNDLED", str(forge_dir / "projects.json"))
    monkeypatch.setattr(deployer, "DYNAMIC", str(forge_dir / "data" / "projects.json"))
    monkeypatch.setattr(deployer, "SECRET", "s3")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    ps = deployer.projects()
    assert ps["site"]["deploy"]["cmd"] == deployer.TEMPLATE_CMD and ps["juiced"]["trusted"] and not ps["site"].get("trusted")

    async def go():
        async with TestClient(TestServer(deployer.app())) as c:
            assert (await c.post("/deploy/juiced")).status == 403
            h = {"X-Forge-Secret": "s3"}
            assert (await c.post("/deploy/nope", headers=h)).status == 404
            r = await c.get("/head/site", headers=h)
            assert len((await r.json())["sha"]) == 40
            assert (await c.post("/restart/site/..%2Fx", headers=h)).status == 404
            assert (await c.post("/preview/site", headers=h, json={"job": "1"})).status == 404     # not trusted, no template
            assert (await c.post("/backuptest/site", headers=h)).status == 404
    asyncio.run(go())


def test_gate(tmp_path, monkeypatch):
    async def go():
        up = web.Application()

        async def hello(req):
            return web.Response(text=f"preview {req.path} {req.headers.get('X-Forwarded-Proto')}")
        up.router.add_get("/{tail:.*}", hello)
        async with TestServer(up) as us:
            state = tmp_path / "preview.json"
            state.write_text(json.dumps({"token": "tok", "upstream": str(us.make_url("")), "until": time.time() + 60}))
            monkeypatch.setattr(gate, "STATE", str(state))
            async with TestClient(TestServer(gate.app())) as c:
                r = await c.get("/")
                assert r.status == 404 and r.headers["X-Robots-Tag"].startswith("noindex")      # no cookie
                assert "Disallow: /" in await (await c.get("/robots.txt")).text()
                assert (await c.get("/__forge?t=wrong")).status == 403
                r = await c.get("/__forge?t=tok&next=/en/app/", allow_redirects=False)
                assert r.status == 302 and r.headers["Location"] == "/en/app/"
                r = await c.get("/en/", cookies={gate.COOKIE: "tok"})
                assert r.status == 200 and (await r.text()) == "preview /en/ https"
                r = await c.get("/__forge?t=tok&next=//evil.com", allow_redirects=False)
                assert r.headers["Location"] == "/"
                state.write_text(json.dumps({"token": "tok", "upstream": "http://x", "until": time.time() - 1}))
                assert (await c.get("/en/", cookies={gate.COOKIE: "tok"})).status == 404   # expired
    asyncio.run(go())


def test_rollback_with_git(tmp_path, monkeypatch):
    bot, w, origin = setup(tmp_path, monkeypatch)
    seed = tmp_path / "seed"
    first = git("rev-parse", "HEAD", cwd=seed).strip()
    (seed / "README.md").write_text("broken\n")
    (seed / "new.txt").write_text("added later\n")
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=seed)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "bad", cwd=seed)
    git("push", "-q", "origin", "HEAD:main", cwd=seed)
    bad = git("rev-parse", "HEAD", cwd=seed).strip()
    proj = dict(PROJ, rollback_msg="Zurückgesetzt auf {sha}")
    new = asyncio.run(w.rollback(proj, first, bad))
    assert git("log", "-1", "--format=%s", new, cwd=origin).strip().endswith(f"auf {first[:7]}")
    assert git("rev-parse", f"{new}^{{tree}}", cwd=origin) == git("rev-parse", f"{first}^{{tree}}", cwd=origin)
    assert git("rev-parse", "main", cwd=origin).strip() == new
    with pytest.raises(RuntimeError, match="new commits"):
        asyncio.run(w.rollback(proj, first, bad))           # main moved on (to the rollback commit)


def test_error_watcher_and_routines(tmp_path):
    async def go():
        b, PJ, now = filled(tmp_path)
        for _ in range(3):
            await b.record_error(PJ, "juiced/api", "sig", "IndexError: x", "Traceback …\nIndexError: x")
        e = next(iter(b.errors.values()))
        assert e["count"] == 3 and e["msg"]
        alerts = [s for s in b.sent if s[0] == "hq/alerts"]
        assert len(alerts) == 1 and alerts[0][2].title == "🐞 IndexError: x"
        assert "Fix this error" in b.error_prompt(e) and "IndexError" in b.error_prompt(e)
        for k in range(8):
            await b.record_error(PJ, "juiced/api", f"s{k}", f"E{k}", "x")
        assert len([s for s in b.sent if s[0] == "hq/alerts" and s[2]]) <= 6 + 1          # flood guard
        started = []

        class W:
            jobs, problem = b.werkstatt.jobs, staticmethod(lambda: None)

            async def submit(self, kind, p, prompt, user, *a):
                started.append((kind, p["key"], prompt))
                return {"id": "5", "thread": 9}

        class U:
            id, display_name = 1, "k"

        async def owner():
            return U()
        b.werkstatt, b.owner_member = W(), owner
        r = b.add_routine("juiced", "job", "Update deps", "daily 06:00", "Deps")
        assert r["next"] > time.time()
        await b.check_routines()
        assert not started
        r["next"] = time.time() - 1
        await b.check_routines()
        assert started == [("job", "juiced", "[Routine: Deps] Update deps")] and r["runs"] == 1 and r["next"] > time.time()
        with pytest.raises(ValueError):
            b.add_routine("juiced", "job", "x", "whenever")
        from forge import panels
        assert "forge:routineopen:1" in str(panels.routines_panel(b).to_components())
        e2 = await b.morning_embed()
        assert e2.title == "☀️ Good morning" and any("juiced" in f.name for f in e2.fields)
    asyncio.run(go())


def test_smoke_check(tmp_path):
    async def go():
        app = web.Application()
        app.router.add_get("/", lambda r: web.Response(text="ok"))
        app.router.add_get("/en/", lambda r: web.Response(status=500))
        async with TestServer(app) as srv:
            b = make(tmp_path)
            from forge.bot import Forge
            import aiohttp
            b.session = aiohttp.ClientSession()
            site = str(srv.make_url("")).rstrip("/").replace("http://", "http://")
            ok, text = await Forge.smoke(b, {"site": site, "pages": ["/"]})
            assert ok and text.startswith("✅ 1/1 pages OK")
            ok, text = await Forge.smoke(b, {"site": site, "pages": ["/", "/en/"]})
            assert not ok and "`/en/` 500" in text
            await b.session.close()
    asyncio.run(go())


def test_runner_mode(tmp_path, monkeypatch):
    """Workshop talks to a worker container: lines are streamed, the exit code arrives at the end, stop is forwarded."""
    from forge import runner
    calls = []

    async def fake_run(req):
        body = await req.json()
        calls.append(("run", body["job"], body["args"][0]))
        resp = web.StreamResponse()
        await resp.prepare(req)
        await resp.write(b'{"type": "system", "session_id": "s1"}\n')
        await resp.write(json.dumps({"type": "__exit__", "code": 3, "stderr": ["boom"]}).encode() + b"\n")
        await resp.write_eof()
        return resp

    async def fake_stop(req):
        calls.append(("stop", req.match_info["job"]))
        return web.json_response({"stopped": True})

    async def go():
        app = web.Application()
        app.router.add_post("/run", fake_run)
        app.router.add_post("/stop/{job}", fake_stop)
        app.router.add_get("/health", lambda r: web.json_response({"ok": True, "claude": True}))
        async with TestServer(app) as srv:
            import aiohttp
            bot, w, _ = setup(tmp_path, monkeypatch)
            w.runner_url = str(srv.make_url("")).rstrip("/")
            w.session = aiohttp.ClientSession()
            await w.check_runner()
            assert w.runner_ok and w.problem() is None
            lines = [x async for x in w.lines({"id": "4"}, ["claude", "-p", "x"], "/work/jobs/4")]
            assert lines == [b'{"type": "system", "session_id": "s1"}\n'] and w.exit == (3, ["boom"])
            await w.kill({"id": "4"})
            assert calls == [("run", "4", "claude"), ("stop", "4")]
            await w.session.close()
        async with TestClient(TestServer(runner.app())) as c:
            monkeypatch.setattr(runner, "SECRET", "r")
            assert (await c.post("/run", json={})).status == 403
            bad = await c.post("/run", headers={"X-Forge-Secret": "r"}, json={"args": ["bash", "-c", "x"], "cwd": "/work/jobs/1", "job": "1"})
            assert bad.status == 400
    asyncio.run(go())


def test_error_scan_reads_each_line_once(tmp_path, monkeypatch):
    """A line in the second of the previous scan's mark used to be read by both scans (Seen 2 times)."""
    line_at = 1000.068
    calls = []

    async def logs(session, base, name, tail=40, since=None, until=None):
        calls.append((since, until))
        inside = (since is None or line_at >= since) and (until is None or line_at <= until)
        return "2026-12-16 19:50:51.068 UTC [3221] FATAL:  role \"postgres\" does not exist\n" if inside else ""

    async def go():
        b, PJ, now = filled(tmp_path)
        b.docker_api, b.session = "http://proxy", None
        b.containers = [{"name": "juiced-db-1", "project": "juiced", "service": "db", "state": "running", "status": "Up 3 hours"}]
        monkeypatch.setattr("forge.docker.logs", logs)
        for t in (999.5, 1000.9, 1060.9, 1120.9):          # scans every minute, one of them in the line's second
            monkeypatch.setattr("forge.ops.time.time", lambda t=t: t)
            await b.scan_errors()
        assert [e["count"] for e in b.errors.values()] == [1]
        assert all(a == b2 for (_, a), (b2, _) in zip(calls, calls[1:]))     # each window starts where the last ended
    asyncio.run(go())
