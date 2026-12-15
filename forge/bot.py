"""Forge: Kommandozentrale auf dem kenzxo.dev-Discord.

Live-Dashboard, Commits/PRs/Issues, Live-Deploys, Störungen, Server- und Container-Status, Wochenbericht und die
Werkstatt mit Claude-Arbeitern. Arbeitet nur auf EINEM Server (GUILD_NAME bzw. GUILD_ID)."""
import asyncio
import io
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from . import charts, checks, docker, events, gitref, ui
from .commands import JOB_ICON, add_commands
from .github import GitHub
from .history import History
from .metrics import Host
from .state import State
from .werkstatt import Werkstatt

log = logging.getLogger("forge")
TZ = ZoneInfo("Europe/Berlin")

OVERVIEW, WORKSHOP, BOTCAT = "ÜBERSICHT", "WERKSTATT", "BOT"
OVERVIEW_CHANNELS = [("dashboard", "Alles live auf einen Blick"), ("feed", "Alles aus allen Projekten, kurz"),
                     ("deploys", "Was gerade live geht und live gegangen ist"),
                     ("alerts", "Seite down, Container weg, Backup fehlt, Platz knapp")]
PROJECT_CHANNELS = [("commits", "Jeder Push auf den Hauptzweig"), ("github", "Pull Requests und Issues"),
                    ("server", "Projekt-Status, wird laufend aktualisiert")]
WORKSHOP_CHANNELS = [("auftraege", "Aufträge an die Claude-Arbeiter: /auftrag · /frage · /review")]
BOT_CHANNELS = [("befehle", "/status · /commits · /deploys · /deploy · /werkstatt · /hilfe")]
DEPLOY_TIMEOUT = 900     # so lange darf ein Deploy dauern, bis er als hängend gilt (s)
DEPLOY_NO_RESTART = 240  # kein Container neu gebaut, Seite läuft: nach so langer Zeit als fertig melden
BACKUP_MAX_H = 27
DISK_MIN = 0.10
VERB = {"opened": "neu", "closed": "geschlossen", "merged": "gemergt", "reopened": "wieder offen"}
KIND_COLOR = {"opened": ui.GREEN, "closed": ui.RED, "merged": ui.PURPLE, "reopened": ui.GREEN}


def commit_line(repo: str, c: dict, stats: Optional[dict] = None) -> str:
    s = f"{ui.commit_link(repo, c['sha'])} {ui.first_line(c['commit']['message'])}"
    if stats:
        s += f" · `+{stats.get('additions', 0)} −{stats.get('deletions', 0)}`"
    return s


def link_view(*links: Tuple[str, Optional[str]]) -> Optional[discord.ui.View]:
    links = [(label, url) for label, url in links if url]
    if not links:
        return None
    v = discord.ui.View(timeout=None)
    for label, url in links[:5]:
        v.add_item(discord.ui.Button(label=label, url=url))
    return v


def site_name(p: dict) -> str:
    return (p.get("site") or p.get("health") or p["name"]).replace("https://", "").rstrip("/")


class Forge(discord.Client):
    def __init__(self, projects: List[dict], state: State, history: History, gh_token: str, guild_name: str,
                 guild_id: Optional[int], message_content: bool = True):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = message_content
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.projects = projects
        self.by_key = {p["key"]: p for p in projects}
        self.state, self.history = state, history
        self.gh_token = gh_token
        self.guild_name, self.guild_id = guild_name, guild_id
        self.message_content = message_content
        self.guild: Optional[discord.Guild] = None
        self.ch: Dict[Tuple[str, str], discord.TextChannel] = {}
        self.health = {p["key"]: events.Health() for p in projects}
        self.last_health: Dict[str, Tuple[bool, int, str, float]] = {}
        self.host = Host(os.environ.get("PROC_PATH", "/proc"))
        self.host_now: dict = {}
        self.containers: Optional[List[dict]] = None
        self.cbad: Dict[str, int] = {}
        self.docker_api = os.environ.get("DOCKER_API", "")
        self.deployer = os.environ.get("DEPLOYER_URL", "")
        self.deploying: set = set()
        self.dash_image_at = 0.0
        self.refresh_at = 0.0
        self.presence = ""
        self.tree = app_commands.CommandTree(self)
        self.werkstatt = Werkstatt(self)
        self.started = False

    # ------------------------------------------------------------ Start
    @property
    def owner_id(self) -> Optional[int]:
        oid = os.environ.get("OWNER_ID", "").strip()
        if oid.isdigit():
            return int(oid)
        return self.guild.owner_id if self.guild else None

    def ours(self, guild) -> bool:
        if guild is None:
            return False
        if self.guild_id:
            return guild.id == self.guild_id
        return guild.name.strip().lower() == self.guild_name.strip().lower()

    def is_owner(self, user) -> bool:
        return user is not None and user.id == self.owner_id

    async def setup_hook(self):
        self.session = aiohttp.ClientSession()
        self.gh = GitHub(self.session, self.gh_token)
        add_commands(self)

    async def close(self):
        try:
            self.state.save()
            self.history.save()
        finally:
            if getattr(self, "session", None):
                await self.session.close()
            await super().close()

    async def on_ready(self):
        others = [g.name for g in self.guilds if not self.ours(g)]
        if others:
            log.info("andere Server werden ignoriert: %s", ", ".join(others))
        guild = next((g for g in self.guilds if self.ours(g)), None)
        if guild is None:
            log.warning("Server %r nicht gefunden: Forge macht nichts, bis er dort eingeladen ist", self.guild_id or self.guild_name)
            return
        self.guild = guild
        if self.started:
            return
        self.started = True
        await self.ensure_layout(guild)
        self.tree.copy_global_to(guild=guild)      # Befehle nur auf diesem Server, nie global
        await self.tree.sync(guild=guild)
        log.info("bereit auf %s (%s)", guild.name, guild.id)
        self.werkstatt.start()
        for loop in (self.github_loop, self.deploy_loop, self.monitor_loop, self.details_loop, self.weekly_loop):
            loop.start()

    async def on_guild_join(self, guild: discord.Guild):
        if not self.ours(guild):
            log.info("zu fremdem Server hinzugefügt, wird ignoriert: %s", guild.name)

    def layout(self) -> List[Tuple[str, List[Tuple[str, str]]]]:
        return ([(OVERVIEW, OVERVIEW_CHANNELS)] + [(p["name"], PROJECT_CHANNELS) for p in self.projects]
                + [(WORKSHOP, WORKSHOP_CHANNELS), (BOTCAT, BOT_CHANNELS)])

    async def ensure_layout(self, guild: discord.Guild):
        for cat_name, chans in self.layout():
            cat = discord.utils.find(lambda c: c.name.lower() == cat_name.lower(), guild.categories)
            if cat is None:
                cat = await guild.create_category(cat_name, reason="Forge: Aufbau")
            for pos, (name, topic) in enumerate(chans):
                ch = discord.utils.find(lambda c: c.name == name, cat.text_channels)
                if ch is None:
                    ch = await cat.create_text_channel(name, topic=topic, reason="Forge: Aufbau")
                    if pos == 0 and len(cat.text_channels) > 1:
                        try:
                            await ch.move(beginning=True, category=cat)
                        except discord.HTTPException:
                            pass
                self.ch[(cat_name, name)] = ch

    def chan(self, project: Optional[dict], name: str) -> Optional[discord.TextChannel]:
        return self.ch.get((project["name"] if project else OVERVIEW, name))

    def chan_named(self, cat: str, name: str) -> Optional[discord.TextChannel]:
        return self.ch.get((cat, name))

    async def send(self, ch, content: Optional[str] = None, embed: Optional[discord.Embed] = None, view=None, file=None):
        if ch is None:
            return None
        kw = {"content": content, "embed": embed}
        if view is not None:
            kw["view"] = view
        if file is not None:
            kw["file"] = file
        try:
            return await ch.send(**kw)
        except discord.HTTPException as e:
            log.warning("senden in #%s ging nicht: %s", getattr(ch, "name", "?"), e)
            return None

    async def edit(self, ch, mid: Optional[int], **kw):
        """Nachricht bearbeiten. None = gibt es nicht (mehr), False = anderer Fehler."""
        if ch is None or not mid:
            return None
        try:
            return await ch.get_partial_message(mid).edit(**kw)
        except discord.NotFound:
            return None
        except discord.HTTPException as e:
            log.warning("bearbeiten in #%s ging nicht: %s", ch.name, e)
            return False

    async def feed(self, text: str):
        await self.send(self.chan(None, "feed"), text[:1900])

    async def alert(self, embed: discord.Embed, view=None):
        msg = await self.send(self.chan(None, "alerts"), embed=embed, view=view)
        await self.feed(embed.title or "")
        return msg

    # ------------------------------------------------------------ GitHub
    @tasks.loop(seconds=60)
    async def github_loop(self):
        for p in self.projects:
            try:
                await self.check_github(p)
            except Exception as e:
                log.warning("[%s] GitHub: %s", p["key"], e)
        self.state.save()

    async def check_github(self, p: dict):
        repo, branch, st = p["repo"], p.get("branch", "main"), self.state.project(p["key"])
        commits = await self.gh.commits(repo, branch, 50)
        before = st.get("last_commit")
        new, rewritten = events.new_commits(commits, before)
        if commits:
            st["last_commit"] = commits[0]["sha"]
        if new:
            n = len(new)
            stats = {}
            for c in new[-10:]:
                try:
                    stats[c["sha"]] = (await self.gh.commit(repo, c["sha"])).get("stats") or {}
                except Exception:
                    pass
            e = discord.Embed(title=f"{n} neue{'r' if n == 1 else ''} Commit{'' if n == 1 else 's'} auf {branch}", color=ui.ORANGE,
                              description=ui.lines_capped([commit_line(repo, c, stats.get(c["sha"])) for c in reversed(new)]))
            url = None
            if rewritten:
                e.description = "Verlauf neu geschrieben oder sehr viele Commits, hier die neuesten:\n" + e.description
            else:
                url = e.url = f"https://github.com/{repo}/compare/{before[:12]}...{new[-1]['sha'][:12]}"
            if stats:
                add = sum(s.get("additions", 0) for s in stats.values())
                dele = sum(s.get("deletions", 0) for s in stats.values())
                e.add_field(name="Umfang", value=f"`+{add} −{dele}`")
            e.set_author(name=p["name"])
            e.set_footer(text=" · ".join(sorted({ui.author(c) for c in new})))
            await self.send(self.chan(p, "commits"), embed=e, view=link_view(("Änderungen ansehen", url)))
            await self.feed(f"📝 **{p['name']}** · {ui.plural(n, 'Commit', 'Commits')} auf `{branch}` · {ui.first_line(new[-1]['commit']['message'], 70)}")
        for what, items, state_of, label in (("prs", await self.gh.pulls(repo), events.pr_state, "PR"),
                                             ("issues", await self.gh.issues(repo), lambda i: i["state"], "Issue")):
            changes, st[what] = events.item_changes(st.get(what), items, state_of)
            for kind, it in changes:
                e = discord.Embed(title=f"{label} #{it['number']} {VERB[kind]}: {ui.first_line(it['title'], 200)}",
                                  url=it["html_url"], color=KIND_COLOR[kind])
                if kind == "opened" and it.get("body"):
                    e.description = it["body"][:300]
                e.set_author(name=p["name"])
                e.set_footer(text=(it.get("user") or {}).get("login", ""))
                await self.send(self.chan(p, "github"), embed=e)
                icon = "🟣" if kind == "merged" else ("🔀" if label == "PR" else "🐞")
                await self.feed(f"{icon} **{p['name']}** · {label} #{it['number']} {VERB[kind]}: {ui.first_line(it['title'], 80)}")

    # ------------------------------------------------------------ Erreichbarkeit
    async def check_health(self, p: dict) -> Tuple[bool, int, str]:
        t0 = time.monotonic()
        try:
            async with self.session.get(p["health"], timeout=aiohttp.ClientTimeout(total=10), allow_redirects=False) as r:
                ms = int((time.monotonic() - t0) * 1000)
                return r.status == 200, ms, "" if r.status == 200 else f"HTTP {r.status}"
        except Exception as e:
            return False, int((time.monotonic() - t0) * 1000), type(e).__name__

    # ------------------------------------------------------------ Deploys (live)
    @tasks.loop(seconds=15)
    async def deploy_loop(self):
        for p in self.projects:
            try:
                await self.check_deploy(p)
            except Exception as e:
                log.warning("[%s] Deploy: %s", p["key"], e)
        self.state.save()

    def deploy_embed(self, p: dict, pend: dict, phase: str, took: Optional[float] = None) -> discord.Embed:
        repo, new = p["repo"], pend["sha"]
        e = discord.Embed(color={"run": ui.YELLOW, "ok": ui.GREEN, "fail": ui.RED}[phase], url=p.get("site"))
        e.title = {"run": f"🔨 {p['name']} wird deployed …", "ok": f"🚀 {p['name']} ist live",
                   "fail": f"⚠️ {p['name']}: Deploy hängt"}[phase]
        lines = pend.get("lines") or [f"{ui.commit_link(repo, new)} {pend.get('msg', '')}"]
        e.description = ui.lines_capped(lines, 3000)
        e.add_field(name="Stand", value=f"`{pend['old'][:7]}` → {ui.commit_link(repo, new)}")
        if phase == "run":
            e.add_field(name="Läuft seit", value=ui.ts(pend["since"]))
        else:
            e.add_field(name="Dauer", value=ui.dur(took or 0))
        if pend.get("n"):
            e.add_field(name="Änderungen", value=f"[{ui.plural(pend['n'], 'Commit', 'Commits')}](https://github.com/{repo}/compare/{pend['old'][:12]}...{new[:12]})")
        if phase == "fail":
            e.add_field(name="Problem", value=pend.get("why") or "–", inline=False)
        return e

    async def check_deploy(self, p: dict):
        sha = gitref.head_sha(p.get("git_dir", ""))
        if not sha:
            return
        st, now = self.state.project(p["key"]), time.time()
        known = st.get("deployed")
        if known is None:
            st["deployed"] = {"sha": sha, "at": now}
            return
        pend = st.get("pending")
        if sha == known["sha"] and not pend:
            return
        if not pend or pend["sha"] != sha:
            pend = await self.start_deploy(p, known["sha"], sha, now)
            st["pending"] = pend
        ok, why = await self.deploy_done(p, pend, now)
        if ok is None:
            return
        pend["why"] = why
        took = now - pend["since"]
        compare = f"https://github.com/{p['repo']}/compare/{pend['old'][:12]}...{sha[:12]}" if pend.get("n") else None
        view = link_view(("Seite öffnen", p.get("site")), ("Änderungen", compare))
        ch = self.chan(None, "deploys")
        e = self.deploy_embed(p, pend, "ok" if ok else "fail", took)
        if await self.edit(ch, pend.get("msg_id"), embed=e, view=view) is None:
            await self.send(ch, embed=e, view=view)
        if ok:
            await self.feed(f"🚀 **{p['name']}** ist live auf `{sha[:7]}` · {ui.dur(took)} · {pend.get('msg', '')}")
        else:
            await self.alert(discord.Embed(title=f"⚠️ {p['name']}: Deploy hängt", color=ui.RED, description=why))
        hist = st.setdefault("deploys", [])
        hist.insert(0, {"sha": sha, "at": now, "n": pend.get("n", 0), "msg": pend.get("msg", ""), "ok": ok, "took": round(took)})
        del hist[30:]
        st["deployed"] = {"sha": sha, "at": now}
        st.pop("pending", None)
        self.deploying.discard(p["key"])

    async def start_deploy(self, p: dict, old: str, new: str, now: float) -> dict:
        repo = p["repo"]
        pend = {"sha": new, "old": old, "since": now, "n": 0, "msg": "", "lines": []}
        try:
            cmp = await self.gh.compare(repo, old, new)
            commits = (cmp or {}).get("commits") or []
            if (cmp or {}).get("status") == "behind":
                pend["lines"] = ["Zurück auf einen älteren Stand."]
            elif commits:
                pend["n"] = len(commits)
                pend["lines"] = [commit_line(repo, c) for c in reversed(commits)]
            msg = commits[-1]["commit"]["message"] if commits else (await self.gh.commit(repo, new))["commit"]["message"]
            pend["msg"] = ui.first_line(msg, 120)
        except Exception as e:
            log.warning("[%s] Vergleich %s..%s: %s", p["key"], old[:7], new[:7], e)
        self.deploying.add(p["key"])
        if not p.get("self"):
            m = await self.send(self.chan(None, "deploys"), embed=self.deploy_embed(p, pend, "run"))
            pend["msg_id"] = m.id if m else None
            await self.feed(f"🔨 **{p['name']}** wird deployed · `{new[:7]}` · {pend['msg']}")
        return pend

    async def deploy_done(self, p: dict, pend: dict, now: float) -> Tuple[Optional[bool], str]:
        """(True = fertig, False = hängt, None = läuft noch; Grund)."""
        if p.get("self"):
            return True, ""                  # Forge läuft schon mit dem neuen Stand
        age = now - pend["since"]
        ok = True
        if p.get("health"):
            ok = (await self.check_health(p))[0]
        if self.containers is not None and p.get("compose"):
            rebuilt = docker.started_after(self.containers, p["compose"], pend["since"] - 5)
            running = [c for c in self.containers if c["project"] == p["compose"]]
            clean = not any(docker.bad(c) or c["health"] == "health: starting" for c in running)
            if rebuilt and ok and clean:
                return True, ""
            if not rebuilt and ok and age > DEPLOY_NO_RESTART:
                return True, ""              # nur Dateien geholt, kein Container neu gebaut
        elif ok and age > 45:
            return True, ""
        if age > DEPLOY_TIMEOUT:
            return False, "Seite antwortet nicht" if not ok else "Container laufen nicht sauber"
        return None, ""

    # ------------------------------------------------------------ Überwachung (jede Minute)
    @tasks.loop(seconds=60)
    async def monitor_loop(self):
        now = time.time()
        try:
            cpu, mem = self.host.cpu(), self.host.mem()
            self.host_now = {"cpu": cpu, "mem": mem, "load": self.host.load(), "uptime": self.host.uptime()}
            self.history.add_host(now, cpu, None if not mem else 100 * mem[0] / mem[1])
            for p in self.projects:
                if p.get("health"):
                    await self.watch_site(p, now)
            self.containers = await docker.containers(self.session, self.docker_api)
            await self.watch_containers()
            self.history.prune(now)
            await asyncio.to_thread(self.history.save)
            await self.update_presence()
            await self.update_dashboard(image=now - self.dash_image_at > 300)
        except Exception:
            log.exception("Überwachung")
        self.state.save()

    async def watch_site(self, p: dict, now: float):
        ok, ms, err = await self.check_health(p)
        self.last_health[p["key"]] = (ok, ms, err, now)
        self.history.add_health(p["key"], now, ms if ok else None)
        h, st = self.health[p["key"]], self.state.project(p["key"])
        ev = h.update(ok, now, err)
        site = site_name(p)
        inc = st.get("incident")
        alerts = self.chan(None, "alerts")
        if ev == "down" and not inc:
            e = discord.Embed(title=f"🔴 {site} antwortet nicht", color=ui.RED, url=p.get("site"),
                              description=f"**{h.last_error}** · seit {ui.ts(h.down_since)}\nWird jede Minute neu geprüft.")
            msg = await self.alert(e, view=link_view(("Seite öffnen", p.get("site"))))
            st["incident"] = {"msg": msg.id if msg else None, "since": h.down_since, "error": h.last_error}
        elif inc and not ok:
            await self.edit(alerts, inc.get("msg"), embed=discord.Embed(
                title=f"🔴 {site} antwortet nicht", color=ui.RED, url=p.get("site"),
                description=f"**{h.last_error}** · seit {ui.ts(inc['since'])} ({ui.dur(now - inc['since'])})\nWird jede Minute neu geprüft."))
        elif inc and ok:
            took = now - inc["since"]
            e = discord.Embed(title=f"✅ {site} ist wieder erreichbar", color=ui.GREEN, url=p.get("site"),
                              description=f"war {ui.dur(took)} weg ({inc.get('error')}) · wieder da seit {ui.ts(now)}")
            await self.edit(alerts, inc.get("msg"), embed=e, view=None)
            await self.feed(f"✅ **{site}** ist wieder erreichbar (war {ui.dur(took)} weg)")
            st.setdefault("incidents", []).insert(0, {"since": inc["since"], "took": round(took), "error": inc.get("error")})
            del st["incidents"][50:]
            st.pop("incident", None)

    async def watch_containers(self):
        if self.containers is None:
            return
        known = {p.get("compose") for p in self.projects if p.get("compose")}
        deploying = {self.by_key[k].get("compose") for k in self.deploying}
        alerted = self.state.data.setdefault("container_alerts", {})
        seen = set()
        for c in self.containers:
            if c["project"] not in known:
                continue
            name = f"{c['project']}/{c['service']}"
            seen.add(name)
            if docker.bad(c) and c["project"] not in deploying:
                self.cbad[name] = self.cbad.get(name, 0) + 1
                if self.cbad[name] == 2 and name not in alerted:
                    alerted[name] = time.time()
                    await self.alert(discord.Embed(title=f"🔴 Container {name} läuft nicht sauber", color=ui.RED,
                                                   description=f"`{c['status'] or c['state']}`"))
            elif not docker.bad(c):
                self.cbad.pop(name, None)
                if name in alerted:
                    alerted.pop(name)
                    await self.alert(discord.Embed(title=f"✅ Container {name} läuft wieder", color=ui.GREEN, description=f"`{c['status']}`"))
        for name in [n for n in alerted if n not in seen]:      # Container gibt es nicht mehr: Warnung vergessen
            alerted.pop(name)

    async def update_presence(self):
        bad = [p for p in self.projects if p.get("health") and self.state.project(p["key"]).get("incident")]
        first = next((p for p in self.projects if p.get("health")), None)
        if bad:
            text = f"🔴 {site_name(bad[0])} down"
        elif self.werkstatt.current:
            text = f"🛠️ arbeitet an #{self.werkstatt.current}"
        elif self.deploying:
            text = f"🔨 deployt {', '.join(self.by_key[k]['name'].title() for k in self.deploying)}"
        elif first and first["key"] in self.last_health:
            text = f"🟢 {site_name(first)} · {self.last_health[first['key']][1]} ms"
        else:
            text = "⚒️ bereit"
        if text != self.presence:
            self.presence = text
            await self.change_presence(activity=discord.CustomActivity(name=text))

    # ------------------------------------------------------------ Dashboard
    def problems(self) -> List[str]:
        out = []
        for p in self.projects:
            if p.get("health") and self.state.project(p["key"]).get("incident"):
                out.append(f"{site_name(p)} antwortet nicht")
            if p.get("backups"):
                b = checks.newest_backup(p["backups"])
                if b is None or (time.time() - b[1]) / 3600 > BACKUP_MAX_H:
                    out.append(f"Backup {p['name'].title()} fehlt")
        out += [f"Container {name}" for name in self.state.data.get("container_alerts", {})]
        return out

    def project_field(self, p: dict) -> Tuple[str, str]:
        st, now, repo = self.state.project(p["key"]), time.time(), p["repo"]
        lines = []
        if p.get("health"):
            lh = self.last_health.get(p["key"])
            state = "⚪ –" if not lh else (f"🟢 **{lh[1]} ms**" if lh[0] else f"🔴 **{lh[2]}**")
            if p["key"] in self.deploying:
                state = "🔨 **Deploy läuft**"
            up24, up7 = self.history.uptime(p["key"], now - 86400), self.history.uptime(p["key"], now - 7 * 86400)
            lines.append(state)
            if up24 is not None:
                lines.append(f"📶 24 h {up24:.2f} % · 7 T {up7:.2f} %")
        elif p["key"] in self.deploying:
            lines.append("🔨 **Deploy läuft**")
        live = st.get("deployed")
        if live:
            lines.append(f"🚀 {ui.commit_link(repo, live['sha'])} {ui.ts(live['at'])}")
        act = st.get("activity")
        if act:
            lines.append(f"📈 heute {act['today']} · 7 T {act['week']} Commits")
        prs = sum(v == "open" for v in (st.get("prs") or {}).values())
        if prs:
            lines.append(f"🔀 [{ui.plural(prs, 'offener PR', 'offene PRs')}](https://github.com/{repo}/pulls)")
        name = f"🌐 {site_name(p)}" if p.get("site") else f"⚒️ {p['name'].title()}"
        return name, "\n".join(lines) or "–"

    def server_field(self) -> str:
        h = self.host_now
        lines = []
        if h.get("cpu") is not None:
            lines.append(f"CPU `{ui.bar(h['cpu'] / 100)}` {h['cpu']:.0f} %")
        if h.get("mem"):
            u, t = h["mem"]
            lines.append(f"RAM `{ui.bar(u / t)}` {ui.gb(u)}")
        d = next((x for x in (checks.disk(p["git_dir"]) for p in self.projects if p.get("git_dir")) if x), None)
        if d:
            lines.append(f"Disk `{ui.bar(1 - d[0] / d[1])}` {ui.gb(d[0])} frei")
        extra = []
        if h.get("load"):
            extra.append(f"Load {h['load'][0]:.2f}")
        if h.get("uptime"):
            extra.append(f"an seit {ui.dur(h['uptime'])}")
        if extra:
            lines.append(" · ".join(extra))
        return "\n".join(lines) or "–"

    def container_field(self) -> Optional[str]:
        if self.containers is None:
            return None
        lines = []
        for proj, cs in docker.group(self.containers).items():
            ok = sum(not docker.bad(c) for c in cs)
            bad = [c["service"] for c in cs if docker.bad(c)]
            lines.append(f"{'🟢' if ok == len(cs) else '🔴'} **{proj}** {ok}/{len(cs)}" + (f" · ⚠️ {', '.join(bad)}" if bad else ""))
        return "\n".join(lines[:12]) or "–"

    def backup_field(self) -> Optional[str]:
        lines = []
        for p in self.projects:
            if not p.get("backups"):
                continue
            b = checks.newest_backup(p["backups"])
            if b is None:
                lines.append(f"⚠️ {p['name'].title()}: keins gefunden")
                continue
            age_h = (time.time() - b[1]) / 3600
            line = f"{'🟢' if age_h <= BACKUP_MAX_H else '⚠️'} {p['name'].title()} {ui.ts(b[1])}"
            if d := checks.disk(p["backups"]):
                line += f"\nBox {ui.gb(d[0])} frei"
            lines.append(line)
        return "\n".join(lines) or None

    def workshop_field(self) -> str:
        if self.werkstatt.problem():
            return "⚪ noch nicht eingerichtet"
        running, queued = self.werkstatt.counts()
        jobs = sorted(self.werkstatt.jobs.values(), key=lambda j: int(j["id"]), reverse=True)[:3]
        head = f"{'🔄' if running else '💤'} {running} läuft · {queued} wartet"
        return "\n".join([head] + [f"{JOB_ICON.get(j['status'], '·')} <#{j['thread']}>" for j in jobs])

    def dashboard_embed(self) -> discord.Embed:
        probs = self.problems()
        deploying = [self.by_key[k]["name"].title() for k in self.deploying]
        if probs:
            color, head = ui.RED, f"🔴 **{ui.plural(len(probs), 'Problem', 'Probleme')}**: " + " · ".join(probs)
        elif deploying:
            color, head = ui.YELLOW, f"🔨 **Deploy läuft**: {', '.join(deploying)}"
        else:
            color, head = ui.GREEN, "🟢 **Alles läuft**"
        e = discord.Embed(title="⚒️ kenzxo.dev · Live", color=color, description=f"{head}\nStand {ui.ts(time.time())}")
        for p in self.projects:
            name, value = self.project_field(p)
            e.add_field(name=name, value=value, inline=True)
        e.add_field(name="🖥️ Server", value=self.server_field(), inline=True)
        if (c := self.container_field()) is not None:
            e.add_field(name="📦 Container", value=c, inline=True)
        if (b := self.backup_field()):
            e.add_field(name="💾 Backups", value=b, inline=True)
        e.add_field(name="🛠️ Werkstatt", value=self.workshop_field(), inline=True)
        e.set_image(url="attachment://dashboard.png")
        e.set_footer(text="Jede Minute aktualisiert · Diagramm alle 5 Minuten")
        return e

    def dashboard_view(self) -> discord.ui.View:
        v = discord.ui.View(timeout=None)
        v.add_item(discord.ui.Button(label="Aktualisieren", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="forge:refresh:dash"))
        for p in self.projects:
            if p.get("site"):
                v.add_item(discord.ui.Button(label=site_name(p), url=p["site"]))
        return v

    def dashboard_png(self) -> bytes:
        now = time.time()
        health = {p["key"]: (site_name(p), self.history.since(p["key"], now - 86400)) for p in self.projects if p.get("health")}
        return charts.dashboard(health, self.history.host, now)

    async def update_dashboard(self, image: bool = False):
        ch = self.chan(None, "dashboard")
        if ch is None:
            return
        e, view = self.dashboard_embed(), self.dashboard_view()
        mid = self.state.get("dash_msg")
        if mid and not image:
            if await self.edit(ch, mid, embed=e, view=view) is not None:
                return
            mid = None
        png = await asyncio.to_thread(self.dashboard_png)
        self.dash_image_at = time.time()
        if mid and await self.edit(ch, mid, embed=e, view=view, attachments=[discord.File(io.BytesIO(png), "dashboard.png")]) is not None:
            return
        msg = await self.send(ch, embed=e, view=view, file=discord.File(io.BytesIO(png), "dashboard.png"))
        if msg:
            self.state.set("dash_msg", msg.id)

    # ------------------------------------------------------------ Projekt-Details (alle 10 Minuten)
    @tasks.loop(minutes=10)
    async def details_loop(self):
        for p in self.projects:
            try:
                await self.update_activity(p)
                await self.update_project_status(p)
                await self.check_alerts(p)
            except Exception as e:
                log.warning("[%s] Details: %s", p["key"], e)
        self.state.save()

    async def update_activity(self, p: dict):
        st = self.state.project(p["key"])
        week = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cs = await self.gh.commits(p["repo"], p.get("branch", "main"), 100, since=week)
        midnight = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        today = sum(1 for c in cs if discord.utils.parse_time(c["commit"]["committer"]["date"]).timestamp() >= midnight)
        st["activity"] = {"week": len(cs), "today": today, "at": time.time()}
        if time.time() - st.get("heat_at", 0) > 6 * 3600 or not st.get("heat"):
            weeks = await self.gh.activity(p["repo"])
            if weeks:
                st["heat"] = [{"week": w["week"], "days": w["days"], "total": w["total"]} for w in weeks]
                st["heat_at"] = time.time()
                st["heat_new"] = True

    def project_embed(self, p: dict) -> discord.Embed:
        st, repo, now = self.state.project(p["key"]), p["repo"], time.time()
        e = discord.Embed(title=f"{p['name']} · Status", url=p.get("site") or f"https://github.com/{repo}", color=ui.ORANGE)
        name, value = self.project_field(p)
        e.add_field(name=name, value=value, inline=False)
        hist = st.get("deploys") or []
        if hist:
            e.add_field(name="🚀 Letzte Deploys", inline=False, value=ui.lines_capped(
                [f"{'✅' if d.get('ok', True) else '⚠️'} {ui.commit_link(repo, d['sha'])} {ui.first_line(d['msg'], 60)} · {ui.ts(d['at'])}"
                 + (f" · {ui.dur(d['took'])}" if d.get("took") else "") for d in hist[:5]], 1000))
        if p.get("health"):
            incs = st.get("incidents") or []
            avg = self.history.avg_ms(p["key"], now - 86400)
            e.add_field(name="📶 Erreichbarkeit", inline=True, value=(f"Ø {avg:.0f} ms (24 h)\n" if avg else "")
                        + (f"letzte Störung {ui.ts(incs[0]['since'])} ({ui.dur(incs[0]['took'])})" if incs else "keine Störung bisher"))
        if self.containers is not None and p.get("compose"):
            cs = [c for c in self.containers if c["project"] == p["compose"]]
            if cs:
                e.add_field(name="📦 Container", inline=True, value="\n".join(
                    f"{docker.icon(c)} {c['service']} · {docker.uptime_text(c['status'])}" for c in cs)[:1024])
        if p.get("backups"):
            b = checks.newest_backup(p["backups"])
            e.add_field(name="💾 Backup", inline=True, value="⚠️ keins gefunden" if not b else f"{b[0]}\n{ui.ts(b[1])}")
        prs = sum(v == "open" for v in (st.get("prs") or {}).values())
        iss = sum(v == "open" for v in (st.get("issues") or {}).values())
        e.add_field(name="🐙 GitHub", inline=True, value=f"[{ui.plural(prs, 'offener PR', 'offene PRs')}](https://github.com/{repo}/pulls)\n"
                                                         f"[{ui.plural(iss, 'offenes Issue', 'offene Issues')}](https://github.com/{repo}/issues)")
        if st.get("heat"):
            e.set_image(url="attachment://aktivitaet.png")
        e.set_footer(text="Alle 10 Minuten aktualisiert")
        e.timestamp = discord.utils.utcnow()
        return e

    async def update_project_status(self, p: dict):
        ch, st = self.chan(p, "server"), self.state.project(p["key"])
        if ch is None:
            return
        e = self.project_embed(p)
        view = link_view(("GitHub", f"https://github.com/{p['repo']}"), ("Seite", p.get("site")))
        new_img = bool(st.pop("heat_new", False) and st.get("heat"))
        mid = st.get("status_msg")
        if mid and not new_img:
            if await self.edit(ch, mid, embed=e, view=view) is not None:
                return
            mid = None

        async def img():
            if not st.get("heat"):
                return None
            return discord.File(io.BytesIO(await asyncio.to_thread(charts.heatmap, st["heat"], p["name"])), "aktivitaet.png")
        if mid and (f := await img()) is not None and await self.edit(ch, mid, embed=e, view=view, attachments=[f]) is not None:
            return
        msg = await self.send(ch, embed=e, view=view, file=await img())
        if msg:
            st["status_msg"] = msg.id

    async def check_alerts(self, p: dict):
        st, now = self.state.project(p["key"]), time.time()
        if p.get("backups"):
            b = checks.newest_backup(p["backups"])
            key = b[0] if b else "-"
            if (b is None or (now - b[1]) / 3600 > BACKUP_MAX_H) and st.get("backup_alerted") != key:
                st["backup_alerted"] = key
                await self.alert(discord.Embed(title=f"🔴 {p['name']}: Backup fehlt", color=ui.RED,
                                               description="kein Backup gefunden" if b is None else f"letztes Backup {b[0]} von {ui.ts(b[1])}"))
        for label, path in (("Server", p.get("git_dir")), ("Storage Box", p.get("backups"))):
            d = checks.disk(path) if path else None
            if d and d[0] / d[1] < DISK_MIN and now - st.get(f"disk_alert_{label}", 0) > 86400:
                st[f"disk_alert_{label}"] = now
                await self.alert(discord.Embed(title=f"🔴 {p['name']}: Speicher knapp ({label})", color=ui.RED,
                                               description=f"nur noch {ui.gb(d[0])} frei von {ui.gb(d[1])}"))

    # ------------------------------------------------------------ Wochenbericht (Montag ab 9 Uhr)
    @tasks.loop(minutes=15)
    async def weekly_loop(self):
        now = datetime.now(TZ)
        key = now.strftime("%G-W%V")
        if self.state.get("weekly_sent") is None:      # erster Start: erst ab nächster Woche
            self.state.set("weekly_sent", key)
            return
        if now.weekday() != 0 or now.hour < 9 or self.state.get("weekly_sent") == key:
            return
        try:
            await self.send(self.chan(None, "feed"), embed=await self.weekly_embed())
            self.state.set("weekly_sent", key)
            self.state.save()
        except Exception as e:
            log.warning("Wochenbericht: %s", e)

    async def weekly_embed(self) -> discord.Embed:
        t = time.time()
        week = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        e = discord.Embed(title="📊 Wochenbericht", color=ui.ORANGE, description=f"Die letzten 7 Tage bis {ui.ts(t, 'f')}")
        for p in self.projects:
            st = self.state.project(p["key"])
            cs = await self.gh.commits(p["repo"], p.get("branch", "main"), 100, since=week)
            deps = [d for d in st.get("deploys", []) if d["at"] >= t - 7 * 86400]
            incs = [i for i in st.get("incidents", []) if i["since"] >= t - 7 * 86400]
            lines = [f"📝 {ui.plural(len(cs), 'Commit', 'Commits')} · 🚀 {ui.plural(len(deps), 'Deploy', 'Deploys')}"]
            if p.get("health"):
                up, avg = self.history.uptime(p["key"], t - 7 * 86400), self.history.avg_ms(p["key"], t - 7 * 86400)
                if up is not None:
                    lines.append(f"📶 {up:.2f} % erreichbar · Ø {avg or 0:.0f} ms · {ui.plural(len(incs), 'Störung', 'Störungen')}")
            jobs = [j for j in self.werkstatt.jobs.values() if j["project"] == p["key"] and j.get("created", 0) >= t - 7 * 86400]
            if jobs:
                lines.append(f"🛠️ {ui.plural(len(jobs), 'Auftrag', 'Aufträge')} · {sum(j['status'] == 'merged' for j in jobs)} gemergt")
            top = [ui.first_line(c["commit"]["message"], 60) for c in cs[:3]]
            if top:
                lines.append("\n".join(f"· {x}" for x in top))
            e.add_field(name=p["name"], value="\n".join(lines)[:1024], inline=False)
        return e

    # ------------------------------------------------------------ Deploy von Hand (über den Deployer)
    async def run_deploy(self, key: str, channel, by) -> None:
        p = self.by_key.get(key)
        if not p or not p.get("deploy") or not self.deployer:
            await channel.send("Für dieses Projekt ist kein Deploy eingerichtet.")
            return
        out: List[str] = []
        e = discord.Embed(title=f"🔨 Deploy {p['name']} läuft …", color=ui.YELLOW, description="```\n…\n```")
        e.set_footer(text=f"von {by.display_name}")
        msg = await channel.send(embed=e)
        last, code = 0.0, None
        try:
            async with self.session.post(f"{self.deployer.rstrip('/')}/deploy/{key}",
                                         headers={"X-Forge-Secret": os.environ.get("DEPLOY_SECRET", "")},
                                         timeout=aiohttp.ClientTimeout(total=DEPLOY_TIMEOUT)) as r:
                if r.status != 200:
                    raise RuntimeError(f"Deployer: {r.status} {await r.text()}")
                async for raw in r.content:
                    line = raw.decode("utf-8", "replace").rstrip()
                    if line.startswith("__EXIT__"):
                        code = int(line.split()[1])
                        continue
                    if line:
                        out.append(line[:150])
                    if time.time() - last > 2:
                        last = time.time()
                        e.description = "```\n" + "\n".join(out[-14:])[-3900:] + "\n```"
                        await msg.edit(embed=e)
        except Exception as ex:
            out.append(f"{type(ex).__name__}: {ex}")
        ok = code == 0
        e.title = f"{'✅' if ok else '❌'} Deploy {p['name']} {'durch' if ok else 'fehlgeschlagen'}"
        e.color = ui.GREEN if ok else ui.RED
        e.description = "```\n" + ("\n".join(out[-14:])[-3900:] or "(keine Ausgabe)") + "\n```"
        if ok:
            e.description += "\nDer Live-Stand erscheint gleich in #deploys."
        await msg.edit(embed=e)

    # ------------------------------------------------------------ Buttons
    async def on_interaction(self, i: discord.Interaction):
        if i.type != discord.InteractionType.component:
            return
        cid = (i.data or {}).get("custom_id", "")
        if not cid.startswith("forge:") or not self.ours(i.guild):
            return
        _, act, arg = cid.split(":", 2)
        if act == "refresh":
            await i.response.defer()
            if time.time() - self.refresh_at > 10:
                self.refresh_at = time.time()
                await self.update_dashboard(image=True)
            return
        if not self.is_owner(i.user):
            await i.response.send_message("Das darf nur der Owner.", ephemeral=True)
            return
        if act == "deploy":
            await i.response.send_message(f"🔨 Deploy {self.by_key[arg]['name']} startet …", ephemeral=True)
            await self.run_deploy(arg, i.channel, i.user)
            return
        job = self.werkstatt.jobs.get(arg)
        if job is None:
            await i.response.send_message("Diesen Auftrag gibt es nicht mehr.", ephemeral=True)
            return
        if act == "stop":
            ok = await self.werkstatt.stop(job)
            await i.response.send_message("⏹️ Wird gestoppt …" if ok else "Läuft gerade nicht.", ephemeral=True)
        elif act == "merge":
            if job["status"] != "done" or not job.get("pr"):
                await i.response.send_message("Hier gibt es nichts (mehr) zu mergen.", ephemeral=True)
                return
            await i.response.defer()
            try:
                sha = await self.werkstatt.merge(job)
            except Exception as ex:
                await i.followup.send(f"❌ Mergen ging nicht: {ex}")
                return
            p = self.by_key[job["project"]]
            await i.message.edit(view=link_view(("PR ansehen", job.get("pr_url"))))
            e = discord.Embed(color=ui.GREEN, title=f"✅ PR #{job['pr']} gemergt",
                              description=f"`{(sha or '')[:7]}` ist jetzt auf `{p.get('branch', 'main')}`.")
            if p.get("deploy") and self.deployer:
                v = discord.ui.View(timeout=None)
                v.add_item(discord.ui.Button(label=f"{p['name'].title()} deployen", emoji="🚀", style=discord.ButtonStyle.primary,
                                             custom_id=f"forge:deploy:{p['key']}"))
                await i.followup.send(embed=e, view=v)
            else:
                await i.followup.send(embed=e)
            self.state.save()
        elif act == "drop":
            await i.response.defer()
            try:
                await self.werkstatt.drop(job)
            except Exception as ex:
                await i.followup.send(f"❌ Ging nicht: {ex}")
                return
            await i.message.edit(view=None)
            await i.followup.send("🗑️ Verworfen: PR geschlossen, Zweig gelöscht.")
            self.state.save()

    # ------------------------------------------------------------ Nachrichten in Werkstatt-Threads
    async def on_message(self, m: discord.Message):
        if m.author.bot or not isinstance(m.channel, discord.Thread) or not self.ours(m.guild):
            return
        job = self.werkstatt.by_thread(m.channel.id)
        if job is None or not self.is_owner(m.author) or not (m.content or "").strip():
            return
        await self.werkstatt.follow(job, m.content.strip(), m.channel)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("DISCORD_TOKEN fehlt (in .env eintragen)")
    with open(os.environ.get("PROJECTS_PATH", "projects.json"), encoding="utf-8") as f:
        projects = json.load(f)
    gid = os.environ.get("GUILD_ID", "").strip()
    state_path = os.environ.get("STATE_PATH", "data/state.json")

    def make(content: bool) -> Forge:
        return Forge(projects, State(state_path), History(os.path.join(os.path.dirname(state_path) or ".", "history.json")),
                     os.environ.get("GITHUB_TOKEN", "").strip(), os.environ.get("GUILD_NAME", "kenzxo.dev"),
                     int(gid) if gid.isdigit() else None, content)
    try:
        make(True).run(token, log_handler=None)
    except discord.PrivilegedIntentsRequired:
        log.warning("Message Content Intent ist im Developer Portal aus: in Werkstatt-Threads nur /weiter")
        make(False).run(token, log_handler=None)
