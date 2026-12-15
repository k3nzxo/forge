"""look: a real browser for the Forge worker.

`look up` starts the project of the current job locally inside the worker container (its own database with demo data,
nothing live is touched), `look shot` opens a page in headless Chromium, does clicks and typing, saves a screenshot
and prints JavaScript errors and failed requests. Claude opens the PNG with its Read tool and sees the page.
Screenshots named before-* / after-* are posted in the job thread by Forge.

    look up                                  start (first time per dependency set: a few minutes)
    look shot /en/app/#/vods --out before-vods
    look shot /en/app/#/vods --mobile --click "text=Uploaded by" --wait 300 --out after-vods-mobile
    look shot /en/ --as guest --full         not logged in, whole page
    look shot /en/app/ --as Ash:vice:healer  logged in as someone else (name:rank:coach roles)
    look shot /en/app/ --js "document.title"
    look logs [api|web]                      last lines of the dev servers
    look down                                stop the dev servers
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from typing import Dict, List, Optional

WORK = os.environ.get("WORK_DIR", "/work")
CACHE = os.path.join(WORK, ".cache")
PROJECTS = os.environ.get("FORGE_PROJECTS", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "projects.json"))
JOB_DIR = re.compile(r"^(/work/jobs/\d+)(/|$)")
SIZES = {"desktop": (1280, 800), "mobile": (390, 844)}


def die(msg: str):
    print(f"look: {msg}", file=sys.stderr)
    sys.exit(1)


def job_root(cwd: Optional[str] = None) -> str:
    m = JOB_DIR.match((cwd or os.getcwd()).replace("\\", "/"))
    if not m:
        die("run this inside the job folder (/work/jobs/<number>)")
    return m.group(1)


def side(root: str, what: str) -> str:
    """Folders next to the job folder (not in git): <root>-dev, <root>-shots."""
    d = f"{root}-{what}"
    os.makedirs(d, exist_ok=True)
    return d


def project(key: Optional[str] = None) -> dict:
    key = key or os.environ.get("FORGE_PROJECT", "")
    with open(PROJECTS, encoding="utf-8") as f:
        for p in json.load(f):
            if p["key"] == key:
                if not p.get("dev"):
                    die(f"project {key} has no local dev setup")
                return p
    die(f"unknown project {key!r} (FORGE_PROJECT not set?)")


def fill(s: str, ctx: Dict[str, str]) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: ctx.get(m.group(1), m.group(0)), s)


def digest(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()[:12]


def run(cmd: List[str], cwd: str, env: Optional[dict] = None, quiet: bool = True):
    r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=quiet, text=True)
    if r.returncode:
        die(f"{' '.join(cmd)} failed:\n{(r.stdout or '')[-1500:]}{(r.stderr or '')[-1500:]}")


def python_env(root: str, req: str) -> str:
    """A venv for the requirements file, shared by all jobs with the same file (cached in /work/.cache)."""
    path = os.path.join(root, req)
    venv = os.path.join(CACHE, f"venv-{digest(path)}")
    if not os.path.exists(os.path.join(venv, ".ok")):
        print(f"· installing Python packages ({req}) …", flush=True)
        shutil.rmtree(venv, ignore_errors=True)
        run([sys.executable, "-m", "venv", venv], cwd=root)
        run([os.path.join(venv, "bin", "pip"), "install", "-q", "--disable-pip-version-check", "-r", path], cwd=root)
        open(os.path.join(venv, ".ok"), "w").close()
    return venv


def node_modules(root: str, sub: str):
    """node_modules for the lock file: installed once in the cache, hard-linked into the job (fast, no extra space)."""
    web = os.path.join(root, sub)
    if os.path.isdir(os.path.join(web, "node_modules")):
        return
    lock = os.path.join(web, "package-lock.json")
    cached = os.path.join(CACHE, f"node-{digest(lock)}")
    if not os.path.exists(os.path.join(cached, ".ok")):
        print(f"· installing npm packages ({sub}) …", flush=True)
        shutil.rmtree(cached, ignore_errors=True)
        os.makedirs(cached)
        for f in ("package.json", "package-lock.json"):
            shutil.copy(os.path.join(web, f), cached)
        run(["npm", "ci", "--no-audit", "--no-fund", "--loglevel=error", f"--cache={CACHE}/npm"], cwd=cached)
        open(os.path.join(cached, ".ok"), "w").close()
    run(["cp", "-al", os.path.join(cached, "node_modules"), os.path.join(web, "node_modules")], cwd=root)


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def pids_file(root: str) -> str:
    return os.path.join(side(root, "dev"), "pids.json")


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def up(root: str, p: dict):
    dev = p["dev"]
    ddir = side(root, "dev")
    ctx = {"root": root, "dev": ddir}
    env = {**os.environ, **{k: fill(str(v), ctx) for k, v in (dev.get("env") or {}).items()}}
    if dev.get("python"):
        venv = python_env(root, dev["python"])
        env["PATH"] = f"{venv}/bin:{env['PATH']}"
        env["VIRTUAL_ENV"] = venv
    for sub in dev.get("node") or []:
        node_modules(root, sub)
    running = {}
    if os.path.exists(pids_file(root)):
        with open(pids_file(root)) as f:
            running = {k: v for k, v in json.load(f).items() if alive(v)}
    for proc in dev["procs"]:
        if proc["name"] in running or port_open(proc["port"]):
            continue
        if proc.get("before") and not os.path.exists(os.path.join(ddir, f".{proc['name']}-ready")):
            print(f"· {proc['name']}: preparing …", flush=True)
            run(["sh", "-c", fill(proc["before"], ctx)], cwd=os.path.join(root, proc.get("cwd", ".")), env=env, quiet=False)
            open(os.path.join(ddir, f".{proc['name']}-ready"), "w").close()
        out = open(os.path.join(ddir, f"{proc['name']}.log"), "ab")
        pr = subprocess.Popen(["sh", "-c", fill(proc["cmd"], ctx)], cwd=os.path.join(root, proc.get("cwd", ".")), env=env,
                              stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        running[proc["name"]] = pr.pid
        with open(pids_file(root), "w") as f:
            json.dump(running, f)
    t0 = time.time()
    for proc in dev["procs"]:
        while not port_open(proc["port"]):
            pid = running.get(proc["name"])
            if pid and not alive(pid) or time.time() - t0 > 180:
                print(tail(root, proc["name"], 30), file=sys.stderr)
                die(f"{proc['name']} did not start (log above)")
            time.sleep(0.5)
    print(f"✓ running at {dev['url']} · logged in as tester (developer) by default\n"
          f"  demo people: {', '.join(dev.get('people') or [])}\n"
          "  next: look shot <path> --out before-<name>   (then open the PNG with Read)")


def down(root: str) -> int:
    path = f"{root}-dev/pids.json"
    if not os.path.exists(path):
        return 0
    with open(path) as f:
        pids = json.load(f)
    for pid in pids.values():
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 5
    while time.time() < deadline and any(alive(p) for p in pids.values()):
        time.sleep(0.2)
    for pid in pids.values():
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
    os.remove(path)
    return len(pids)


def tail(root: str, name: str, n: int = 40) -> str:
    path = f"{root}-dev/{name}.log"
    if not os.path.exists(path):
        return f"(no log for {name})"
    with open(path, "rb") as f:
        f.seek(max(0, os.path.getsize(path) - 64000))
        return "\n".join(f.read().decode("utf-8", "replace").splitlines()[-n:])


class Step(argparse.Action):
    """Keeps --click/--hover/--type/... in the order they were given."""

    def __call__(self, parser, ns, value, option=None):
        ns.steps = (getattr(ns, "steps", None) or []) + [(self.dest, value)]


def shot(root: str, p: dict, a):
    from playwright.sync_api import sync_playwright

    dev = p["dev"]
    if not port_open(dev["procs"][-1]["port"]):
        die("the site is not running: `look up` first")
    base = dev["url"].rstrip("/")
    w, h = SIZES["mobile" if a.mobile else "desktop"]
    if a.size:
        w, h = (int(x) for x in a.size.lower().split("x"))
    name = re.sub(r"[^\w.-]+", "-", a.out or f"shot-{time.strftime('%H%M%S')}").strip("-")
    out = os.path.join(side(root, "shots"), name if name.endswith(".png") else f"{name}.png")
    errors: List[str] = []
    failed: List[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--disable-dev-shm-usage"])
        ctx = browser.new_context(viewport={"width": w, "height": h}, device_scale_factor=1, is_mobile=a.mobile,
                                  has_touch=a.mobile, color_scheme=a.scheme, locale="en-US")
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(
            "pageerror: " + ((getattr(e, "stack", "") or str(e)).replace(base, "")[:900])))
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text[:300]}") if m.type == "error" else None)
        page.on("response", lambda r: failed.append(f"{r.status} {r.request.method} {r.url[len(base):] if r.url.startswith(base) else r.url}")
                if r.status >= 400 else None)
        if a.who != "guest":
            n, _, rest = a.who.partition(":")
            rank, _, coach = rest.partition(":")
            page.goto(f"{base}{fill(dev['login'], {'name': n, 'rank': rank or 'developer', 'coach': coach})}",
                      wait_until="domcontentloaded", timeout=60000)
        page.goto(base + (a.path if a.path.startswith("/") else "/" + a.path), wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(500)
        result = None
        for kind, val in getattr(a, "steps", None) or []:
            try:
                if kind == "click":
                    page.locator(val).first.click(timeout=8000)
                elif kind == "hover":
                    page.locator(val).first.hover(timeout=8000)
                elif kind == "fill":
                    sel, _, text = val.partition("=")
                    page.locator(sel).first.fill(text, timeout=8000)
                elif kind == "press":
                    page.keyboard.press(val)
                elif kind == "scroll":
                    page.locator(val).first.scroll_into_view_if_needed(timeout=8000)
                elif kind == "wait":
                    if val.isdigit():
                        page.wait_for_timeout(int(val))
                    else:
                        page.locator(val).first.wait_for(timeout=10000)
                elif kind == "js":
                    result = page.evaluate(val)
                page.wait_for_timeout(250)
            except Exception as e:
                errors.append(f"step --{kind} {val!r} failed: {str(e).splitlines()[0][:200]}")
        page.screenshot(path=out, full_page=a.full, animations="disabled")
        url = page.url
        browser.close()
    print(f"saved {out}  ({w}x{h}{', full page' if a.full else ''}) · open it with Read to look at it")
    print(f"url: {url}")
    if result is not None:
        print("js:", json.dumps(result, ensure_ascii=False, default=str)[:3000])
    print("errors:", "none" if not errors else "")
    for e in errors[:15]:
        print("  ", e)
    if failed:
        print("failed requests:")
        for f in failed[:15]:
            print("  ", f)


def main(argv: Optional[List[str]] = None):
    ap = argparse.ArgumentParser(prog="look", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("up", help="start the project locally")
    sub.add_parser("down", help="stop it")
    lg = sub.add_parser("logs", help="dev server logs")
    lg.add_argument("name", nargs="?")
    s = sub.add_parser("shot", help="screenshot a page")
    s.add_argument("path")
    s.add_argument("--out", help="file name; before-* / after-* are posted in the thread")
    s.add_argument("--mobile", action="store_true", help="390x844 phone with touch")
    s.add_argument("--size", help="e.g. 1024x768")
    s.add_argument("--full", action="store_true", help="whole page instead of the viewport")
    s.add_argument("--dark", dest="scheme", action="store_const", const="dark", default=None)
    s.add_argument("--light", dest="scheme", action="store_const", const="light")
    s.add_argument("--as", dest="who", default="tester", help="guest, or name[:rank[:coach roles]]")
    for k, hlp in (("click", "CSS or text=… selector"), ("hover", "selector"), ("fill", "selector=text"), ("press", "key, e.g. Escape"),
                   ("scroll", "scroll element into view"), ("wait", "milliseconds or selector"), ("js", "JavaScript, result is printed")):
        s.add_argument(f"--{k}", action=Step, help=hlp)
    a = ap.parse_args(argv)
    if a.cmd is None:
        ap.print_help()
        return
    root = job_root()
    if a.cmd == "down":
        print(f"stopped {down(root)} dev servers")
        return
    p = project()
    if a.cmd == "up":
        up(root, p)
    elif a.cmd == "logs":
        for proc in p["dev"]["procs"]:
            if not a.name or a.name == proc["name"]:
                print(f"── {proc['name']} ──\n{tail(root, proc['name'])}")
    elif a.cmd == "shot":
        shot(root, p, a)


if __name__ == "__main__":
    main()
