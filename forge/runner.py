"""Runner: runs Claude Code for the workshop in its own container.

The worker container only has the Claude access and the job folders. No Discord, GitHub or deploy keys, no Docker,
no way to reach the deployer. The bot sends the command line, the runner streams the output back line by line.
Only `claude` can be started, only inside /work/jobs/<number>."""
import asyncio
import hmac
import json
import os
import re
import signal

from aiohttp import web

from . import look

WORK = os.environ.get("WORK_DIR", "/work")
SECRET = os.environ.get("RUNNER_SECRET", "")
CWD = re.compile(r"^/work/jobs/\d+$")
RUNNING: dict = {}


def authorized(req: web.Request) -> bool:
    return bool(SECRET) and hmac.compare_digest(req.headers.get("X-Forge-Secret", ""), SECRET)


async def run(req: web.Request) -> web.StreamResponse:
    if not authorized(req):
        return web.Response(status=403, text="forbidden")
    body = await req.json()
    args, cwd, job = body.get("args") or [], body.get("cwd", ""), str(body.get("job", ""))
    if not args or args[0] != "claude" or not CWD.match(cwd) or not os.path.isdir(cwd) or not job.isdigit():
        return web.Response(status=400, text="bad request")
    env = {k: v for k, v in os.environ.items() if k not in ("RUNNER_SECRET",)}
    env["CI"] = "1"
    env["FORGE_JOB"], env["FORGE_PROJECT"] = job, re.sub(r"[^a-z0-9_-]", "", str(body.get("project", "")))
    proc = await asyncio.create_subprocess_exec(*args, cwd=cwd, env=env, limit=32 * 1024 * 1024, start_new_session=True,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    RUNNING[job] = proc
    resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
    await resp.prepare(req)
    err: list = []

    async def read_err():
        async for line in proc.stderr:
            err.append(line.decode("utf-8", "replace").rstrip())
            del err[:-20]
    et = asyncio.create_task(read_err())
    try:
        async for line in proc.stdout:
            await resp.write(line)
        await proc.wait()
    except (ConnectionResetError, asyncio.CancelledError):
        kill(proc)
        raise
    finally:
        RUNNING.pop(job, None)
        await asyncio.wait([et], timeout=2)
        await asyncio.to_thread(look.down, cwd)          # dev servers the worker started with `look up`
    await resp.write(json.dumps({"type": "__exit__", "code": proc.returncode, "stderr": err}).encode() + b"\n")
    await resp.write_eof()
    return resp


def kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


async def stop(req: web.Request) -> web.Response:
    if not authorized(req):
        return web.Response(status=403, text="forbidden")
    proc = RUNNING.get(req.match_info["job"])
    if proc:
        kill(proc)
    return web.json_response({"stopped": bool(proc)})


async def health(_req) -> web.Response:
    return web.json_response({"ok": True, "running": sorted(RUNNING),
                              "claude": bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY"))})


def app() -> web.Application:
    a = web.Application()
    a.router.add_post("/run", run)
    a.router.add_post("/stop/{job}", stop)
    a.router.add_get("/health", health)
    return a


def main():
    from .werkstatt import Werkstatt
    Werkstatt.ensure_settings()
    web.run_app(app(), port=8098, print=None)


if __name__ == "__main__":
    main()
