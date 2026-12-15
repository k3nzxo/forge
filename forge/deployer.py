"""Deployer: führt auf Anfrage von Forge den Deploy-Befehl eines Projekts aus und schickt die Ausgabe live zurück.

Läuft in einem eigenen Container mit Docker-Zugriff (nicht im Bot). Nur aus dem internen Docker-Netz erreichbar,
jede Anfrage braucht DEPLOY_SECRET. Pro Projekt nur der Befehl aus projects.json, nie etwas anderes."""
import asyncio
import hmac
import json
import os

from aiohttp import web

SECRET = os.environ.get("DEPLOY_SECRET", "")
with open(os.environ.get("PROJECTS_PATH", "/projects.json"), encoding="utf-8") as f:
    PROJECTS = {p["key"]: p["deploy"] for p in json.load(f) if p.get("deploy")}
LOCK = asyncio.Lock()


async def deploy(req: web.Request) -> web.StreamResponse:
    if not SECRET or not hmac.compare_digest(req.headers.get("X-Forge-Secret", ""), SECRET):
        return web.Response(status=403, text="nein")
    d = PROJECTS.get(req.match_info["key"])
    if not d:
        return web.Response(status=404, text="unbekanntes Projekt")
    if LOCK.locked():
        return web.Response(status=409, text="es läuft schon ein Deploy")
    async with LOCK:
        resp = web.StreamResponse(headers={"Content-Type": "text/plain; charset=utf-8"})
        await resp.prepare(req)
        proc = await asyncio.create_subprocess_shell(d["cmd"], cwd=os.path.expanduser(d["dir"]),
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        async for line in proc.stdout:
            try:
                await resp.write(line)
            except ConnectionResetError:
                pass                       # Forge ist weg (z. B. weil Forge selbst neu startet): trotzdem fertig machen
        code = await proc.wait()
        try:
            await resp.write(f"\n__EXIT__ {code}\n".encode())
            await resp.write_eof()
        except ConnectionResetError:
            pass
        return resp


async def health(_req: web.Request) -> web.Response:
    return web.json_response({"ok": True, "projects": sorted(PROJECTS), "busy": LOCK.locked()})


def main():
    app = web.Application()
    app.router.add_post("/deploy/{key}", deploy)
    app.router.add_get("/health", health)
    web.run_app(app, port=8099, print=None)


if __name__ == "__main__":
    main()
