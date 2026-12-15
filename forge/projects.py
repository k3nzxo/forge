"""Project list: the bundled projects.json (from the repo, trusted) plus projects added from Discord (data/projects.json).

Projects added from Discord never bring their own shell command: the deployer only runs a fixed template for them."""
import json
import os
import re
from typing import List, Optional

KEY = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
REPO = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")
FOLDER = re.compile(r"^~/[A-Za-z0-9._-]{1,60}$")
URL = re.compile(r"^https://[A-Za-z0-9.-]+(?::\d+)?(/[^\s]*)?$")
TEMPLATE_CMD = "git pull --ff-only && docker compose up -d --build"
EMOJIS = ["🌐", "🧪", "🎮", "📦", "🛰️", "🎨", "🧩", "🪐"]


def load(bundled: str, dynamic: str) -> List[dict]:
    with open(bundled, encoding="utf-8") as f:
        out = json.load(f)
    keys = {p["key"] for p in out}
    for p in read_dynamic(dynamic):
        if p.get("key") not in keys:
            p["added"] = True
            out.append(p)
    return out


def read_dynamic(path: str) -> List[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return [sanitize(p) for p in data if isinstance(p, dict) and KEY.match(str(p.get("key", "")))]
    except (OSError, ValueError):
        return []


def save_dynamic(path: str, projects: List[dict]):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump([{k: v for k, v in p.items() if k != "added"} for p in projects], f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def sanitize(p: dict) -> dict:
    """Only what a project added from Discord may have. The deploy command is always the template."""
    out = {k: p[k] for k in ("key", "name", "title", "emoji", "repo", "branch", "site", "health", "rules", "pages") if k in p}
    if p.get("folder") and FOLDER.match(p["folder"]):
        out["folder"] = p["folder"]
        out["compose"] = re.sub(r"[^a-z0-9_-]", "", p["folder"][2:].lower())
        out["deploy"] = {"dir": p["folder"], "cmd": TEMPLATE_CMD}
    return out


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30].strip("-")


def new(name: str, repo: str, site: str = "", folder: str = "", rules: str = "", taken: Optional[set] = None) -> dict:
    """Validated project from the /project form. Raises ValueError with a readable message."""
    name = name.strip()
    key = slug(name)
    if not key or not KEY.match(key):
        raise ValueError("The name needs letters or digits.")
    if taken and key in taken:
        raise ValueError(f"There is already a project called `{key}`.")
    repo = repo.strip().removeprefix("https://github.com/").strip("/")
    if not REPO.match(repo):
        raise ValueError("GitHub repo must look like `owner/name`.")
    site = site.strip().rstrip("/")
    if site and not site.startswith("http"):
        site = "https://" + site
    if site and not URL.match(site):
        raise ValueError("The site must be an https:// address.")
    folder = folder.strip()
    if folder and not folder.startswith("~/"):
        folder = "~/" + folder.lstrip("/")
    if folder and not FOLDER.match(folder):
        raise ValueError("The server folder must be a folder in your home, e.g. `~/mysite`.")
    p = {"key": key, "name": name.upper(), "title": name, "emoji": EMOJIS[sum(map(ord, key)) % len(EMOJIS)], "repo": repo,
         "branch": "main", "rules": rules.strip() or f"Project {name}. Keep the existing style. Run the tests if there are any."}
    if site:
        p["site"], p["health"] = site, site
    if folder:
        p["folder"] = folder
    return sanitize(p)
