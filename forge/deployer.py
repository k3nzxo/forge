"""Deployer: runs a project's deploy command (or restarts one of its services) on request from Forge and streams
the output back.

Runs in its own container with Docker access (not in the bot). Only reachable from the internal Docker network,
every request needs DEPLOY_SECRET. Per project only the command from projects.json and `docker compose restart
<service>` for services of that project, nothing else."""
import asyncio
import hmac
import json
import os
import re

from aiohttp import web

SECRET = os.environ.get("DEPLOY_SECRET", "")
with open(os.environ.get("PROJECTS_PATH", "/projects.json"), encoding="utf-8") as f:
    PROJECTS = {p["key"]: p["deploy"] for p in json.load(f) if p.get("deploy")}
LOCK = asyncio.Lock()
SERVICE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")


def authorized(req: web.Request) -> bool:
    return bool(SECRET) and hmac.compare_digest(req.headers.get("X-Forge-Secret", ""), SECRET)


async def stream(req: web.Request, *cmd: str, shell: bool = False, cwd: str = ".") -> web.StreamResponse:
    resp = web.StreamResponse(headers={"Content-Type": "text/plain; charset=utf-8"})
    await resp.prepare(req)
    if shell:
        proc = await asyncio.create_subprocess_shell(cmd[0], cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    else:
        proc = await asyncio.create_subprocess_exec(*cmd, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    async for line in proc.stdout:
        try:
            await resp.write(line)
        except ConnectionResetError:
            pass                       # Forge is gone (e.g. because Forge itself restarts): finish anyway
    code = await proc.wait()
    try:
        await resp.write(f"\n__EXIT__ {code}\n".encode())
        await resp.write_eof()
    except ConnectionResetError:
        pass
    return resp


async def deploy(req: web.Request) -> web.StreamResponse:
    if not authorized(req):
        return web.Response(status=403, text="forbidden")
    d = PROJECTS.get(req.match_info["key"])
    if not d:
        return web.Response(status=404, text="unknown project")
    if LOCK.locked():
        return web.Response(status=409, text="another deploy is running")
    async with LOCK:
        return await stream(req, d["cmd"], shell=True, cwd=os.path.expanduser(d["dir"]))


async def services(cwd: str) -> list:
    proc = await asyncio.create_subprocess_exec("docker", "compose", "config", "--services", cwd=cwd,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    return out.decode().split()


async def restart(req: web.Request) -> web.StreamResponse:
    if not authorized(req):
        return web.Response(status=403, text="forbidden")
    d = PROJECTS.get(req.match_info["key"])
    svc = req.match_info["service"]
    if not d:
        return web.Response(status=404, text="unknown project")
    cwd = os.path.expanduser(d["dir"])
    if not SERVICE.match(svc) or svc not in await services(cwd):
        return web.Response(status=404, text="unknown service")
    if LOCK.locked():
        return web.Response(status=409, text="a deploy is running")
    async with LOCK:
        return await stream(req, "docker", "compose", "restart", svc, cwd=cwd)


async def health(_req: web.Request) -> web.Response:
    return web.json_response({"ok": True, "projects": sorted(PROJECTS), "busy": LOCK.locked()})


def main():
    app = web.Application()
    app.router.add_post("/deploy/{key}", deploy)
    app.router.add_post("/restart/{key}/{service}", restart)
    app.router.add_get("/health", health)
    web.run_app(app, port=8099, print=None)


if __name__ == "__main__":
    main()
