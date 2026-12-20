"""Deployer: the only part of Forge with Docker access. Runs on request from the bot and streams the output back.

Only reachable from the internal Docker network, every request needs DEPLOY_SECRET. What it can do, per project:
- deploy: the command from the bundled projects.json (trusted, from the repo); projects added from Discord only get
  the fixed template `git pull --ff-only && docker compose up -d --build` in a folder of the home directory
- restart: `docker compose restart <service>` for a service of that project
- head: the commit the server folder is on
- preview: build and start / stop the preview stack from previews/<key>.yml for a job's worktree
- backuptest: restore the newest backup into a throwaway database and report the tables
- dump / restore: database snapshot before a deploy (data/predeploy), and putting one back (owner confirms twice)
- hostinfo: pending OS updates and whether a reboot is needed (read only)
- offsite: encrypted copy of the backups to a second provider with restic (only when configured)
- shots: screenshots of live and preview pages with a throwaway Chromium
- slowq: the slowest database queries (pg_stat_statements, read only)"""
import asyncio
import hmac
import json
import os
import re
import secrets
import time

from aiohttp import web

SECRET = os.environ.get("DEPLOY_SECRET", "")
FORGE_DIR = os.environ.get("FORGE_DIR", os.path.expanduser("~/forge"))
BUNDLED = os.environ.get("PROJECTS_PATH", os.path.join(FORGE_DIR, "projects.json"))
DYNAMIC = os.path.join(FORGE_DIR, "data", "projects.json")
LOCK = asyncio.Lock()
SERVICE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")
FOLDER = re.compile(r"^~/[A-Za-z0-9._-]{1,60}$")
TEMPLATE_CMD = "git pull --ff-only && docker compose up -d --build"
PREDEPLOY = os.path.join(FORGE_DIR, "data", "predeploy")
DUMP_NAME = re.compile(r"^[a-z0-9-]+-\d{8}-\d{6}-[a-z0-9]{1,12}\.dump$")
KEEP_DUMPS = 12
PLAYWRIGHT = os.environ.get("PLAYWRIGHT_IMAGE", "mcr.microsoft.com/playwright/python:v1.49.1-noble")
RESTIC = os.environ.get("RESTIC_IMAGE", "restic/restic:0.17.3")
OFFSITE_ENV = ("RESTIC_REPOSITORY", "RESTIC_PASSWORD", "B2_ACCOUNT_ID", "B2_ACCOUNT_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")


def projects() -> dict:
    """Read on every request, so projects added from Discord work without a restart."""
    out = {}
    try:
        with open(BUNDLED, encoding="utf-8") as f:
            for p in json.load(f):
                out[p["key"]] = dict(p, trusted=True)          # also watch-only projects (backups, offsite)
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
    if not p.get("deploy"):
        return web.Response(status=404, text="no deploy configured for this project")
    return await locked(req, lambda: stream(req, p["deploy"]["cmd"], shell=True, cwd=folder(p)))


async def services(cwd: str) -> list:
    proc = await asyncio.create_subprocess_exec("docker", "compose", "config", "--services", cwd=cwd,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    return out.decode().split()


async def restart(req: web.Request, p: dict):
    if not p.get("deploy"):
        return web.Response(status=404, text="no deploy configured for this project")
    svc = req.match_info["service"]
    if not SERVICE.match(svc) or svc not in await services(folder(p)):
        return web.Response(status=404, text="unknown service")
    return await locked(req, lambda: stream(req, "docker", "compose", "restart", svc, cwd=folder(p)))


async def head(req: web.Request, p: dict):
    if not p.get("deploy"):
        return web.json_response({"sha": None})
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
    if not p.get("trusted") or not src or not os.path.exists(script):
        return web.Response(status=404, text="no backups configured for this project")
    src = os.path.expanduser(src)
    return await locked(req, lambda: stream(req, "docker", "run", "--rm", "--network", "none", "--memory", "512m",
                                            # src is a path on the host and may not exist in here; --mount fails when it is missing there
                                            "--mount", f"type=bind,source={src},target=/b,readonly",
                                            "-v", f"{script}:/t.sh:ro", "postgres:16-alpine", "sh", "/t.sh"))


def db_cfg(p: dict):
    d = p.get("db") or {}
    ok = p.get("trusted") and all(SERVICE.match(str(d.get(k, ""))) for k in ("container", "user", "name"))
    return d if ok else None


async def dump(req: web.Request, p: dict):
    d = db_cfg(p)
    if not d:
        return web.Response(status=404, text="no database configured for this project")
    tag = str((await req.json()).get("tag", "manual")).lower()
    if not re.fullmatch(r"[a-z0-9]{1,12}", tag):
        return web.Response(status=400, text="bad tag")
    os.makedirs(PREDEPLOY, exist_ok=True)
    name = f"{p['key']}-{time.strftime('%Y%m%d-%H%M%S')}-{tag}.dump"
    path = os.path.join(PREDEPLOY, name)
    mine = sorted(f for f in os.listdir(PREDEPLOY) if f.startswith(p["key"] + "-") and DUMP_NAME.match(f))
    old = " ".join(f"'{os.path.join(PREDEPLOY, f)}'" for f in mine[:-(KEEP_DUMPS - 1)]) if len(mine) >= KEEP_DUMPS else ""
    cmd = (f"docker exec {d['container']} pg_dump -U {d['user']} -Fc {d['name']} > '{path}.tmp' && mv '{path}.tmp' '{path}' "
           f"&& echo DUMP {name} $(stat -c %s '{path}')" + (f" && rm -f {old}" if old else "") + f" || {{ rm -f '{path}.tmp'; exit 1; }}")
    return await locked(req, lambda: stream(req, cmd, shell=True, cwd=FORGE_DIR))


async def dumps(req: web.Request, p: dict):
    os.makedirs(PREDEPLOY, exist_ok=True)
    out = [{"file": f, "size": os.path.getsize(os.path.join(PREDEPLOY, f)), "at": os.path.getmtime(os.path.join(PREDEPLOY, f))}
           for f in sorted(os.listdir(PREDEPLOY)) if f.startswith(p["key"] + "-") and DUMP_NAME.match(f)]
    return web.json_response(out)


async def restore(req: web.Request, p: dict):
    d = db_cfg(p)
    name = str((await req.json()).get("file", ""))
    path = os.path.join(PREDEPLOY, name)
    if not d or not DUMP_NAME.match(name) or not name.startswith(p["key"] + "-") or not os.path.isfile(path):
        return web.Response(status=404, text="unknown dump")
    safety = os.path.join(PREDEPLOY, f"{p['key']}-{time.strftime('%Y%m%d-%H%M%S')}-before.dump")
    cmd = (f"echo 'Safety copy of the current data first …' && "
           f"docker exec {d['container']} pg_dump -U {d['user']} -Fc {d['name']} > '{safety}' && echo DUMP $(basename '{safety}') && "
           f"echo 'Restoring {name} …' && "
           f"docker exec -i {d['container']} pg_restore -U {d['user']} -d {d['name']} --clean --if-exists --no-owner --no-acl "
           f"--single-transaction --exit-on-error < '{path}' && echo RESTORE_OK")
    return await locked(req, lambda: stream(req, cmd, shell=True, cwd=FORGE_DIR))


async def hostinfo(req: web.Request) -> web.Response:
    if not authorized(req):
        return web.Response(status=403, text="forbidden")
    proc = await asyncio.create_subprocess_exec(
        "docker", "run", "--rm", "--network", "none", "--memory", "64m",
        "-v", "/var/lib/update-notifier:/u:ro", "-v", "/run:/r:ro", "-v", "/etc/os-release:/os:ro", "alpine:3.20", "sh", "-c",
        "cat /u/updates-available 2>/dev/null; echo '@@REBOOT'; cat /r/reboot-required.pkgs 2>/dev/null; "
        "test -f /r/reboot-required && echo REBOOT_REQUIRED; echo '@@OS'; grep PRETTY_NAME /os; uname -r",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate()
    return web.json_response(parse_hostinfo(out.decode("utf-8", "replace")))


def parse_hostinfo(text: str) -> dict:
    upd, _, rest = text.partition("@@REBOOT")
    rb, _, os_ = rest.partition("@@OS")
    m = re.search(r"(\d+) updates? can be applied", upd)
    sec = re.search(r"(\d+) of these updates? (?:is a|are) (?:standard )?security", upd)
    pkgs = sorted({x.strip() for x in rb.splitlines() if x.strip() and x.strip() != "REBOOT_REQUIRED"})
    name = re.search(r'PRETTY_NAME="?([^"\n]+)', os_)
    lines = [x.strip() for x in os_.splitlines() if x.strip() and "PRETTY_NAME" not in x]
    return {"updates": int(m.group(1)) if m else 0, "security": int(sec.group(1)) if sec else 0, "reboot": "REBOOT_REQUIRED" in rb,
            "reboot_pkgs": pkgs, "os": name.group(1) if name else "", "kernel": lines[-1] if lines else ""}


async def offsite(req: web.Request, p: dict):
    src = (p.get("preview") or {}).get("backups_host") or p.get("backups_host")
    if not p.get("trusted") or not src or not os.environ.get("RESTIC_REPOSITORY") or not os.environ.get("RESTIC_PASSWORD"):
        return web.Response(status=404, text="offsite backup not configured")
    src = os.path.expanduser(src)
    cache = os.path.join(FORGE_DIR, "data", "restic-cache")
    os.makedirs(cache, exist_ok=True)
    envs = [x for k in OFFSITE_ENV if os.environ.get(k) for x in ("-e", k)]
    script = ("restic cat config >/dev/null 2>&1 || restic init; "
              f"restic backup --host forge --tag {p['key']} /data/{p['key']} && "
              f"restic forget --host forge --tag {p['key']} --keep-daily 7 --keep-weekly 8 --keep-monthly 12 --prune && "
              f"restic snapshots --host forge --tag {p['key']} --latest 1 --compact && echo OFFSITE_OK")
    return await locked(req, lambda: stream(req, "docker", "run", "--rm", "--memory", "512m", *envs, "-e", "RESTIC_CACHE_DIR=/cache",
                                            "-v", f"{src}:/data/{p['key']}:ro", "-v", f"{cache}:/cache", "--entrypoint", "sh", RESTIC,
                                            "-c", script))


async def shots(req: web.Request, p: dict):
    body = await req.json()
    job = str(body.get("job", ""))
    pages = [x for x in body.get("pages", []) if isinstance(x, str) and re.fullmatch(r"/[A-Za-z0-9/_.\-]*", x)][:5]
    cfg = p.get("preview") or {}
    if not p.get("trusted") or not cfg.get("host") or not job.isdigit() or not pages or not p.get("site"):
        return web.Response(status=404, text="no screenshots for this project")
    out = os.path.join(FORGE_DIR, "work", "shots", job)
    os.makedirs(out, exist_ok=True)
    script = os.path.join(FORGE_DIR, "scripts", "shots.py")
    targets = json.dumps({"live": p["site"].rstrip("/"), "preview": cfg.get("upstream", "http://juiced-preview-web:80"), "pages": pages})
    return await locked(req, lambda: stream(req, "docker", "run", "--rm", "--network", cfg.get("network", "juiced_edge"), "--memory", "1g",
                                            "--user", "1000:1000", "-e", "HOME=/tmp", "--ipc", "host", "-v", f"{out}:/out",
                                            "-v", f"{script}:/shots.py:ro", PLAYWRIGHT, "python3", "/shots.py", targets))


async def slowq(req: web.Request, p: dict):
    d = db_cfg(p)
    if not d:
        return web.Response(status=404, text="no database configured for this project")
    sql = ("select round(total_exec_time)::bigint, calls, round(mean_exec_time::numeric, 1), rows, "
           "regexp_replace(left(query, 400), '\\s+', ' ', 'g') from pg_stat_statements "
           "where query not ilike '%pg_stat_statements%' order by total_exec_time desc limit 8")
    proc = await asyncio.create_subprocess_exec(
        "docker", "exec", d["container"], "psql", "-U", d["user"], "-d", d["name"], "-At", "-F", "\t", "-v", "ON_ERROR_STOP=1",
        "-c", "set default_transaction_read_only = on", "-c", sql, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate()
    text = out.decode("utf-8", "replace")
    if proc.returncode:
        return web.json_response({"error": text.strip()[-300:]})
    rows = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) == 5 and parts[0].isdigit():
            rows.append({"total_ms": int(parts[0]), "calls": int(parts[1]), "mean_ms": float(parts[2]), "rows": int(parts[3]), "query": parts[4]})
    return web.json_response({"rows": rows})


REBUILD_NAME = "forge-rebuild"
REBUILD_SCRIPT = """sleep 5
cd "$FORGE_DIR" || exit 1
{ echo "started $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  git pull --ff-only && docker compose build && docker compose up -d --remove-orphans
  echo "__EXIT__ $?"
} > data/rebuild.log 2>&1"""


async def own_image() -> str:
    proc = await asyncio.create_subprocess_exec("docker", "inspect", "-f", "{{.Config.Image}}", os.environ.get("HOSTNAME", ""),
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    return out.decode().strip() or "forge-deployer"


async def rebuild(req: web.Request) -> web.StreamResponse:
    """Rebuild all of Forge, the deployer included. The deployer cannot replace itself while it runs the command, so a
    throwaway helper container (same image) does it: it outlives the deployer's restart and removes itself afterwards.
    The result lands in data/rebuild.log, Forge reports it when it is back."""
    if not authorized(req):
        return web.Response(status=403, text="forbidden")
    home = os.environ.get("HOME", "")
    uid, gid = getattr(os, "getuid", lambda: 1000)(), getattr(os, "getgid", lambda: 1000)()
    docker_gid = str(next((g for g in getattr(os, "getgroups", lambda: [])() if g != gid), gid))
    cmd = ["docker", "run", "-d", "--rm", "--name", REBUILD_NAME, "--memory", "1g", "--user", f"{uid}:{gid}",
           "--group-add", docker_gid, "-e", f"HOME={home}", "-e", f"FORGE_DIR={FORGE_DIR}", "-e", f"PWD={FORGE_DIR}",
           "-v", "/var/run/docker.sock:/var/run/docker.sock", "-v", f"{home}:{home}", "-w", FORGE_DIR,
           "--entrypoint", "sh", await own_image(), "-c", REBUILD_SCRIPT]
    try:
        os.remove(os.path.join(FORGE_DIR, "data", "rebuild.log"))
    except OSError:
        pass
    return await locked(req, lambda: stream(req, *cmd, cwd=FORGE_DIR))


# every deploy leaves build cache behind; without this the server disk fills up by itself (about 0.7 GB a day)
PRUNE_CMD = ("docker builder prune -f --filter until=168h | tail -n 1; "     # cache from the last 7 days stays: builds stay fast
             "docker image prune -f | tail -n 1")                              # only images no tag points to any more


async def dockerprune(req: web.Request) -> web.StreamResponse:
    if not authorized(req):
        return web.Response(status=403, text="forbidden")
    return await locked(req, lambda: stream(req, PRUNE_CMD, shell=True, cwd=FORGE_DIR))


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
    a.router.add_post("/dump/{key}", guard(dump))
    a.router.add_get("/dumps/{key}", guard(dumps))
    a.router.add_post("/restore/{key}", guard(restore))
    a.router.add_post("/offsite/{key}", guard(offsite))
    a.router.add_post("/shots/{key}", guard(shots))
    a.router.add_get("/slowq/{key}", guard(slowq))
    a.router.add_get("/hostinfo", hostinfo)
    a.router.add_post("/rebuild", rebuild)
    a.router.add_post("/dockerprune", dockerprune)
    a.router.add_get("/health", health)
    return a


def main():
    web.run_app(app(), port=8099, print=None)


if __name__ == "__main__":
    main()
