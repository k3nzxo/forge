"""Forge: zeigt auf dem kenzxo.dev-Discord, was in den Projekten passiert (Commits, PRs, Issues, Deploys, Server).

Arbeitet nur auf EINEM Server (GUILD_NAME bzw. GUILD_ID). Auf allen anderen legt er nichts an und schreibt nichts."""
import json
import logging
import os
import time
from typing import Dict, List, Optional, Tuple

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from . import checks, events, gitref
from .github import GitHub
from .state import State

log = logging.getLogger("forge")

ORANGE, RED, GREEN, GREY, PURPLE = 0xF26B1F, 0xE5484D, 0x30A46C, 0x80838D, 0x8E4EC6
OVERVIEW, BOTCAT = "ÜBERSICHT", "BOT"
OVERVIEW_CHANNELS = [("feed", "Alles aus allen Projekten, kurz"), ("deploys", "Was live gegangen ist"),
                     ("alerts", "Seite down, Backup fehlt, Platz knapp")]
PROJECT_CHANNELS = [("commits", "Jeder Push auf den Hauptzweig"), ("github", "Pull Requests und Issues"),
                    ("server", "Aktueller Stand des Servers, wird laufend aktualisiert")]
BOT_CHANNELS = [("befehle", "/status · /commits · /deploys")]
DEPLOY_WAIT = 600        # so lange nach einem neuen Stand warten, bis die Seite wieder antwortet (s)
BACKUP_MAX_H = 27        # nächtliches Backup: älter als das = fehlt
DISK_MIN = 0.10          # weniger frei als das = Warnung
VERB = {"opened": "neu", "closed": "geschlossen", "merged": "gemergt", "reopened": "wieder offen"}
KIND_COLOR = {"opened": GREEN, "closed": RED, "merged": PURPLE, "reopened": GREEN}


def first_line(msg: str, n: int = 90) -> str:
    s = (msg or "").strip().splitlines()[0] if (msg or "").strip() else ""
    return s if len(s) <= n else s[:n - 1] + "…"


def ts(t: float, style: str = "R") -> str:
    return f"<t:{int(t)}:{style}>"


def commit_link(repo: str, sha: str) -> str:
    return f"[`{sha[:7]}`](https://github.com/{repo}/commit/{sha})"


def commit_line(repo: str, c: dict) -> str:
    return f"{commit_link(repo, c['sha'])} {first_line(c['commit']['message'])}"


def author(c: dict) -> str:
    return (c.get("author") or {}).get("login") or c["commit"]["author"]["name"]


def lines_capped(lines: List[str], limit: int = 3800) -> str:
    out, size = [], 0
    for i, line in enumerate(lines):
        if size + len(line) + 1 > limit:
            out.append(f"… und {len(lines) - i} weitere")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


class Forge(discord.Client):
    def __init__(self, projects: List[dict], state: State, gh_token: str, guild_name: str, guild_id: Optional[int]):
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.projects = projects
        self.by_key = {p["key"]: p for p in projects}
        self.state = state
        self.gh_token = gh_token
        self.guild_name, self.guild_id = guild_name, guild_id
        self.guild: Optional[discord.Guild] = None
        self.ch: Dict[Tuple[str, str], discord.TextChannel] = {}
        self.health = {p["key"]: events.Health() for p in projects}
        self.last_health: Dict[str, Tuple[bool, int, str, float]] = {}
        self.tree = app_commands.CommandTree(self)
        self.started = False

    # ------------------------------------------------------------ Start
    def ours(self, guild: Optional[discord.Guild]) -> bool:
        if guild is None:
            return False
        if self.guild_id:
            return guild.id == self.guild_id
        return guild.name.strip().lower() == self.guild_name.strip().lower()

    async def setup_hook(self):
        self.session = aiohttp.ClientSession()
        self.gh = GitHub(self.session, self.gh_token)
        self.add_commands()

    async def close(self):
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
        for loop in (self.github_loop, self.deploy_loop, self.health_loop, self.status_loop):
            loop.start()

    async def on_guild_join(self, guild: discord.Guild):
        if not self.ours(guild):
            log.info("zu fremdem Server hinzugefügt, wird ignoriert: %s", guild.name)

    async def ensure_layout(self, guild: discord.Guild):
        layout = [(OVERVIEW, OVERVIEW_CHANNELS)] + [(p["name"], PROJECT_CHANNELS) for p in self.projects] + [(BOTCAT, BOT_CHANNELS)]
        for cat_name, chans in layout:
            cat = discord.utils.find(lambda c: c.name.lower() == cat_name.lower(), guild.categories)
            if cat is None:
                cat = await guild.create_category(cat_name, reason="Forge: Aufbau")
            for name, topic in chans:
                ch = discord.utils.find(lambda c: c.name == name, cat.text_channels)
                if ch is None:
                    ch = await cat.create_text_channel(name, topic=topic, reason="Forge: Aufbau")
                self.ch[(cat_name, name)] = ch

    def chan(self, project: Optional[dict], name: str) -> Optional[discord.TextChannel]:
        return self.ch.get((project["name"] if project else OVERVIEW, name))

    async def send(self, ch: Optional[discord.TextChannel], content: Optional[str] = None, embed: Optional[discord.Embed] = None):
        if ch is None:
            return None
        try:
            return await ch.send(content=content, embed=embed)
        except discord.HTTPException as e:
            log.warning("senden in #%s ging nicht: %s", ch.name, e)
            return None

    async def feed(self, text: str):
        await self.send(self.chan(None, "feed"), text[:1900])

    async def alert(self, embed: discord.Embed):
        await self.send(self.chan(None, "alerts"), embed=embed)
        await self.feed(f"⚠️ {embed.title}")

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
            e = discord.Embed(title=f"{n} neue{'r' if n == 1 else ''} Commit{'' if n == 1 else 's'} auf {branch}", color=ORANGE,
                              description=lines_capped([commit_line(repo, c) for c in reversed(new)]))
            if rewritten:
                e.description = "Verlauf neu geschrieben oder sehr viele Commits, hier die neuesten:\n" + e.description
            else:
                e.url = f"https://github.com/{repo}/compare/{before[:12]}...{new[-1]['sha'][:12]}"
            e.set_footer(text=" · ".join(sorted({author(c) for c in new})))
            await self.send(self.chan(p, "commits"), embed=e)
            await self.feed(f"**{p['name']}** · {n} Commit{'' if n == 1 else 's'} auf `{branch}` · {first_line(new[-1]['commit']['message'], 70)}")
        for what, items, state_of, label in (("prs", await self.gh.pulls(repo), events.pr_state, "PR"),
                                             ("issues", await self.gh.issues(repo), lambda i: i["state"], "Issue")):
            changes, st[what] = events.item_changes(st.get(what), items, state_of)
            for kind, it in changes:
                e = discord.Embed(title=f"{label} #{it['number']} {VERB[kind]}: {first_line(it['title'], 200)}",
                                  url=it["html_url"], color=KIND_COLOR[kind])
                if kind == "opened" and it.get("body"):
                    e.description = it["body"][:300]
                e.set_footer(text=(it.get("user") or {}).get("login", ""))
                await self.send(self.chan(p, "github"), embed=e)
                await self.feed(f"**{p['name']}** · {label} #{it['number']} {VERB[kind]}: {first_line(it['title'], 80)}")

    # ------------------------------------------------------------ Deploys
    async def check_health(self, p: dict) -> Tuple[bool, int, str]:
        t0 = time.monotonic()
        try:
            async with self.session.get(p["health"], timeout=aiohttp.ClientTimeout(total=10), allow_redirects=False) as r:
                ms = int((time.monotonic() - t0) * 1000)
                return r.status == 200, ms, "" if r.status == 200 else f"HTTP {r.status}"
        except Exception as e:
            return False, int((time.monotonic() - t0) * 1000), type(e).__name__

    @tasks.loop(seconds=30)
    async def deploy_loop(self):
        for p in self.projects:
            try:
                await self.check_deploy(p)
            except Exception as e:
                log.warning("[%s] Deploy: %s", p["key"], e)
        self.state.save()

    async def check_deploy(self, p: dict):
        sha = gitref.head_sha(p.get("git_dir", ""))
        if not sha:
            return
        st, now = self.state.project(p["key"]), time.time()
        known = st.get("deployed")
        if known is None:
            st["deployed"] = {"sha": sha, "at": now}
            return
        if sha == known["sha"]:
            st.pop("pending", None)
            return
        pending = st.get("pending")
        if not pending or pending["sha"] != sha:
            pending = st["pending"] = {"sha": sha, "since": now}
        ok = True
        if p.get("health"):
            ok = (await self.check_health(p))[0]
            if not ok and now - pending["since"] < DEPLOY_WAIT:
                return      # Container bauen noch
        await self.post_deploy(p, known["sha"], sha, ok)
        st["deployed"] = {"sha": sha, "at": now}
        st.pop("pending", None)

    async def post_deploy(self, p: dict, old: str, new: str, ok: bool):
        repo, st = p["repo"], self.state.project(p["key"])
        cmp = await self.gh.compare(repo, old, new)
        commits = (cmp or {}).get("commits") or []
        status = (cmp or {}).get("status")
        if commits:
            msg = commits[-1]["commit"]["message"]
        else:
            try:
                msg = (await self.gh.get(f"/repos/{repo}/commits/{new}"))["commit"]["message"]
            except Exception:
                msg = ""
        e = discord.Embed(title=f"{p['name']} ist live: {new[:7]}", color=GREEN if ok else RED, url=p.get("site"))
        if status == "behind":
            e.description = f"Zurück auf einen älteren Stand.\n{commit_link(repo, new)} {first_line(msg)}"
        elif commits:
            e.description = lines_capped([commit_line(repo, c) for c in reversed(commits)])
            e.add_field(name="Änderungen", value=f"[{len(commits)} Commit{'' if len(commits) == 1 else 's'}](https://github.com/{repo}/compare/{old[:12]}...{new[:12]})")
        else:
            e.description = f"{commit_link(repo, new)} {first_line(msg)}"
        if p.get("health"):
            e.add_field(name="Seite", value="läuft" if ok else "antwortet nach 10 Minuten noch nicht ⚠️")
        await self.send(self.chan(None, "deploys"), embed=e)
        await self.feed(f"🚀 **{p['name']}** ist live auf `{new[:7]}` · {first_line(msg, 70)}")
        hist = st.setdefault("deploys", [])
        hist.insert(0, {"sha": new, "at": time.time(), "n": len(commits), "msg": first_line(msg, 120), "ok": ok})
        del hist[20:]

    # ------------------------------------------------------------ Erreichbarkeit
    @tasks.loop(seconds=60)
    async def health_loop(self):
        for p in self.projects:
            if not p.get("health"):
                continue
            ok, ms, err = await self.check_health(p)
            now = time.time()
            self.last_health[p["key"]] = (ok, ms, err, now)
            h = self.health[p["key"]]
            ev = h.update(ok, now, err)
            site = p.get("site", p["health"]).replace("https://", "")
            if ev == "down":
                await self.alert(discord.Embed(title=f"{site} antwortet nicht", color=RED, url=p.get("site"),
                                               description=f"{h.last_error} · seit {ts(h.down_since)}"))
            elif ev == "up":
                await self.alert(discord.Embed(title=f"{site} ist wieder erreichbar", color=GREEN, url=p.get("site"),
                                               description=f"war etwa {max(1, round(h.last_outage / 60))} Minuten weg"))

    # ------------------------------------------------------------ Status-Nachricht
    def status_embed(self, p: dict) -> discord.Embed:
        st, repo, now = self.state.project(p["key"]), p["repo"], time.time()
        e = discord.Embed(title=f"{p['name']} · Status", url=p.get("site"), color=ORANGE)
        if p.get("health"):
            lh = self.last_health.get(p["key"])
            e.add_field(name="Seite", inline=True, value="noch nicht geprüft" if not lh else
                        (f"🟢 läuft · {lh[1]} ms" if lh[0] else f"🔴 antwortet nicht · {lh[2]}"))
        dep = (st.get("deploys") or [None])[0]
        live = st.get("deployed")
        if live:
            text = commit_link(repo, live["sha"])
            if dep and dep["sha"] == live["sha"]:
                text += f" {dep['msg']}"
            e.add_field(name="Live", inline=True, value=f"{text}\nseit {ts(live['at'])}")
        if p.get("git_dir") and (d := checks.disk(p["git_dir"])):
            warn = " ⚠️" if d[0] / d[1] < DISK_MIN else ""
            e.add_field(name="Speicher Server", inline=True, value=f"{checks.gb(d[0])} frei von {checks.gb(d[1])}{warn}")
        if p.get("backups"):
            b = checks.newest_backup(p["backups"])
            if b is None:
                e.add_field(name="Backup", inline=True, value="⚠️ keins gefunden")
            else:
                old = " ⚠️" if (now - b[1]) / 3600 > BACKUP_MAX_H else ""
                val = f"{b[0]}\n{ts(b[1])}{old}"
                if d := checks.disk(p["backups"]):
                    val += f"\nStorage Box: {checks.gb(d[0])} frei"
                e.add_field(name="Backup", inline=True, value=val)
        prs = sum(v == "open" for v in (st.get("prs") or {}).values())
        iss = sum(v == "open" for v in (st.get("issues") or {}).values())
        e.add_field(name="GitHub", inline=True, value=f"[{prs} offene PRs](https://github.com/{repo}/pulls) · [{iss} offene Issues](https://github.com/{repo}/issues)")
        e.set_footer(text="Aktualisiert")
        e.timestamp = discord.utils.utcnow()
        return e

    @tasks.loop(minutes=5)
    async def status_loop(self):
        for p in self.projects:
            try:
                await self.update_status(p)
                await self.check_alerts(p)
            except Exception as e:
                log.warning("[%s] Status: %s", p["key"], e)
        self.state.save()

    async def update_status(self, p: dict):
        ch, st = self.chan(p, "server"), self.state.project(p["key"])
        if ch is None:
            return
        e = self.status_embed(p)
        if mid := st.get("status_msg"):
            try:
                await ch.get_partial_message(mid).edit(embed=e)
                return
            except discord.NotFound:
                pass
        msg = await self.send(ch, embed=e)
        if msg:
            st["status_msg"] = msg.id

    async def check_alerts(self, p: dict):
        st, now = self.state.project(p["key"]), time.time()
        if p.get("backups"):
            b = checks.newest_backup(p["backups"])
            key = b[0] if b else "-"
            if (b is None or (now - b[1]) / 3600 > BACKUP_MAX_H) and st.get("backup_alerted") != key:
                st["backup_alerted"] = key
                await self.alert(discord.Embed(title=f"{p['name']}: Backup fehlt", color=RED,
                                               description="kein Backup gefunden" if b is None else f"letztes Backup {b[0]} von {ts(b[1])}"))
        for label, path in (("Server", p.get("git_dir")), ("Storage Box", p.get("backups"))):
            d = path and checks.disk(path)
            if d and d[0] / d[1] < DISK_MIN and now - st.get(f"disk_alert_{label}", 0) > 86400:
                st[f"disk_alert_{label}"] = now
                await self.alert(discord.Embed(title=f"{p['name']}: Speicher knapp ({label})", color=RED,
                                               description=f"nur noch {checks.gb(d[0])} frei von {checks.gb(d[1])}"))

    # ------------------------------------------------------------ Befehle
    def add_commands(self):
        choices = [app_commands.Choice(name=p["name"], value=p["key"]) for p in self.projects]

        def pick(choice: Optional[app_commands.Choice[str]]) -> dict:
            return self.by_key[choice.value] if choice else self.projects[0]

        async def allowed(i: discord.Interaction) -> bool:
            if self.ours(i.guild):
                return True
            await i.response.send_message("Forge ist nur auf kenzxo.dev aktiv.", ephemeral=True)
            return False

        @self.tree.command(name="status", description="Stand von Seite, Server, Backup und GitHub")
        @app_commands.describe(projekt="Welches Projekt")
        @app_commands.choices(projekt=choices)
        async def status(i: discord.Interaction, projekt: Optional[app_commands.Choice[str]] = None):
            if not await allowed(i):
                return
            p = pick(projekt)
            if p.get("health"):
                ok, ms, err = await self.check_health(p)
                self.last_health[p["key"]] = (ok, ms, err, time.time())
            await i.response.send_message(embed=self.status_embed(p))

        @self.tree.command(name="commits", description="Die letzten Commits")
        @app_commands.describe(projekt="Welches Projekt", anzahl="Wie viele (1–20)")
        @app_commands.choices(projekt=choices)
        async def commits(i: discord.Interaction, projekt: Optional[app_commands.Choice[str]] = None,
                          anzahl: app_commands.Range[int, 1, 20] = 5):
            if not await allowed(i):
                return
            p = pick(projekt)
            await i.response.defer()
            try:
                cs = await self.gh.commits(p["repo"], p.get("branch", "main"), anzahl)
            except Exception as ex:
                await i.followup.send(f"GitHub antwortet gerade nicht: {ex}")
                return
            e = discord.Embed(title=f"{p['name']} · letzte {len(cs)} Commits", url=f"https://github.com/{p['repo']}/commits",
                              color=ORANGE, description=lines_capped(
                                  [f"{commit_line(p['repo'], c)} · {author(c)} · {ts(discord.utils.parse_time(c['commit']['committer']['date']).timestamp())}" for c in cs]))
            await i.followup.send(embed=e)

        @self.tree.command(name="deploys", description="Die letzten Deploys")
        @app_commands.describe(projekt="Welches Projekt")
        @app_commands.choices(projekt=choices)
        async def deploys(i: discord.Interaction, projekt: Optional[app_commands.Choice[str]] = None):
            if not await allowed(i):
                return
            p = pick(projekt)
            hist = self.state.project(p["key"]).get("deploys") or []
            if not hist:
                await i.response.send_message(f"Für {p['name']} hat Forge noch keinen Deploy gesehen.")
                return
            lines = [f"{commit_link(p['repo'], d['sha'])} {d['msg']} · {d['n']} Commits · {ts(d['at'])}{'' if d.get('ok', True) else ' ⚠️'}" for d in hist[:10]]
            await i.response.send_message(embed=discord.Embed(title=f"{p['name']} · letzte Deploys", color=GREEN, description=lines_capped(lines)))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("DISCORD_TOKEN fehlt (in .env eintragen)")
    with open(os.environ.get("PROJECTS_PATH", "projects.json"), encoding="utf-8") as f:
        projects = json.load(f)
    gid = os.environ.get("GUILD_ID", "").strip()
    bot = Forge(projects, State(os.environ.get("STATE_PATH", "data/state.json")), os.environ.get("GITHUB_TOKEN", "").strip(),
                os.environ.get("GUILD_NAME", "kenzxo.dev"), int(gid) if gid.isdigit() else None)
    bot.run(token, log_handler=None)
