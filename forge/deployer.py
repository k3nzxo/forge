"""Deployer: the only part of Forge with Docker access. Runs on request from the bot and streams the output back.

Only reachable from the internal Docker network, every request needs DEPLOY_SECRET. What it can do, per project:
- deploy: the command from the bundled projects.json (trusted, from the repo); projects added from Discord only get
  the fixed template `git pull --ff-only && docker compose up -d --build` in a folder of the home directory
- restart: `docker compose restart <service>` for a service of that project
- head: the commit the server folder is on
- preview: build and start / stop the preview stack from previews/<key>.yml for a job's worktree
- backuptest: restore the newest backup into a throwaway database and report the tables"""
import asyncio
import hmac
import json
import os
import re
import secrets

from aiohttp import web

SECRET = os.environ.get("DEPLOY_SECRET", "")
FORGE_DIR = os.environ.get("FORGE_DIR", os.path.expanduser("~/forge"))
BUNDLED = os.environ.get("PROJECTS_PATH", os.path.join(FORGE_DIR, "projects.json"))
DYNAMIC = os.path.join(FORGE_DIR, "data", "projects.json")
LOCK = asyncio.Lock()
SERVICE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")
FOLDER = re.compile(r"^~/[A-Za-z0-9._-]{1,60}$")
TEMPLATE_CMD = "git pull --ff-only && docker compose up -d --build"


def projects() -> dict:
    """Read on every request, so projects added from Discord work without a restart."""
    out = {}
    try:
        with open(BUNDLED, encoding="utf-8") as f:
            for p in json.load(f):
                if p.get("deploy"):
                    out[p["key"]] = dict(p, trusted=True)
    except (OSError, ValueError):
        pass
    try:
        with open(DYNAMIC, encoding="utf-8") as f:
            for p in json.load(f):
                key, folder = str(p.get("key", "")), str(p.get("folder", ""))
                if key and key not in out and FOLDER.match(folder):
                    out[key] = {"key": key, "deploy": {"dir": folder, "cmd": TEMPLATE_CMD}}
    except (OSError, ValueError):
        pass
    return out


def authorized(req: web.Request) -> bool:
    return bool(SECRET) and hmac.compare_digest(req.headers.get("X-Forge-Secret", ""), SECRET)


def folder(p: dict) -> str:
    return os.path.expanduser(p["deploy"]["dir"])


async def stream(req: web.Request, *cmd: str, shell: bool = False, cwd: str = ".", env: dict = None) -> web.StreamResponse:
    resp = web.StreamResponse(headers={"Content-Type": "text/plain; charset=utf-8"})
    await resp.prepare(req)
    full_env = {**os.environ, **(env or {})}
    full_env.pop("DEPLOY_SECRET", None)
    full_env["PWD"] = os.path.abspath(cwd)          # docker compose reads ${PWD}
    kw = dict(cwd=cwd, env=full_env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    proc = await (asyncio.create_subprocess_shell(cmd[0], **kw) if shell else asyncio.create_subprocess_exec(*cmd, **kw))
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


def guard(handler):
    async def wrapped(req: web.Request):
        if not authorized(req):
            return web.Response(status=403, text="forbidden")
        p = projects().get(req.match_info.get("key", ""))
        if p is None:
            return web.Response(status=404, text="unknown project")
        return await handler(req, p)
    return wrapped


async def locked(req, fn):
    if LOCK.locked():
        return web.Response(status=409, text="another action is running, try again in a moment")
    async with LOCK:
        return await fn()


async def deploy(req: web.Request, p: dict):
    return await locked(req, lambda: stream(req, p["deploy"]["cmd"], shell=True, cwd=folder(p)))


async def services(cwd: str) -> list:
    proc = await asyncio.create_subprocess_exec("docker", "compose", "config", "--services", cwd=cwd,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    return out.decode().split()


async def restart(req: web.Request, p: dict):
    svc = req.match_info["service"]
    if not SERVICE.match(svc) or svc not in await services(folder(p)):
        return web.Response(status=404, text="unknown service")
    return await locked(req, lambda: stream(req, "docker", "compose", "restart", svc, cwd=folder(p)))


async def head(req: web.Request, p: dict):
    proc = await asyncio.create_subprocess_exec("git", "-C", folder(p), "rev-parse", "HEAD", stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    sha = out.decode().strip()
    return web.json_response({"sha": sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None})


def preview_args(p: dict):
    tpl = os.path.join(FORGE_DIR, "previews", f"{p['key']}.yml")
    cfg = p.get("preview") or {}
    if not p.get("trusted") or not os.path.exists(tpl) or not cfg.get("host"):
        return None
    return ["docker", "compose", "-p", f"{p['key']}-preview", "-f", tpl], cfg


async def preview_start(req: web.Request, p: dict):
    args = preview_args(p)
    if not args:
        return web.Response(status=404, text="no preview configured for this project")
    cmd, cfg = args
    job = str((await req.json()).get("job", ""))
    if not job.isdigit():
        return web.Response(status=400, text="bad job")
    src = os.path.join(FORGE_DIR, "work", "jobs", job)
    if not os.path.isdir(src):
        return web.Response(status=404, text="job folder not found")
    env = {"PREVIEW_SRC": src, "PREVIEW_SECRET": secrets.token_hex(32), "PREVIEW_HOST": cfg["host"],
           "PREVIEW_BACKUPS": cfg.get("backups_host") or os.path.join(FORGE_DIR, "data", "empty")}
    os.makedirs(os.path.join(FORGE_DIR, "data", "empty"), exist_ok=True)
    return await locked(req, lambda: stream(req, *cmd, "up", "-d", "--build", "--remove-orphans", "--force-recreate", env=env,
                                            cwd=FORGE_DIR))


async def preview_stop(req: web.Request, p: dict):
    args = preview_args(p)
    if not args:
        return web.Response(status=404, text="no preview configured for this project")
    cmd, _ = args
    env = {"PREVIEW_SRC": FORGE_DIR, "PREVIEW_SECRET": "x", "PREVIEW_HOST": "x", "PREVIEW_BACKUPS": FORGE_DIR}
    return await locked(req, lambda: stream(req, *cmd, "down", "-v", "--remove-orphans", env=env, cwd=FORGE_DIR))


async def backuptest(req: web.Request, p: dict):
    src = (p.get("preview") or {}).get("backups_host") or p.get("backups_host")
    script = os.path.join(FORGE_DIR, "scripts", "backuptest.sh")
    if not p.get("trusted") or not src or not os.path.isdir(src) or not os.path.exists(script):
        return web.Response(status=404, text="no backups configured for this project")
    return await locked(req, lambda: stream(req, "docker", "run", "--rm", "--network", "none", "--memory", "512m",
                                            "-v", f"{src}:/b:ro", "-v", f"{script}:/t.sh:ro", "postgres:16-alpine", "sh", "/t.sh"))


async def health(_req: web.Request) -> web.Response:
    return web.json_response({"ok": True, "projects": sorted(projects()), "busy": LOCK.locked()})


def app() -> web.Application:
    a = web.Application()
    a.router.add_post("/deploy/{key}", guard(deploy))
    a.router.add_post("/restart/{key}/{service}", guard(restart))
    a.router.add_get("/head/{key}", guard(head))
    a.router.add_post("/preview/{key}", guard(preview_start))
    a.router.add_delete("/preview/{key}", guard(preview_stop))
    a.router.add_post("/backuptest/{key}", guard(backuptest))
    a.router.add_get("/health", health)
    return a


def main():
    web.run_app(app(), port=8099, print=None)


if __name__ == "__main__":
    main()
