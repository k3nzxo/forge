"""Forge 5: safety net, worker comfort and overview. Mixed into the Forge client like ops.Ops.

- snapshots: database dump before every deploy, restore with two confirmations
- expiry: SSL certificates, domains, storage (with forecast)
- host: pending OS updates and reboots, offsite backup (restic), restart loops
- workers: monthly budget, self-check with screenshots of live vs preview, voice and DM inbox, project memory, job chains,
  thread commands, quick job templates, attachments
- overview: Lighthouse after deploys, public status page, slow queries, visitors (no cookies), monthly report image
- quiet hours: no pings at night except real outages"""
import asyncio
import hashlib
import io
import json
import logging
import os
import re
import shutil
import ssl
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import aiohttp
import discord

from . import charts, docker, panels, ui
from .werkstatt import WORK

log = logging.getLogger("forge")
TZ = ZoneInfo("Europe/Berlin")
CERT_WARN_DAYS, DOMAIN_WARN_DAYS, SPACE_WARN = 14, 30, 0.85
RESTARTS_IN_10_MIN = 3
MAX_ATTACH = 25 * 1024 * 1024
BOT_UA = re.compile(r"bot|crawl|spider|slurp|preview|curl|wget|python|aiohttp|go-http|uptime|monitor|forge|lighthouse|headless", re.I)
QUICK = {
    "bug": ("🐞", "Fix a bug", "Fix this bug:\nWhat happens: \nWhere (page / button): \nWhat should happen instead: \n\n"
                              "If a screenshot is attached, start there. Add a test that would have caught it."),
    "text": ("✏️", "Change a text", "Change this text:\nWhere: \nFrom: \nTo: \n\nKeep all languages in sync."),
    "page": ("📄", "New page", "Add a new page:\nName and URL: \nWhat should be on it: \nWhere it goes in the navigation: \n\n"
                               "Match the style of the existing pages, all languages, mobile first."),
    "design": ("🎨", "Design tweak", "Change the look of:\nWhere: \nWhat should change: \n\nCheck desktop and mobile."),
    "feature": ("✨", "Small feature", "Build this small feature:\nWhat: \nWho uses it (rank): \nDone when: \n\n"
                                       "Keep it small, with tests."),
    "speed": ("⚡", "Make it faster", "Make this faster:\nWhich page or action: \nHow slow it is now: \n\n"
                                      "Measure before and after and tell me the numbers."),
}


def fmt_days(sec: float) -> str:
    d = sec / 86400
    return f"{d:.0f} days" if d >= 2 else ui.dur(max(sec, 0))


def registrable(host: str) -> str:
    return ".".join(host.split(".")[-2:])


async def cert_expiry(host: str) -> Optional[float]:
    try:
        ctx = ssl.create_default_context()
        _, w = await asyncio.wait_for(asyncio.open_connection(host, 443, ssl=ctx, server_hostname=host), 10)
        cert = w.get_extra_info("peercert")
        w.close()
        return ssl.cert_time_to_seconds(cert["notAfter"]) if cert else None
    except Exception as e:
        log.info("cert %s: %s", host, e)
        return None


def forecast(samples: List[list]) -> Optional[float]:
    """samples [[t, used, total]] -> days until full (linear trend over the samples), None if not growing."""
    if len(samples) < 5:
        return None
    t0 = samples[0][0]
    xs = [(s[0] - t0) / 86400 for s in samples]
    ys = [s[1] for s in samples]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    var = sum((x - mx) ** 2 for x in xs)
    if var == 0:
        return None
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var
    if slope <= 0:
        return None
    return (samples[-1][2] - samples[-1][1]) / slope


def parse_access(text: str) -> List[dict]:
    """Caddy JSON access log lines -> [{path, status, method, who, ua}]."""
    out = []
    for line in text.splitlines():
        i = line.find("{")
        if i < 0 or '"http.log.access' not in line:
            continue
        try:
            d = json.loads(line[i:])
        except ValueError:
            continue
        req = d.get("request") or {}
        ua = " ".join((req.get("headers") or {}).get("User-Agent") or [])
        out.append({"path": (req.get("uri") or "").split("?")[0][:120], "status": int(d.get("status") or 0), "method": req.get("method", ""),
                    "who": str(req.get("client_ip") or req.get("remote_ip") or ""), "ua": ua})
    return out


def is_page_view(r: dict) -> bool:
    p = r["path"]
    if r["method"] != "GET" or BOT_UA.search(r["ua"] or "bot") or p.startswith(("/api/", "/_astro/", "/vods/", "/__forge")):
        return False
    last = p.rsplit("/", 1)[-1]
    return "." not in last or last.endswith(".html")


class Extras:
    # ------------------------------------------------------------ quiet hours
    @property
    def quiet(self) -> dict:
        return self.state.data.setdefault("quiet", {"on": True, "from": 23, "to": 8})

    def quiet_now(self) -> bool:
        q = self.quiet
        if not q.get("on"):
            return False
        h, f, t = datetime.now(TZ).hour, q["from"], q["to"]
        return (h >= f or h < t) if f > t else f <= h < t

    # ------------------------------------------------------------ budget
    @property
    def budget(self) -> dict:
        return self.state.data.setdefault("budget", {"mtok": 0})

    def limit(self) -> int:
        return int(float(self.budget.get("mtok") or 0) * 1_000_000)

    def month_cost(self) -> float:
        """Tokens of this month's jobs (name kept from when Forge counted dollars)."""
        start = datetime.now(TZ).replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
        return self.usage(start)[1]

    def over_budget(self) -> bool:
        usd = self.limit()
        return bool(usd) and self.month_cost() >= usd

    def budget_text(self) -> str:
        usd = self.limit()
        cost = self.month_cost()
        if not usd:
            return f"{ui.tok(cost)} tokens this month · no limit set (`/budget`)"
        return f"{ui.tok(cost)} of {ui.tok(usd)} tokens this month `{ui.bar(min(1, cost / usd), 10)}`"

    async def check_budget(self):
        usd = self.limit()
        if not usd:
            return
        month, cost = datetime.now(TZ).strftime("%Y-%m"), self.month_cost()
        for level, text in ((1.0, "reached: routines are paused, new jobs ask first"), (0.8, "80 % used")):
            mark = f"{month}:{level}"
            if cost < usd * level:
                continue
            if mark in self.budget.setdefault("warned", []):
                break                                   # this level (and the lower ones) were already reported
            self.budget["warned"] = [m for m in self.budget["warned"] if m.startswith(month)] + [mark]
            self.state.save()
            await self.alert(discord.Embed(title=f"🪙 Claude token limit {text}", color=ui.YELLOW if level < 1 else ui.RED,
                                           description=self.budget_text() + "\nChange it with `/budget`."), ping=level >= 1)
            break

    # ------------------------------------------------------------ project memory
    def memory(self, key: str) -> List[dict]:
        return self.state.data.setdefault("memory", {}).setdefault(key, [])

    def add_memory(self, key: str, text: str) -> dict:
        mem = self.memory(key)
        n = max((m["id"] for m in mem), default=0) + 1
        item = {"id": n, "text": text.strip()[:400], "at": time.time()}
        mem.append(item)
        del mem[:-40]
        self.state.save()
        return item

    def memory_prompt(self, key: str) -> str:
        mem = self.state.data.get("memory", {}).get(key) or []
        if not mem:
            return ""
        return "Notes from the owner for this project (always follow them):\n" + "\n".join(f"- {m['text']}" for m in mem)

    # ------------------------------------------------------------ attachments and voice
    async def save_attachments(self, folder: str, atts) -> List[str]:
        out = []
        base = os.path.join(WORK, "attachments", re.sub(r"[^a-z0-9-]", "", folder.lower()))
        for n, a in enumerate(list(atts)[:6]):
            if a.size > MAX_ATTACH:
                continue
            name = re.sub(r"[^A-Za-z0-9._-]", "_", a.filename)[-60:] or f"file{n}"
            os.makedirs(base, exist_ok=True)
            path = os.path.join(base, f"{int(time.time())}-{n}-{name}")
            try:
                await a.save(path)
                out.append(path)
            except (discord.HTTPException, OSError) as e:
                log.warning("attachment %s: %s", a.filename, e)
        return out

    @staticmethod
    def is_voice(a) -> bool:
        try:
            if a.is_voice_message():
                return True
        except AttributeError:
            pass
        return (a.content_type or "").startswith("audio/")

    async def transcribe(self, a) -> Optional[str]:
        """Voice message -> text with Whisper (Groq or OpenAI, whichever key is set). None = not configured."""
        if os.environ.get("GROQ_API_KEY"):
            url, key, model = "https://api.groq.com/openai/v1/audio/transcriptions", os.environ["GROQ_API_KEY"], "whisper-large-v3-turbo"
        elif os.environ.get("OPENAI_API_KEY"):
            url, key, model = "https://api.openai.com/v1/audio/transcriptions", os.environ["OPENAI_API_KEY"], "whisper-1"
        else:
            return None
        data = aiohttp.FormData()
        data.add_field("file", await a.read(), filename=a.filename or "voice.ogg", content_type=a.content_type or "audio/ogg")
        data.add_field("model", model)
        data.add_field("response_format", "json")
        async with self.session.post(url, data=data, headers={"Authorization": f"Bearer {key}"},
                                     timeout=aiohttp.ClientTimeout(total=120)) as r:
            if r.status != 200:
                raise RuntimeError(f"transcription failed: {r.status} {(await r.text())[:200]}")
            return ((await r.json()).get("text") or "").strip()

    async def read_message(self, m: discord.Message, folder: str) -> Tuple[str, List[str], Optional[str]]:
        """Text (with voice transcribed), saved files, problem."""
        text, problem = (m.content or "").strip(), None
        voice = [a for a in m.attachments if self.is_voice(a)]
        rest = [a for a in m.attachments if a not in voice]
        if voice:
            try:
                said = await self.transcribe(voice[0])
                if said is None:
                    problem = "Voice messages need `GROQ_API_KEY` or `OPENAI_API_KEY` in Forge's `.env`."
                else:
                    text = (text + "\n" + said).strip()
            except Exception as e:
                problem = f"Could not transcribe the voice message: {e}"
        files = await self.save_attachments(folder, rest) if rest else []
        return text, files, problem

    # ------------------------------------------------------------ DM inbox (phone)
    @property
    def inbox(self) -> Dict[str, dict]:
        return self.state.data.setdefault("inbox", {})

    async def on_dm(self, m: discord.Message):
        text, files, problem = await self.read_message(m, f"inbox-{m.id}")
        if problem and not text:
            await m.reply(f"⚠️ {problem}")
            return
        if not text and not files:
            return
        now = time.time()
        for k in [k for k, v in self.inbox.items() if v["at"] < now - 7 * 86400]:
            self.inbox.pop(k)
        self.inbox[str(m.id)] = {"text": text or "See the attached files.", "files": files, "at": now}
        self.state.save()
        e = discord.Embed(title="📥 What should I do with this?", color=ui.ORANGE,
                          description=(f"> {ui.first_line(text, 900)}" if text else "") + (f"\n📎 {ui.plural(len(files), 'file')}" if files else ""))
        if problem:
            e.set_footer(text=problem[:200])
        v = discord.ui.View(timeout=None)
        for row, p in enumerate(self.code_projects[:4]):
            k = p["key"]
            v.add_item(discord.ui.Button(label=f"Job · {self.title(p)}", emoji="🛠️", style=discord.ButtonStyle.primary,
                                         custom_id=f"forge:inbox:job:{k}:{m.id}", row=row))
            v.add_item(discord.ui.Button(label="Ask", emoji="💬", custom_id=f"forge:inbox:ask:{k}:{m.id}", row=row))
            v.add_item(discord.ui.Button(label="Task", emoji="📋", custom_id=f"forge:inbox:task:{k}:{m.id}", row=row))
        v.add_item(discord.ui.Button(label="General question", emoji="💡", style=discord.ButtonStyle.success,
                                     custom_id=f"forge:inbox:ask:general:{m.id}", row=min(len(self.code_projects), 4)))
        await m.reply(embed=e, view=v)

    async def inbox_button(self, i: discord.Interaction, kind: str, key: str, iid: str):
        item, p = self.inbox.pop(iid, None), self.by_key.get(key)
        if item is None or p is None:
            await i.response.edit_message(content="This was already handled.", embed=None, view=None)
            return
        self.state.save()
        if kind == "task":
            t = self.add_task(key, item["text"], i.user)
            await i.response.edit_message(content=f"📋 Added task **#{t['id']}** to the board of {self.title(p)}.", embed=None, view=None)
            return
        if (prob := self.werkstatt.problem()):
            await i.response.edit_message(content=f"The workshop is not ready: {prob}", embed=None, view=None)
            return
        await i.response.defer()
        job = await self.werkstatt.submit(kind, p, item["text"], i.user, files=item["files"])
        await self.audit(f"📥 {i.user.display_name} started job **#{job['id']}** for {self.title(p)} from a DM · <#{job['thread']}>")
        url = f"https://discord.com/channels/{self.guild.id}/{job['thread']}" if self.guild else None
        v = discord.ui.View()
        if url:
            v.add_item(discord.ui.Button(label=f"Open job #{job['id']}", url=url))
        await i.edit_original_response(content=f"{'🛠️' if kind == 'job' else '💬'} Started job **#{job['id']}** for {self.title(p)}.",
                                       embed=None, view=v)

    # ------------------------------------------------------------ merge / discard / chains
    async def do_merge(self, job: dict, by) -> Tuple[discord.Embed, Optional[discord.ui.View]]:
        sha = await self.werkstatt.merge(job)
        if self.preview.get("job") == job["id"]:
            await self.stop_preview("The pull request was merged.")
        p = self.by_key[job["project"]]
        e = discord.Embed(color=ui.GREEN, title=f"✅ PR #{job['pr']} merged",
                          description=f"`{(sha or '')[:7]}` is now on `{p.get('branch', 'main')}`.")
        v = None
        if p.get("deploy") and self.deployer:
            e.description += "\nDeploy it whenever you are ready."
            v = discord.ui.View(timeout=None)
            v.add_item(discord.ui.Button(label=f"Deploy {self.title(p)}", emoji="🚀", style=discord.ButtonStyle.success,
                                         custom_id=f"forge:deploygo:{p['key']}"))
        await self.audit(f"✅ {by.display_name} merged [PR #{job['pr']}]({job.get('pr_url')}) of job **#{job['id']}** into {self.title(p)}")
        await self.release_chain(job["id"], True)
        self.state.save()
        return e, v

    async def do_drop(self, job: dict, by):
        await self.werkstatt.drop(job)
        if self.preview.get("job") == job["id"]:
            await self.stop_preview("The job was discarded.")
        await self.audit(f"🗑️ {by.display_name} discarded job **#{job['id']}**")
        await self.release_chain(job["id"], False)
        self.state.save()

    async def release_chain(self, jid: str, merged: bool):
        for j in list(self.werkstatt.jobs.values()):
            if j.get("status") != "waiting" or j.get("after") != jid:
                continue
            if merged:
                await self.werkstatt.release(j)
            else:
                j["status"] = "stopped"
                await self.werkstatt.say(j, embed=discord.Embed(color=ui.GREY, title=f"⏹️ Not started: job #{jid} was discarded",
                                                                description="Write in this thread to run it anyway."))
        await self.werkstatt.changed()

    # ------------------------------------------------------------ thread commands
    THREAD_HELP = ("**Commands in a job thread**\n`!merge` merge the pull request · `!drop` discard it · `!stop` stop the worker\n"
                   "`!preview` build the preview · `!links` preview links by DM\n`!next <text>` new job that starts after this one is merged\n"
                   "`!remember <text>` note for all future jobs of this project · `!status`\n"
                   "Anything else you write goes to the worker. Images and voice messages work too.")

    async def thread_command(self, m: discord.Message, job: dict) -> bool:
        text = (m.content or "").strip()
        if not text.startswith("!") or len(text) < 2:
            return False
        cmd, _, rest = text[1:].partition(" ")
        cmd, rest, ch = cmd.lower(), rest.strip(), m.channel
        p = self.by_key[job["project"]]
        if cmd == "merge":
            if job["status"] != "done" or not job.get("pr"):
                await ch.send("Nothing (left) to merge here.")
            else:
                e, v = await self.do_merge(job, m.author)
                await ch.send(embed=e, view=v) if v else await ch.send(embed=e)
                await self.close_thread_later(job)
        elif cmd in ("drop", "discard"):
            if job["status"] in ("merged", "dropped"):
                await ch.send("This job is already closed.")
            else:
                await self.do_drop(job, m.author)
                await ch.send("🗑️ Discarded: PR closed, branch deleted.")
                await self.close_thread_later(job)
        elif cmd == "stop":
            await ch.send("⏹️ Stopping …" if await self.werkstatt.stop(job) else "It is not running right now.")
        elif cmd == "preview":
            if job["status"] != "done" or not p.get("preview"):
                await ch.send("A preview needs an open pull request on a project with previews.")
            else:
                await self.start_preview(job)
        elif cmd == "links":
            if self.preview.get("job") == job["id"]:
                await self.dm_preview_links()
                await ch.send("🔑 Sent to your DMs.")
            else:
                await ch.send("No preview of this job is running.")
        elif cmd == "remember" and rest:
            item = self.add_memory(p["key"], rest)
            await ch.send(f"📌 Noted for every future job on {self.title(p)} (#{item['id']}). `/memory` shows all notes.")
        elif cmd == "next" and rest:
            job2 = await self.werkstatt.submit("job", p, rest, m.author, after=job["id"])
            await ch.send(f"⏭️ Job **#{job2['id']}** starts after this one is merged: <#{job2['thread']}>")
        elif cmd == "status":
            await ch.send(f"{panels.JOB_STATUS.get(job['status'], job['status'])} · {ui.plural(job.get('runs', 0), 'run')} · "
                          f"{ui.tok(job.get('tokens', 0))} tokens" + (f" · [PR #{job['pr']}]({job['pr_url']})" if job.get("pr") else ""))
        else:
            await ch.send(self.THREAD_HELP)
        return True

    # ------------------------------------------------------------ quick job templates
    async def quick_menu(self, i: discord.Interaction, key: str):
        p = self.by_key[key]
        v = discord.ui.View(timeout=300)
        sel = discord.ui.Select(placeholder="What kind of job?", custom_id=f"forge:quickpick:{key}",
                                options=[discord.SelectOption(label=name, value=k, emoji=emoji) for k, (emoji, name, _) in QUICK.items()])
        v.add_item(sel)
        await i.response.send_message(f"⚡ Quick job for **{self.title(p)}**: pick a template, fill in the blanks.\n"
                                      "-# Screenshots: send them in the job thread afterwards, or DM them to Forge.", view=v, ephemeral=True)

    # ------------------------------------------------------------ snapshots before deploys
    async def snapshot(self, p: dict, tag: str, e: Optional[discord.Embed] = None, msg=None) -> Tuple[bool, Optional[str], List[str]]:
        tag = re.sub(r"[^a-z0-9]", "", tag.lower())[:12] or "manual"
        last = [0.0]

        async def on_line(lines):
            if msg and e and time.time() - last[0] > 2:
                last[0] = time.time()
                e.description = ui.code(lines[-10:], 3900)
                await self.attempt(msg.edit(embed=e), "snapshot output")
        code, out = await self.deployer_call("POST", f"dump/{p['key']}", {"tag": tag}, on_line, timeout=600)
        name = next((line.split()[1] for line in out if line.startswith("DUMP ")), None)
        ok = code == 0 and bool(name)
        if ok:
            self.state.project(p["key"])["snapshot"] = {"file": name, "at": time.time(), "size": int(next(
                (line.split()[2] for line in out if line.startswith("DUMP ") and len(line.split()) > 2), "0") or 0)}
            self.state.save()
        return ok, name, out

    async def restore_card(self, i: discord.Interaction, key: str, file: str):
        p = self.by_key[key]
        m = re.search(r"-(\d{8})-(\d{6})-", file)
        when = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").strftime("%d.%m.%Y %H:%M") if m else "?"
        e = discord.Embed(title=f"🗄️ Restore the database of {self.title(p)}?", color=ui.RED, description=(
            f"Snapshot `{file}` from **{when}**.\n\n**Everything written to the live database since then is lost** "
            "(applications, sign-ups, changes by members).\nForge first saves the current data as a new snapshot, so this "
            "can be undone the same way."))
        v = discord.ui.View(timeout=300)
        v.add_item(discord.ui.Button(label="Yes, overwrite the live data", emoji="⚠️", style=discord.ButtonStyle.danger,
                                     custom_id=f"forge:restoredbgo:{key}:{file}"))
        await i.response.send_message(embed=e, view=v, ephemeral=True)

    async def restore_db(self, i: discord.Interaction, key: str, file: str):
        p = self.by_key[key]
        await i.response.edit_message(content=f"🗄️ Restoring `{file}` …", embed=None, view=None)
        e = discord.Embed(title=f"🗄️ Restore {self.title(p)} database …", color=ui.YELLOW, description=ui.code(["…"]))
        e.set_author(name=i.user.display_name, icon_url=i.user.display_avatar.url)
        msg = await self.send(self.chan_key("system", "audit"), embed=e)
        last = [0.0]

        async def on_line(lines):
            if msg and time.time() - last[0] > 2:
                last[0] = time.time()
                e.description = ui.code(lines[-14:], 3900)
                await self.attempt(msg.edit(embed=e), "restore output")
        code, out = await self.deployer_call("POST", f"restore/{key}", {"file": file}, on_line, timeout=1200)
        ok = code == 0 and "RESTORE_OK" in out
        e.title = f"{'✅' if ok else '❌'} Restore {self.title(p)} database {'done' if ok else 'failed'}"
        e.color = ui.GREEN if ok else ui.RED
        e.description = ui.code(out[-14:], 3900)
        if msg:
            await self.attempt(msg.edit(embed=e), "restore result")
        if not ok:
            await self.alert(discord.Embed(title=f"❌ {self.title(p)}: database restore failed", color=ui.RED,
                                           description="The live data was not changed (single transaction). Details in #audit."),
                             ping=True, critical=True)
        await i.edit_original_response(content=("✅ Restored. " if ok else "❌ Failed, nothing changed. ") + (msg.jump_url if msg else ""))

    async def list_snapshots(self, p: dict) -> List[dict]:
        if not self.deployer or not p.get("db"):
            return []
        try:
            async with self.session.get(f"{self.deployer.rstrip('/')}/dumps/{p['key']}",
                                        headers={"X-Forge-Secret": os.environ.get("DEPLOY_SECRET", "")},
                                        timeout=aiohttp.ClientTimeout(total=10)) as r:
                return sorted(await r.json(), key=lambda d: d["at"], reverse=True) if r.status == 200 else []
        except Exception:
            return []

    # ------------------------------------------------------------ expiry: certificates, domains, storage
    def space_paths(self) -> List[Tuple[str, str]]:
        out, seen = [], set()
        if self.disk():
            path = next(p["git_dir"] for p in self.projects if p.get("git_dir"))
            st = os.statvfs(path)
            seen.add((st.f_blocks, st.f_frsize))
            out.append(("server disk", path))
        for p in self.projects:
            if p.get("backups") and os.path.isdir(p["backups"]):
                st = os.statvfs(p["backups"])
                key = (st.f_blocks, st.f_frsize)
                if key not in seen:
                    seen.add(key)
                    out.append(("storage box" if "juiced" in p["key"] else f"backups {self.title(p)}", p["backups"]))
        return out

    async def check_expiry(self):
        ex = self.state.data.setdefault("expiry", {})
        hosts = sorted({urlparse(p["site"]).hostname for p in self.projects if p.get("site")}
                       | {p["preview"]["host"] for p in self.projects if (p.get("preview") or {}).get("host")})
        certs = {h: await cert_expiry(h) for h in hosts}
        domains = {}
        for d in sorted({registrable(h) for h in hosts}):
            try:
                base = await self.rdap_base(d.rsplit(".", 1)[-1])
                if not base:
                    raise RuntimeError("no RDAP server for this TLD")
                async with self.session.get(f"{base.rstrip('/')}/domain/{d}", timeout=aiohttp.ClientTimeout(total=20),
                                            headers={"Accept": "application/rdap+json", "User-Agent": "forge-monitor/1.0"}) as r:
                    data = await r.json(content_type=None) if r.status == 200 else {}
                ev = next((e["eventDate"] for e in data.get("events", []) if e.get("eventAction") == "expiration"), None)
                domains[d] = datetime.fromisoformat(ev.replace("Z", "+00:00")).timestamp() if ev else None
            except Exception as e:
                log.info("rdap %s: %s", d, e)
                domains[d] = (ex.get("domains") or {}).get(d)
        space = ex.setdefault("space", {})
        now = time.time()
        for label, path in self.space_paths():
            try:
                st = os.statvfs(path)
            except OSError:
                continue
            total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
            samples = space.setdefault(label, [])
            if not samples or now - samples[-1][0] > 20 * 3600:
                samples.append([now, total - free, total])
            del samples[:-90]
        ex.update(at=now, certs=certs, domains=domains)
        self.state.save()
        warned = ex.setdefault("warned", {})
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        problems = self.expiry_problems()
        for key, text, critical in problems:
            if warned.get(key) != today:
                warned[key] = today
                await self.alert(discord.Embed(title=f"⏳ {text}", color=ui.RED if critical else ui.YELLOW,
                                               description="Forge checks this every morning."), ping=True, critical=critical)
        self.state.save()

    async def rdap_base(self, tld: str) -> Optional[str]:
        """The registry's own RDAP server from the IANA list (cached for a week)."""
        cache = self.__dict__.setdefault("_rdap", {})
        if not cache or time.time() - cache.get("at", 0) > 7 * 86400:
            async with self.session.get("https://data.iana.org/rdap/dns.json", timeout=aiohttp.ClientTimeout(total=20),
                                        headers={"User-Agent": "forge-monitor/1.0"}) as r:
                data = await r.json(content_type=None)
            cache.clear()
            cache["at"] = time.time()
            for tlds, urls in data.get("services", []):
                for t in tlds:
                    cache[t] = urls[0]
        return cache.get(tld)

    def expiry_problems(self) -> List[Tuple[str, str, bool]]:
        ex, now, out = self.state.data.get("expiry") or {}, time.time(), []
        for h, t in (ex.get("certs") or {}).items():
            if t is None:
                continue
            if t - now < CERT_WARN_DAYS * 86400:
                out.append((f"cert:{h}", f"SSL certificate of {h} expires in {fmt_days(t - now)} (automatic renewal is not working)",
                            t - now < 3 * 86400))
        for d, t in (ex.get("domains") or {}).items():
            if t and t - now < DOMAIN_WARN_DAYS * 86400:
                out.append((f"domain:{d}", f"Domain {d} expires in {fmt_days(t - now)}: renew it at the registrar", t - now < 7 * 86400))
        for label, samples in (ex.get("space") or {}).items():
            if not samples:
                continue
            _, used, total = samples[-1]
            days = forecast(samples[-30:])
            if used / total > SPACE_WARN:
                out.append((f"space:{label}", f"{label} is {100 * used / total:.0f} % full", used / total >= 0.95))
            elif days is not None and days < 45:
                out.append((f"space:{label}", f"{label} will be full in about {days:.0f} days at the current rate", days < 10))
        return out

    def expiry_lines(self) -> List[str]:
        ex, now = self.state.data.get("expiry") or {}, time.time()
        if not ex:
            return []
        out = []
        certs = [(h, t) for h, t in (ex.get("certs") or {}).items() if t]
        if certs:
            h, t = min(certs, key=lambda x: x[1])
            out.append(f"🔒 SSL ok for {len(certs)} hosts · next renewal due {ui.ts(t - 30 * 86400)} ({h})")
        for d, t in sorted((ex.get("domains") or {}).items()):
            if t:
                out.append(f"🌐 {d} paid until {datetime.fromtimestamp(t, TZ).strftime('%d.%m.%Y')} ({fmt_days(t - now)})")
        for label, samples in (ex.get("space") or {}).items():
            if samples:
                _, used, total = samples[-1]
                days = forecast(samples[-30:])
                out.append(f"💽 {label} {100 * used / total:.0f} % · {ui.gb(total - used)} free"
                           + (f" · full in ~{days:.0f} days" if days is not None and days < 3650 else " · not growing"))
        return out

    # ------------------------------------------------------------ host updates
    async def host_info(self) -> Optional[dict]:
        if not self.deployer:
            return None
        try:
            async with self.session.get(f"{self.deployer.rstrip('/')}/hostinfo", headers={"X-Forge-Secret": os.environ.get("DEPLOY_SECRET", "")},
                                        timeout=aiohttp.ClientTimeout(total=120)) as r:
                if r.status != 200:
                    return None
                info = await r.json()
        except Exception as e:
            log.info("hostinfo: %s", e)
            return None
        info["at"] = time.time()
        old = self.state.data.get("host") or {}
        info["reboot_since"] = old.get("reboot_since") if info.get("reboot") and old.get("reboot") else (time.time() if info.get("reboot") else None)
        self.state.data["host"] = info
        self.state.save()
        return info

    def host_embed(self, info: dict) -> discord.Embed:
        need = info.get("updates") or info.get("reboot")
        e = discord.Embed(title="🖥️ Server updates" + (" waiting" if need else ": all current"), color=ui.YELLOW if need else ui.GREEN)
        lines = [f"{info.get('os') or 'Linux'} · kernel `{info.get('kernel') or '?'}`",
                 f"📦 **{info.get('updates', 0)}** updates" + (f", **{info['security']}** of them security" if info.get("security") else "")]
        if info.get("reboot"):
            lines.append(f"🔁 **Reboot needed** since {ui.ts(info['reboot_since'])}" if info.get("reboot_since") else "🔁 **Reboot needed**")
            if info.get("reboot_pkgs"):
                lines.append("-# for " + ", ".join(info["reboot_pkgs"][:6]))
        e.description = "\n".join(lines)
        if need:
            cmds = ["sudo apt update && sudo apt upgrade -y"] + (["sudo reboot"] if info.get("reboot") else [])
            e.add_field(name="In the server console", value="```bash\n" + "\n".join(cmds) + "\n```", inline=False)
            if info.get("reboot"):
                e.add_field(name="After the reboot", value="All containers come back by themselves (`restart: unless-stopped`). "
                                                           "The sites are gone for about a minute: best at night.", inline=False)
        return e

    # ------------------------------------------------------------ offsite backup
    async def offsite_backup(self, p: dict, by=None) -> Optional[dict]:
        for _ in range(40):                       # another action is running: wait for it instead of failing
            code, out = await self.deployer_call("POST", f"offsite/{p['key']}", timeout=3600)
            if not (code is None and any("deployer: 409" in line for line in out)):
                break
            await asyncio.sleep(30)
        st = self.state.project(p["key"])
        if code is None and any("not configured" in line or "deployer: 404" in line for line in out):
            st["offsite"] = {"configured": False, "at": time.time()}
            return None
        ok = code == 0 and "OFFSITE_OK" in out
        res = {"configured": True, "ok": ok, "at": time.time(), "log": out[-8:]}
        st["offsite"] = res
        self.state.save()
        if not ok:
            await self.alert(discord.Embed(title=f"❌ {self.title(p)}: offsite backup failed", color=ui.RED, description=ui.code(out[-12:], 1800)),
                             ping=True)
        elif by:
            await self.audit(f"☁️ {by.display_name} ran the offsite backup of {self.title(p)}", embed=discord.Embed(
                title="☁️ Offsite backup done", color=ui.GREEN, description=ui.code(out[-8:], 1800)))
        return res

    # ------------------------------------------------------------ full rebuild of Forge
    async def rebuild_forge(self, by) -> Tuple[bool, str]:
        code, out = await self.deployer_call("POST", "rebuild", timeout=60)
        if code != 0:
            return False, "\n".join(out[-6:]) or "no answer from the deployer"
        self.state.set("rebuild", {"at": time.time(), "by": getattr(by, "display_name", "")})
        self.state.save()
        await self.audit(f"🔁 {getattr(by, 'display_name', 'Someone')} started a full rebuild of Forge. "
                         "Forge is offline for a minute or two and reports here when it is back.")
        return True, ""

    async def rebuild_report(self):
        """After a full rebuild: post the result once (data/rebuild.log, written by the helper container)."""
        pend = self.state.get("rebuild")
        if not pend:
            return
        path = os.path.join(os.path.dirname(self.state.path) or ".", "rebuild.log")
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = [x.rstrip() for x in f if x.strip()]
        except OSError:
            lines = []
        done = next((x for x in lines if x.startswith("__EXIT__")), None)
        if done is None and time.time() - pend["at"] < 1800:
            return                                   # still running (or not started yet)
        self.state.data.pop("rebuild", None)
        self.state.save()
        code = int(done.split()[1]) if done else None
        cs = (await docker.containers(self.session, self.docker_api) if self.docker_api else None) or []
        mine = [c for c in cs if c["project"] == "forge"]
        down = [f"{c['service']} ({c['state']})" for c in mine if docker.bad(c)]
        ok = code == 0 and not down
        log_tail = [x for x in lines if not x.startswith("__EXIT__")][-12:]
        e = discord.Embed(title="🔁 Forge rebuilt" if ok else "❌ Full rebuild of Forge had a problem", color=ui.GREEN if ok else ui.RED,
                          description=ui.code(log_tail or ["(no output: the helper did not run)"], 1500))
        e.add_field(name="Containers", value=", ".join(f"{'🟢' if not docker.bad(c) else '🔴'} {c['service']}" for c in mine) or "unknown",
                    inline=False)
        if ok:
            await self.audit(None, embed=e)
        else:
            await self.alert(e, ping=True)

    # ------------------------------------------------------------ restart loops
    async def watch_restarts(self):
        if self.containers is None or not self.docker_api:
            return
        known = {p.get("compose") for p in self.projects if p.get("compose")}
        deploying = {self.by_key[k].get("compose") for k in self.deploying}
        seen, hist = self.__dict__.setdefault("_restart_seen", {}), self.__dict__.setdefault("_restart_hist", {})
        now = time.time()
        for c in self.containers:
            if c["project"] not in known or c["project"] in deploying:
                continue
            info = await docker.inspect(self.session, self.docker_api, c["name"])
            if not info:
                continue
            rc, started = int(info.get("RestartCount") or 0), (info.get("State") or {}).get("StartedAt")
            prev = seen.get(c["name"])
            seen[c["name"]] = (rc, started)
            if prev is None:
                continue
            n = max(rc - prev[0], 0) or (1 if started != prev[1] else 0)
            h = [t for t in hist.get(c["name"], []) if t > now - 600] + [now] * n
            hist[c["name"]] = h
            name = f"{c['project']}/{c['service']}"
            alerted = self.state.data.setdefault("restart_alerts", {})
            if len(h) >= RESTARTS_IN_10_MIN and now - alerted.get(name, 0) > 1800:
                alerted[name] = now
                logs = await docker.logs(self.session, self.docker_api, c["name"], 20)
                e = discord.Embed(title=f"🔁 {name} keeps restarting", color=ui.RED,
                                  description=f"{len(h)} starts in 10 minutes · restart count {rc}\n"
                                              + ui.code((logs or "(no logs)").splitlines()[-18:], 3000))
                await self.alert(e, ping=True, critical=True)

    # ------------------------------------------------------------ screenshots and self-check of previews
    async def preview_shots(self, job: dict, p: dict):
        pages = [x for x in (p.get("shots") or p.get("pages") or ["/"]) if not x.startswith("/api")][:4] or ["/"]
        thread = await self.werkstatt.thread(job)
        e = discord.Embed(title=f"📸 Checking the preview of job #{job['id']} …", color=ui.BLUE,
                          description=f"Opening {ui.plural(len(pages), 'page')} on the live site and on the preview, desktop and mobile.")
        msg = await thread.send(embed=e) if thread else None
        code, out = await self.deployer_call("POST", f"shots/{p['key']}", {"job": job["id"], "pages": pages}, timeout=1200)
        folder = os.path.join(WORK, "shots", job["id"])
        try:
            with open(os.path.join(folder, "report.json"), encoding="utf-8") as f:
                report = json.load(f)
        except (OSError, ValueError):
            e.title, e.color = "📸 Screenshots failed", ui.GREY
            e.description = ui.code(out[-10:], 1800)
            if msg:
                await self.attempt(msg.edit(embed=e), "shots failed")
            return
        files, lines, problems = await asyncio.to_thread(self.compare_shots, folder, report, p, job)
        shutil.rmtree(folder, ignore_errors=True)
        e.title = f"📸 Live vs preview · job #{job['id']}"
        e.color = ui.RED if problems else ui.GREEN
        e.description = "\n".join(lines)[:3900]
        if problems:
            e.add_field(name="Problems on the preview", value=ui.lines_capped(problems, 1000), inline=False)
        if msg:
            await self.attempt(msg.edit(embed=e, attachments=files[:10]), "shots result")
        if problems and job.get("selfcheck", 0) < 1 and job["status"] == "done":
            job["selfcheck"] = job.get("selfcheck", 0) + 1
            self.state.save()
            text = ("Forge's automatic check of the preview found problems that the live site does not have. Fix them, then "
                    "commit:\n" + "\n".join(f"- {x}" for x in problems))
            await thread.send("🔁 The self-check found problems: the worker fixes them now (once).")
            await self.werkstatt.follow(job, text, thread)

    @staticmethod
    def compare_shots(folder: str, report: dict, p: dict, job: dict) -> Tuple[List[discord.File], List[str], List[str]]:
        res = {(r["target"], r["n"], r["size"]): r for r in report.get("results", [])}
        files, lines, problems = [], [], []
        for n, page in enumerate(report.get("pages", [])):
            parts = []
            for size in ("desktop", "mobile"):
                live, prev = res.get(("live", n, size)) or {}, res.get(("preview", n, size)) or {}
                blobs = []
                for t in ("live", "preview"):
                    path = os.path.join(folder, f"{t}-{n}-{size}.png")
                    if os.path.exists(path):
                        with open(path, "rb") as f:
                            blobs.append(f.read())
                    else:
                        blobs.append(None)
                if not blobs[1]:
                    problems.append(f"{page} ({size}) did not load: {prev.get('note') or prev.get('status')}")
                    continue
                png, changed = charts.compare(blobs[0], blobs[1], f"{page} · {size}", f"{p.get('title') or p['name']} vs preview of job #{job['id']}")
                files.append(discord.File(io.BytesIO(png), f"compare-{n}-{size}.png"))
                parts.append(f"{size} {changed * 100:.1f} %")
                st = prev.get("status")
                if st and st >= 400 and (live.get("status") or 200) < 400:
                    problems.append(f"{page} ({size}) answers HTTP {st} on the preview")
                new_errors = [x for x in prev.get("errors", []) if x not in (live.get("errors") or [])]
                if new_errors:
                    problems.append(f"{page} ({size}) JavaScript error: {ui.first_line(new_errors[0], 160)}")
                if prev.get("ms") and live.get("ms") and prev["ms"] > 3 * live["ms"] + 2000:
                    problems.append(f"{page} ({size}) loads much slower: {prev['ms']} ms vs {live['ms']} ms live")
            lines.append(f"**{page}** · changed: " + (" · ".join(parts) or "–"))
        return files, lines, list(dict.fromkeys(problems))

    # ------------------------------------------------------------ Lighthouse (Google PageSpeed)
    async def lighthouse(self, p: dict) -> Optional[dict]:
        if not p.get("site"):
            return None
        params = [("url", p["site"]), ("strategy", "mobile")] + [("category", c) for c in ("performance", "accessibility", "best-practices", "seo")]
        if os.environ.get("PSI_API_KEY"):
            params.append(("key", os.environ["PSI_API_KEY"]))
        try:
            async with self.session.get("https://www.googleapis.com/pagespeedonline/v5/runPagespeed", params=params,
                                        timeout=aiohttp.ClientTimeout(total=150)) as r:
                if r.status != 200:
                    log.info("pagespeed %s: %s", p["key"], r.status)
                    return None
                data = await r.json()
        except Exception as e:
            log.info("pagespeed %s: %s", p["key"], e)
            return None
        lh = data.get("lighthouseResult") or {}
        cats, audits = lh.get("categories") or {}, lh.get("audits") or {}
        res = {"at": time.time(), **{k: round((cats.get(k) or {}).get("score", 0) * 100) for k in ("performance", "accessibility", "best-practices", "seo")},
               "lcp": (audits.get("largest-contentful-paint") or {}).get("displayValue"),
               "cls": (audits.get("cumulative-layout-shift") or {}).get("displayValue"),
               "tbt": (audits.get("total-blocking-time") or {}).get("displayValue")}
        hist = self.state.project(p["key"]).setdefault("lighthouse", [])
        prev = hist[0] if hist else None
        hist.insert(0, res)
        del hist[40:]
        self.state.save()
        if prev and prev["performance"] - res["performance"] >= 10:
            await self.alert(discord.Embed(title=f"🐢 {self.title(p)}: performance dropped {prev['performance']} → {res['performance']}",
                                           color=ui.YELLOW, description=self.lighthouse_text(p) + "\nMobile score from Google PageSpeed."))
        return res

    def lighthouse_text(self, p: dict) -> str:
        hist = self.state.project(p["key"]).get("lighthouse") or []
        if not hist:
            return ""
        r = hist[0]

        def dot(v):
            return "🟢" if v >= 90 else ("🟡" if v >= 50 else "🔴")
        trend = ""
        if len(hist) > 1:
            d = r["performance"] - hist[1]["performance"]
            trend = f" ({'+' if d >= 0 else ''}{d})" if d else ""
        return (f"{dot(r['performance'])} Performance **{r['performance']}**{trend} · {dot(r['accessibility'])} Accessibility **{r['accessibility']}** · "
                f"{dot(r['best-practices'])} Best practices **{r['best-practices']}** · {dot(r['seo'])} SEO **{r['seo']}**"
                + (f"\n-# LCP {r['lcp']} · CLS {r['cls']} · TBT {r['tbt']} · mobile · {ui.ts(r['at'])}" if r.get("lcp") else ""))

    async def lighthouse_after_deploy(self, p: dict, msg_id: Optional[int]):
        await asyncio.sleep(90)
        res = await self.lighthouse(p)
        if not res or not msg_id:
            return
        ch = self.chan(None, "deploys")
        try:
            m = await ch.fetch_message(msg_id)
            e = m.embeds[0]
            e.add_field(name="Lighthouse (mobile)", value=self.lighthouse_text(p), inline=False)
            await m.edit(embed=e)
        except (discord.HTTPException, IndexError, AttributeError):
            pass

    # ------------------------------------------------------------ uptime per day and the public status page
    def record_day(self, key: str, ok: bool):
        days = self.state.data.setdefault("uptime_days", {}).setdefault(key, {})
        d = datetime.now(TZ).strftime("%Y-%m-%d")
        cur = days.setdefault(d, [0, 0])
        cur[0] += 1 if ok else 0
        cur[1] += 1
        if len(days) > 100:
            for old in sorted(days)[:-95]:
                days.pop(old)

    def day_uptime(self, key: str, day: str) -> Optional[float]:
        v = (self.state.data.get("uptime_days", {}).get(key) or {}).get(day)
        return 100 * v[0] / v[1] if v and v[1] else None

    def uptime_between(self, key: str, start: datetime, end: datetime) -> Optional[float]:
        days = self.state.data.get("uptime_days", {}).get(key) or {}
        ok = total = 0
        d = start
        while d < end:
            v = days.get(d.strftime("%Y-%m-%d"))
            if v:
                ok, total = ok + v[0], total + v[1]
            d += timedelta(days=1)
        return 100 * ok / total if total else None

    def write_status(self):
        today = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        services = []
        for p in self.projects:
            if not p.get("health") or p.get("private"):
                continue
            st, lh = self.state.project(p["key"]), self.last_health.get(p["key"])
            days = [{"d": (today - timedelta(days=89 - n)).strftime("%Y-%m-%d")} for n in range(90)]
            for d in days:
                d["up"] = self.day_uptime(p["key"], d["d"])
            known = [d["up"] for d in days if d["up"] is not None]
            services.append({"name": self.title(p), "url": p.get("site"),
                             "state": "down" if st.get("incident") else ("up" if lh and lh[0] else "unknown"),
                             "ms": lh[1] if lh and lh[0] else None,
                             "uptime_90": self.uptime_between(p["key"], today - timedelta(days=89), today + timedelta(days=1)) if known else None,
                             "days": days,
                             "incidents": [{"since": i["since"], "took": i.get("took")} for i in (st.get("incidents") or [])
                                           if i["since"] > time.time() - 90 * 86400][:10]})
        path = os.path.join(os.path.dirname(self.state.path) or ".", "status.json")
        try:
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump({"updated": time.time(), "services": services}, f)
            os.replace(path + ".tmp", path)
        except OSError as e:
            log.warning("status page: %s", e)

    # ------------------------------------------------------------ slow queries
    async def slow_queries(self, p: dict) -> Tuple[Optional[discord.Embed], Optional[str]]:
        if not self.deployer or not p.get("db"):
            return None, None
        try:
            async with self.session.get(f"{self.deployer.rstrip('/')}/slowq/{p['key']}", headers={"X-Forge-Secret": os.environ.get("DEPLOY_SECRET", "")},
                                        timeout=aiohttp.ClientTimeout(total=60)) as r:
                data = await r.json() if r.status == 200 else {"error": f"deployer {r.status}"}
        except Exception as e:
            data = {"error": str(e)}
        e = discord.Embed(title=f"🐌 {self.title(p)}: slowest database queries", color=ui.BLUE)
        if data.get("error"):
            e.color = ui.GREY
            e.description = ("Query statistics are not switched on yet (`pg_stat_statements`)." if "pg_stat_statements" in data["error"]
                             else f"Could not read them: `{data['error'][:300]}`")
            return e, None
        rows = data.get("rows") or []
        if not rows:
            e.description = "No statistics yet: they start counting after the database restarts with the extension."
            return e, None
        lines, prompt = [], []
        for n, r in enumerate(rows[:5], 1):
            q = r["query"][:220]
            lines.append(f"**{n}.** {r['mean_ms']:.1f} ms avg · {r['calls']}× · {r['total_ms'] / 1000:.0f} s total\n```sql\n{q}\n```")
            prompt.append(f"{n}. avg {r['mean_ms']:.1f} ms, {r['calls']} calls, {r['rows']} rows total:\n{r['query']}")
        e.description = "\n".join(lines)[:4000]
        e.set_footer(text="Totals since the statistics were last reset · from pg_stat_statements, read only")
        job_text = ("These are the slowest queries of the live database (pg_stat_statements). Find where the code runs them, then "
                    "make them faster: indexes (added the same way the project adds columns), fewer queries per request, "
                    "less data loaded. Measure before and after with EXPLAIN ANALYZE on a test database and report the numbers.\n\n"
                    + "\n\n".join(prompt))
        return e, job_text[:3900]

    # ------------------------------------------------------------ visitors (from the access log, no cookies)
    def count_visits(self, p: dict, text: str):
        vis = self.state.project(p["key"]).setdefault("visitors", {})
        day = datetime.now(TZ).strftime("%Y-%m-%d")
        cur = vis.setdefault(day, {"views": 0, "uniq": 0, "pages": {}, "missing": {}})
        seen = self.__dict__.setdefault("_visitor_hashes", {}).setdefault((p["key"], day), set())
        salt = self.__dict__.setdefault("_visitor_salt", os.urandom(16).hex())
        for r in parse_access(text):
            if r["status"] == 404 and r["method"] == "GET" and not r["path"].startswith("/api/") and not BOT_UA.search(r["ua"] or "bot"):
                cur["missing"][r["path"]] = cur["missing"].get(r["path"], 0) + 1
            if not is_page_view(r) or r["status"] >= 400:
                continue
            cur["views"] += 1
            path = re.sub(r"^/(en|de|fr|es|pt|ru|tr|pl|fi|ar)(/|$)", "/", r["path"]) or "/"
            cur["pages"][path] = cur["pages"].get(path, 0) + 1
            h = hashlib.sha256(f"{salt}{day}{r['who']}{r['ua']}".encode()).hexdigest()[:12]
            if h not in seen:
                seen.add(h)
                cur["uniq"] += 1
        for k in ("pages", "missing"):
            if len(cur[k]) > 60:
                cur[k] = dict(sorted(cur[k].items(), key=lambda x: -x[1])[:40])
        for old in sorted(vis)[:-60]:
            vis.pop(old)

    def visitors_text(self, p: dict, days: int = 7) -> str:
        vis = self.state.project(p["key"]).get("visitors") or {}
        if not vis:
            return ""
        keys = sorted(vis)[-days:]
        views, uniq = sum(vis[k]["views"] for k in keys), sum(vis[k]["uniq"] for k in keys)
        pages: Dict[str, int] = {}
        missing: Dict[str, int] = {}
        for k in keys:
            for a, n in vis[k]["pages"].items():
                pages[a] = pages.get(a, 0) + n
            for a, n in vis[k]["missing"].items():
                missing[a] = missing.get(a, 0) + n
        top = " · ".join(f"`{a}` {n}" for a, n in sorted(pages.items(), key=lambda x: -x[1])[:5])
        out = f"**{views}** page views · ~**{uniq}** visitors ({len(keys)} days)" + (f"\nTop: {top}" if top else "")
        if missing:
            out += "\n-# 404: " + " · ".join(f"`{a}` {n}" for a, n in sorted(missing.items(), key=lambda x: -x[1])[:4])
        return out

    def yesterday_visits(self, p: dict) -> Optional[dict]:
        d = (datetime.now(TZ) - timedelta(days=1)).strftime("%Y-%m-%d")
        return (self.state.project(p["key"]).get("visitors") or {}).get(d)

    # ------------------------------------------------------------ monthly report
    async def monthly_data(self, first: datetime) -> dict:
        nxt = (first + timedelta(days=32)).replace(day=1)
        t0, t1 = first.timestamp(), nxt.timestamp()
        ndays = (nxt - first).days
        days = [0] * ndays
        projects = []
        for p in self.projects:
            st = self.state.project(p["key"])
            commits = []
            if p.get("repo"):
                try:
                    commits = await self.gh.commits(p["repo"], p.get("branch", "main"), 100,
                                                    since=first.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                    until=nxt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
                except Exception as e:
                    log.info("monthly commits %s: %s", p["key"], e)
            for c in commits:
                t = discord.utils.parse_time(c["commit"]["committer"]["date"]).astimezone(TZ)
                if 0 <= (t - first).days < ndays:
                    days[(t - first).days] += 1
            projects.append({"name": self.title(p), "commits": len(commits),
                             "deploys": sum(1 for d in st.get("deploys") or [] if t0 <= d["at"] < t1),
                             "uptime": self.uptime_between(p["key"], first, nxt) if p.get("health") else None,
                             "incidents": sum(1 for i in st.get("incidents") or [] if t0 <= i["since"] < t1),
                             "errors": sum(1 for e in self.errors.values() if e["project"] == p["key"] and t0 <= e["first"] < t1)})
        jobs = [j for j in self.werkstatt.jobs.values() if t0 <= j.get("created", 0) < t1]
        return {"month": first.strftime("%B %Y"), "projects": projects, "jobs": len(jobs),
                "merged": sum(j["status"] == "merged" for j in jobs), "cost": sum(j.get("tokens", 0) for j in jobs),
                "tasks": sum(1 for t in self.tasks.values() if t1 > t.get("done_at", 0) >= t0), "days": days}

    async def monthly_report(self, first: Optional[datetime] = None):
        if first is None:
            first = (datetime.now(TZ).replace(day=1, hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)).replace(day=1)
        data = await self.monthly_data(first)
        png = await asyncio.to_thread(charts.monthly, data)
        e = discord.Embed(title=f"🗓️ {data['month']} in review", color=ui.ORANGE)
        e.set_image(url="attachment://month.png")
        return await self.send(self.chan(None, "feed"), embed=e, file=discord.File(io.BytesIO(png), "month.png"))

    # ------------------------------------------------------------ project status extras
    def extra_status_fields(self, p: dict) -> List[Tuple[str, str]]:
        out = []
        if (t := self.lighthouse_text(p)):
            out.append(("⚡ Lighthouse", t))
        if (v := self.visitors_text(p)):
            out.append(("👀 Visitors", v))
        st = self.state.project(p["key"])
        safe = []
        if (s := st.get("snapshot")):
            safe.append(f"🗄️ snapshot before the last deploy {ui.ts(s['at'])}")
        if (o := st.get("offsite")) and o.get("configured"):
            safe.append(f"☁️ offsite copy {'✅' if o.get('ok') else '❌'} {ui.ts(o['at'])}")
        if (bt := st.get("backuptest")):
            safe.append(f"💾 restore test {'✅' if bt.get('ok') else '❌'} {ui.ts(bt['at'])}")
        if safe:
            out.append(("🛟 Safety net", "\n".join(safe)))
        if p.get("note"):
            out.append(("ℹ️ Note", p["note"]))
        return out

    # ------------------------------------------------------------ daily jobs (called every minute)
    async def daily(self):
        await self.rebuild_report()
        now = datetime.now(TZ)
        day = now.strftime("%Y-%m-%d")
        done = self.state.data.setdefault("daily_done", {})

        async def once(name: str, hour: int, minute: int, fn, weekday: Optional[int] = None, monthday: Optional[int] = None):
            if (now.hour, now.minute) < (hour, minute) or done.get(name) == day:
                return
            if weekday is not None and now.weekday() != weekday:
                return
            if monthday is not None and now.day != monthday:
                return
            done[name] = day
            self.state.save()
            try:
                await fn()
            except Exception:
                log.exception("daily %s", name)

        async def offsite():
            for p in self.projects:
                if (p.get("preview") or {}).get("backups_host") or p.get("backups_host"):
                    await self.offsite_backup(p)

        async def host():
            info = self.state.data.get("host") or await self.host_info()
            if info and (info.get("updates") or info.get("reboot")):
                await self.send(self.chan(None, "feed"), embed=self.host_embed(info))

        async def lighthouse_all():
            for p in self.projects:
                if p.get("site") and p.get("health"):
                    await self.lighthouse(p)

        async def slow():
            for p in self.projects:
                if p.get("db"):
                    e, job_text = await self.slow_queries(p)
                    if e and job_text:
                        v = discord.ui.View(timeout=None)
                        v.add_item(discord.ui.Button(label="Optimize with worker", emoji="🔧", style=discord.ButtonStyle.primary,
                                                     custom_id=f"forge:slowfix:{p['key']}"))
                        await self.send(self.chan(None, "feed"), embed=e, view=v)

        async def nightly():
            await self.tidy()
            await self.tidy_jobs()
        await once("tidy", 4, 30, nightly)
        await once("expiry", 7, 5, self.check_expiry)
        await once("offsite", 5, 30, offsite)
        await once("hostinfo", 6, 50, self.host_info)
        await once("host", 9, 5, host, weekday=0)
        await once("lighthouse", 6, 15, lighthouse_all, weekday=3)
        await once("slowq", 9, 20, slow, weekday=0)
        await once("monthly", 9, 0, self.monthly_report, monthday=1)
        await self.check_budget()
