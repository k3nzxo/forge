"""Preview gate: lets only the owner into the preview site.

Forge writes a fresh random key into data/preview.json for every preview and only shows the link with that key to
the owner in Discord. Opening the link sets a cookie; without the cookie the gate answers 404 to everyone else.
Behind the gate: the preview web container on the juiced_edge network."""
import hmac
import json
import os
import time

import aiohttp
from aiohttp import web

from . import statuspage

STATE = os.environ.get("PREVIEW_STATE", "/data/preview.json")
STATUS = os.environ.get("STATUS_STATE", os.path.join(os.path.dirname(STATE), "status.json"))
COOKIE = "forge_preview"
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
       "host", "content-length"}


def current() -> dict:
    try:
        with open(STATE, encoding="utf-8") as f:
            d = json.load(f)
        return d if d.get("token") and d.get("upstream") and d.get("until", 0) > time.time() else {}
    except (OSError, ValueError):
        return {}


def page(title: str, text: str, status: int = 200) -> web.Response:
    html = (f"<!doctype html><meta name=viewport content='width=device-width'><title>{title}</title>"
            "<body style='background:#0e0f11;color:#f0f1f4;font:16px system-ui;display:grid;place-items:center;height:90vh'>"
            f"<div style='text-align:center'><div style='font-size:42px'>⚒️</div><h2>{title}</h2><p style='color:#969aa3'>{text}</p></div>")
    return web.Response(text=html, content_type="text/html", status=status)


def status_page(req: web.Request) -> web.Response:
    """status.<domain>: the public status page. Nothing else is served on that host."""
    if req.path not in ("/", "/index.html"):
        return page("Not found", "", 404)
    try:
        with open(STATUS, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    return web.Response(text=statuspage.render(data), content_type="text/html", headers={"Cache-Control": "public, max-age=30"})


async def handle(req: web.Request) -> web.StreamResponse:
    if req.host.split(":")[0].startswith("status."):
        return status_page(req)
    if req.path == "/robots.txt":
        return web.Response(text="User-agent: *\nDisallow: /\n")
    st = current()
    if req.path == "/__forge":
        if not st or not hmac.compare_digest(req.query.get("t", ""), st["token"]):
            return page("Link expired", "This preview link is no longer valid. Open a fresh one in Discord.", 403)
        nxt = req.query.get("next", "/")
        resp = web.HTTPFound(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
        resp.set_cookie(COOKIE, st["token"], httponly=True, secure=True, samesite="Lax", max_age=12 * 3600)
        raise resp
    if not st or not hmac.compare_digest(req.cookies.get(COOKIE, ""), st["token"]):
        return page("Not found", "", 404)            # the same for everyone: nothing tells whether a preview is running
    url = st["upstream"].rstrip("/") + req.rel_url.path_qs
    headers = {k: v for k, v in req.headers.items() if k.lower() not in HOP}
    headers["X-Forwarded-Proto"] = "https"
    headers["X-Forwarded-Host"] = req.host
    try:
        async with req.app["session"].request(req.method, url, headers=headers, data=await req.read(), allow_redirects=False,
                                              timeout=aiohttp.ClientTimeout(total=None, sock_read=600)) as r:
            out = web.StreamResponse(status=r.status, headers={k: v for k, v in r.headers.items() if k.lower() not in HOP})
            await out.prepare(req)
            async for chunk in r.content.iter_any():
                await out.write(chunk)
            await out.write_eof()
            return out
    except aiohttp.ClientError:
        return page("Preview is starting", "The preview is still being built or restarted. Try again in a minute.", 502)


async def private(req: web.Request, resp: web.StreamResponse):
    """Never indexed, never cached by proxies, the token never leaks through the Referer header."""
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    resp.headers["Referrer-Policy"] = "no-referrer"
    if req.path == "/__forge" or resp.status >= 400:
        resp.headers["Cache-Control"] = "no-store"


async def session(a: web.Application):
    a["session"] = aiohttp.ClientSession(auto_decompress=False)
    yield
    await a["session"].close()


def app() -> web.Application:
    a = web.Application(client_max_size=1024 ** 3)
    a.cleanup_ctx.append(session)
    a.on_response_prepare.append(private)
    a.router.add_route("*", "/{tail:.*}", handle)
    return a


def main():
    web.run_app(app(), port=8097, print=None)


if __name__ == "__main__":
    main()
