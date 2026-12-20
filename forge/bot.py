"""Forge: the workstation on the kenzxo.dev Discord.

Live dashboard, control panel, task board, commits/PRs/issues, live deploys, incidents, server and container status,
weekly report and the workshop with Claude workers. Only works on ONE server (GUILD_NAME or GUILD_ID)."""
import asyncio
import io
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks as loops

from . import charts, checks, docker, events, gitref, panels, ui
from . import projects as projmod
from . import routines as routines_mod
from .extras import QUICK, Extras
from .ops import Ops
from .commands import add_commands
from .github import GitHub
from .history import History
from .metrics import Host
from .state import State
from .ops import PREVIEW_HOURS
from .tidy import Tidy
from .werkstatt import GENERAL, KINDS, Werkstatt

log = logging.getLogger("forge")
TZ = ZoneInfo("Europe/Berlin")
ASSETS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets")

# (key, name, old names, topic, read only)
HQ = [("dashboard", "📊・dashboard", ["dashboard"], "Everything live at a glance", True),
      ("control", "⚡・control", ["🎛・control"], "Control panel: deploy, restart, logs, hand work to Claude workers", True),
      ("feed", "📰・feed", ["feed"], "Everything from every project, one line each · weekly report on Mondays", True),
      ("deploys", "🚀・deploys", ["deploys"], "What is going live and what went live", True),
      ("alerts", "🚨・alerts", ["alerts"], "Site down, container down, backup missing, disk almost full", True)]
PROJECT_CHANNELS = [("commits", "📝・commits", ["commits"], "Every push to the main branch", True),
                    ("github", "🔀・pull-requests", ["github"], "Pull requests and issues", True),
                    ("status", "📈・status", ["server"], "Project status, kept up to date", True)]
WORKSHOP = [("chat", "💡・chat", [], "Anything that is not about a project: just write here, every message gets its own thread", False),
            ("jobs", "🔧・jobs", ["auftraege", "🛠・jobs"], "Claude workers: one thread per job. Start one in #control or with /job", True),
            ("board", "📋・board", [], "Task board: collect work and hand it to a worker with one click", True),
            ("routines", "⏰・routines", [], "Jobs that run on a schedule: dependency updates, security reviews, your own", True)]
SYSTEM = [("commands", "💬・commands", ["befehle", "⌨・commands"], "Slash commands · /help shows everything", False),
          ("audit", "🧾・audit", [], "Everything Forge did on your behalf, with full output", True),
          ("archive", "🗂・archive", [], "Every night: yesterday's messages of the busy channels as one log file per channel", True)]
DEPLOY_TIMEOUT = 900     # a deploy taking longer than this counts as stuck (s)
DEPLOY_NO_RESTART = 240  # no container rebuilt, site is up: report as done after this long
BACKUP_MAX_H = 27
BACKUP_RETRY_H = 20
DISK_MIN = 0.10
VERB = {"opened": "opened", "closed": "closed", "merged": "merged", "reopened": "reopened"}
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
    return (p.get("site") or p.get("health") or p.get("title") or p["name"]).replace("https://", "").rstrip("/")


class Forge(Ops, Extras, Tidy, discord.Client):
    def __init__(self, projects: List[dict], state: State, history: History, gh_token: str, guild_name: str,
                 guild_id: Optional[int], message_content: bool = True):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = message_content
        intents.dm_messages = True              # phone inbox: text, voice and screenshots by DM
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.projects = projects
        self.by_key = {p["key"]: p for p in projects}
        self.by_key.setdefault(GENERAL["key"], GENERAL)   # general questions (not in self.projects)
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
        self.refresh_at: Dict[str, float] = {}
        self.presence = ""
        self.tree = app_commands.CommandTree(self)
        self.werkstatt = Werkstatt(self)
        self.werkstatt.on_change = self.workshop_changed
        self.pending_panels: Optional[asyncio.Task] = None
        self.background: set = set()
        self.gh_cache: Dict[str, dict] = {}       # last GitHub lists per project (for the channel cards)
        self.started = False

    # ------------------------------------------------------------ basics
    @property
    def owner_id(self) -> Optional[int]:
        oid = os.environ.get("OWNER_ID", "").strip()
        if oid.isdigit():
            return int(oid)
        return self.guild.owner_id if self.guild else None

    @property
    def icon_url(self) -> Optional[str]:
        return self.user.display_avatar.url if self.user else None

    def title(self, p: dict) -> str:
        return p.get("title") or p["name"].title()

    @property
    def code_projects(self) -> List[dict]:
        """Projects with a GitHub repo: commits, workshop, routines. The others are only watched (site, containers, backups)."""
        return [p for p in self.projects if p.get("repo")]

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
        self.werkstatt.session = self.session
        self.werkstatt.on_delivered = self.job_delivered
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
            log.info("ignoring other servers: %s", ", ".join(others))
        guild = next((g for g in self.guilds if self.ours(g)), None)
        if guild is None:
            log.warning("server %r not found: Forge does nothing until it is invited there", self.guild_id or self.guild_name)
            return
        self.guild = guild
        if self.started:
            return
        self.started = True
        await self.ensure_layout(guild)
        await self.ensure_icon(guild)
        await self.ensure_roles(guild)
        await self.werkstatt.check_runner()
        await self.finish_open_action()
        self.tree.copy_global_to(guild=guild)      # commands only on this server, never global
        await self.tree.sync(guild=guild)
        log.info("ready on %s (%s)", guild.name, guild.id)
        self.werkstatt.start()
        await self.update_panels()
        await self.update_infos()
        for loop in (self.github_loop, self.deploy_loop, self.monitor_loop, self.details_loop, self.weekly_loop, self.minute_loop):
            loop.start()

    async def on_guild_join(self, guild: discord.Guild):
        if not self.ours(guild):
            log.info("added to a foreign server, ignoring it: %s", guild.name)

    # ------------------------------------------------------------ channels
    def layout(self) -> List[Tuple[str, str, List[str], list]]:
        return ([("hq", "📡 HQ", ["ÜBERSICHT", "⚒ HQ"], HQ)]
                + [(p["key"], f"{p.get('cat_emoji') or p.get('emoji', '◆')} {self.title(p).upper()}", [p["name"], f"{p.get('emoji', '◆')} {self.title(p).upper()}"],
                    PROJECT_CHANNELS if p.get("repo") else PROJECT_CHANNELS[2:]) for p in self.projects]
                + [("workshop", "🔧 WORKSHOP", ["WERKSTATT", "🛠 WORKSHOP"], WORKSHOP), ("system", "🤖 SYSTEM", ["BOT"], SYSTEM)])

    def overwrites(self, guild: discord.Guild) -> dict:
        return {guild.default_role: discord.PermissionOverwrite(send_messages=False, add_reactions=False, create_public_threads=False,
                                                                create_private_threads=False),
                guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True, attach_files=True,
                                                      read_message_history=True, create_public_threads=True,
                                                      send_messages_in_threads=True, manage_threads=True, manage_messages=True)}

    async def attempt(self, coro, what: str):
        try:
            return await coro
        except discord.HTTPException as e:
            log.warning("%s: %s", what, e)
            return None

    async def ensure_layout(self, guild: discord.Guild):
        ids = self.state.data.setdefault("layout", {})
        cats = []
        for ck, cname, caliases, chans in self.layout():
            cat = guild.get_channel(ids.get(ck) or 0)
            if not isinstance(cat, discord.CategoryChannel):
                names = {n.lower() for n in [cname] + caliases}
                cat = discord.utils.find(lambda c: c.name.lower() in names, guild.categories)
            if cat is None:
                cat = await guild.create_category(cname, reason="Forge: setup")
            elif cat.name != cname and ids.get(f"{ck}#name") != cname:
                await self.attempt(cat.edit(name=cname, reason="Forge: setup"), f"rename category {cat.name}")
            ids[ck], ids[f"{ck}#name"] = cat.id, cname
            cats.append(cat)
            mine = []
            for key, name, aliases, topic, ro in chans:
                ch = guild.get_channel(ids.get(f"{ck}/{key}") or 0)
                if not isinstance(ch, discord.TextChannel):
                    names = {name, *aliases}
                    ch = discord.utils.find(lambda c: c.name in names, cat.text_channels)
                if ch is None:
                    ch = await self.attempt(cat.create_text_channel(name, topic=topic, overwrites=self.overwrites(guild) if ro else {},
                                                                    reason="Forge: setup"), f"create #{name}")
                    if ch is None:
                        ch = await cat.create_text_channel(name, topic=topic, reason="Forge: setup")
                else:
                    change = {}
                    if ch.name != name and ids.get(f"{ck}/{key}#name") != name:
                        change["name"] = name
                    if (ch.topic or "") != topic:
                        change["topic"] = topic
                    if ch.category_id != cat.id:
                        change["category"] = cat
                    if change:
                        await self.attempt(ch.edit(**change, reason="Forge: setup"), f"update #{ch.name}")
                    if ro and ch.overwrites_for(guild.default_role).send_messages is not False:
                        await self.attempt(ch.edit(overwrites={**ch.overwrites, **self.overwrites(guild)}), f"lock #{ch.name}")
                ids[f"{ck}/{key}"], ids[f"{ck}/{key}#name"] = ch.id, name
                self.ch[(ck, key)] = ch
                mine.append(ch)
            await self.order(mine, cat)
        await self.order(cats)
        self.state.save()

    async def order(self, chans: list, cat=None):
        if [c.id for c in sorted(chans, key=lambda c: c.position)] == [c.id for c in chans]:
            return
        for n, c in enumerate(chans):
            kw = {"beginning": True} if n == 0 else {"after": chans[n - 1]}
            if cat is not None:
                kw["category"] = cat
            await self.attempt(c.move(**kw), f"move {c.name}")

    async def ensure_icon(self, guild: discord.Guild):
        path = os.path.join(ASSETS, "server.png")
        if guild.icon is None and os.path.exists(path):
            with open(path, "rb") as f:
                await self.attempt(guild.edit(icon=f.read(), reason="Forge: server icon"), "server icon")

    def chan(self, project: Optional[dict], name: str) -> Optional[discord.TextChannel]:
        return self.ch.get((project["key"] if project else "hq", name))

    def chan_key(self, cat: str, name: str) -> Optional[discord.TextChannel]:
        return self.ch.get((cat, name))

    async def send(self, ch, content: Optional[str] = None, embed: Optional[discord.Embed] = None, view=None, file=None,
                   ping: bool = False):
        if ch is None:
            return None
        kw = {}
        if content is not None:
            kw["content"] = content
        if embed is not None:
            kw["embed"] = embed
        if view is not None:
            kw["view"] = view
        if file is not None:
            kw["file"] = file
        if ping:
            kw["allowed_mentions"] = discord.AllowedMentions(users=True)
        try:
            return await ch.send(**kw)
        except discord.HTTPException as e:
            log.warning("sending to #%s failed: %s", getattr(ch, "name", "?"), e)
            return None

    async def edit(self, ch, mid: Optional[int], **kw):
        """Edit a message. None = does not exist (any more), False = other error."""
        if ch is None or not mid:
            return None
        try:
            return await ch.get_partial_message(mid).edit(**kw)
        except discord.NotFound:
            return None
        except discord.HTTPException as e:
            log.warning("editing in #%s failed: %s", getattr(ch, "name", "?"), e)
            return False

    async def upsert(self, ch, key: str, make_file=None, **kw):
        """Keep one message per key up to date (state[key] = message id)."""
        if ch is None:
            return
        mid = self.state.get(key)
        if mid:
            extra = {"attachments": [make_file()]} if make_file else {}
            if await self.edit(ch, mid, **kw, **extra) is not None:
                return
        msg = await self.send(ch, file=make_file() if make_file else None, **kw)
        if msg:
            self.state.set(key, msg.id)
            self.state.save()

    async def feed(self, text: str):
        await self.send(self.chan(None, "feed"), text[:1900])

    async def alert(self, embed: discord.Embed, view=None, ping: bool = False, critical: bool = False):
        """ping: mention the owner. At night (quiet hours) only critical alerts ping."""
        ping = ping and (critical or not self.quiet_now())
        mention = f"<@{self.owner_id}>" if ping and self.owner_id else None
        msg = await self.send(self.chan(None, "alerts"), mention, embed=embed, view=view, ping=ping)
        await self.feed(embed.title or "")
        return msg

    async def audit(self, text: str, embed: Optional[discord.Embed] = None):
        return await self.send(self.chan_key("system", "audit"), text[:1900] if text else None, embed=embed)

    # ------------------------------------------------------------ GitHub
    @loops.loop(seconds=60)
    async def github_loop(self):
        for p in self.code_projects:
            try:
                await self.check_github(p)
            except Exception as e:
                log.warning("[%s] GitHub: %s", p["key"], e)
        self.state.save()

    async def check_github(self, p: dict):
        repo, branch, st = p["repo"], p.get("branch", "main"), self.state.project(p["key"])
        commits = await self.gh.commits(repo, branch, 50)
        cache = self.gh_cache.setdefault(p["key"], {})
        cache["commits"] = commits[:8]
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
            e = discord.Embed(title=f"{ui.plural(n, 'new commit')} on {branch}", color=ui.ORANGE,
                              description=ui.lines_capped([commit_line(repo, c, stats.get(c["sha"])) for c in reversed(new)]))
            url = None
            if rewritten:
                e.description = "History was rewritten or there are many commits, here are the newest:\n" + e.description
            else:
                url = e.url = f"https://github.com/{repo}/compare/{before[:12]}...{new[-1]['sha'][:12]}"
            if stats:
                add = sum(s.get("additions", 0) for s in stats.values())
                dele = sum(s.get("deletions", 0) for s in stats.values())
                e.add_field(name="Size", value=f"`+{add} −{dele}`")
            e.set_author(name=self.title(p), icon_url=self.icon_url)
            e.set_footer(text=" · ".join(sorted({ui.author(c) for c in new})))
            await self.send(self.chan(p, "commits"), embed=e, view=link_view(("View changes", url)))
            await self.feed(f"📝 **{self.title(p)}** · {ui.plural(n, 'commit')} on `{branch}` · {ui.first_line(new[-1]['commit']['message'], 70)}")
        pulls, issues = await self.gh.pulls(repo), await self.gh.issues(repo)
        cache["pulls"] = [x for x in pulls if x.get("state") == "open"][:8]
        cache["issues"] = [x for x in issues if x.get("state") == "open" and "pull_request" not in x][:8]
        for what, items, state_of, label in (("prs", pulls, events.pr_state, "PR"),
                                             ("issues", issues, lambda i: i["state"], "Issue")):
            changes, st[what] = events.item_changes(st.get(what), items, state_of)
            for kind, it in changes:
                e = discord.Embed(title=f"{label} #{it['number']} {VERB[kind]}: {ui.first_line(it['title'], 200)}",
                                  url=it["html_url"], color=KIND_COLOR[kind])
                if kind == "opened" and it.get("body"):
                    e.description = it["body"][:300]
                e.set_author(name=self.title(p), icon_url=self.icon_url)
                e.set_footer(text=(it.get("user") or {}).get("login", ""))
                await self.send(self.chan(p, "github"), embed=e)
                icon = "🟣" if kind == "merged" else ("🔀" if label == "PR" else "🐞")
                await self.feed(f"{icon} **{self.title(p)}** · {label} #{it['number']} {VERB[kind]}: {ui.first_line(it['title'], 80)}")

    # ------------------------------------------------------------ reachability
    async def check_health(self, p: dict) -> Tuple[bool, int, str]:
        t0 = time.monotonic()
        try:
            async with self.session.get(p["health"], timeout=aiohttp.ClientTimeout(total=10), allow_redirects=False) as r:
                ms = int((time.monotonic() - t0) * 1000)
                return r.status == 200, ms, "" if r.status == 200 else f"HTTP {r.status}"
        except Exception as e:
            return False, int((time.monotonic() - t0) * 1000), type(e).__name__

    # ------------------------------------------------------------ deploys (live)
    @loops.loop(seconds=15)
    async def deploy_loop(self):
        for p in self.projects:
            try:
                await self.check_deploy(p)
            except Exception as e:
                log.warning("[%s] deploy: %s", p["key"], e)
        self.state.save()

    def deploy_embed(self, p: dict, pend: dict, phase: str, took: Optional[float] = None) -> discord.Embed:
        repo, new = p["repo"], pend["sha"]
        e = discord.Embed(color={"run": ui.YELLOW, "ok": ui.GREEN, "fail": ui.RED}[phase], url=p.get("site"))
        e.title = {"run": f"🔨 Deploying {self.title(p)} …", "ok": f"🚀 {self.title(p)} is live",
                   "fail": f"⚠️ {self.title(p)}: deploy is stuck"}[phase]
        lines = pend.get("lines") or [f"{ui.commit_link(repo, new)} {pend.get('msg', '')}"]
        e.description = ui.lines_capped(lines, 3000)
        e.add_field(name="Version", value=f"`{pend['old'][:7]}` → {ui.commit_link(repo, new)}")
        if phase == "run":
            e.add_field(name="Started", value=ui.ts(pend["since"]))
        else:
            e.add_field(name="Took", value=ui.dur(took or 0))
        if pend.get("n"):
            e.add_field(name="Changes", value=f"[{ui.plural(pend['n'], 'commit')}](https://github.com/{repo}/compare/{pend['old'][:12]}...{new[:12]})")
        snap = self.state.project(p["key"]).get("snapshot")
        if p.get("db") and snap and snap["at"] > pend["since"] - 3600:
            e.add_field(name="🗄️ Database", inline=False, value=(
                "⚠️ **This deploy changes the database schema.** " if pend.get("schema") else "")
                + f"Snapshot taken before the deploy: `{snap['file']}` ({snap.get('size', 0) / 1e6:.1f} MB)")
        elif pend.get("schema"):
            e.add_field(name="🗄️ Database", value="⚠️ This deploy changes the database schema.", inline=False)
        if phase == "fail":
            e.add_field(name="Problem", value=pend.get("why") or "–", inline=False)
        e.set_author(name=self.title(p), icon_url=self.icon_url)
        return e

    async def check_deploy(self, p: dict):
        sha = gitref.head_sha(p.get("git_dir") or "")
        if not sha:
            sha = await self.remote_head(p)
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
        snap = st.get("snapshot")
        dump = snap["file"] if p.get("db") and snap and snap["at"] > pend["since"] - 3600 else None
        view = self.deploy_view(p, sha, compare, dump)
        ch = self.chan(None, "deploys")
        smoke_ok, smoke = (await self.smoke(p)) if ok else (True, "")
        e = self.deploy_embed(p, pend, "ok" if ok else "fail", took)
        if smoke:
            e.add_field(name="Smoke check", value=smoke, inline=False)
        if not smoke_ok:
            e.color = ui.YELLOW
            await self.alert(discord.Embed(title=f"⚠️ {self.title(p)}: pages fail after the deploy", color=ui.RED, description=smoke
                                           + "\nRoll back with the button in 🚀 deploys if this is the deploy's fault."), ping=True)
        if await self.edit(ch, pend.get("msg_id"), embed=e, view=view) is None:
            await self.send(ch, embed=e, view=view)
        if ok:
            await self.feed(f"🚀 **{self.title(p)}** is live on `{sha[:7]}` · {ui.dur(took)} · {pend.get('msg', '')}")
        else:
            await self.alert(discord.Embed(title=f"⚠️ {self.title(p)}: deploy is stuck", color=ui.RED, description=why), ping=True, critical=True)
        hist = st.setdefault("deploys", [])
        hist.insert(0, {"sha": sha, "old": pend["old"], "at": now, "n": pend.get("n", 0), "msg": pend.get("msg", ""), "ok": ok,
                        "took": round(took), "smoke": smoke, "dump": dump})
        if ok and not p.get("self") and p.get("site"):
            task = asyncio.create_task(self.lighthouse_after_deploy(p, pend.get("msg_id")))
            self.background.add(task)
            task.add_done_callback(self.background.discard)
        if pend.get("msg_id") and len(hist) > 1 and hist[1].get("msg_id"):
            await self.edit(ch, hist[1]["msg_id"], view=link_view(("Open site", p.get("site"))))   # only the newest can roll back
        hist[0]["msg_id"] = pend.get("msg_id")
        del hist[30:]
        st["deployed"] = {"sha": sha, "at": now}
        st.pop("pending", None)
        self.deploying.discard(p["key"])
        self.schedule_panels()

    async def start_deploy(self, p: dict, old: str, new: str, now: float) -> dict:
        repo = p["repo"]
        pend = {"sha": new, "old": old, "since": now, "n": 0, "msg": "", "lines": []}
        try:
            cmp = await self.gh.compare(repo, old, new)
            commits = (cmp or {}).get("commits") or []
            if (cmp or {}).get("status") == "behind":
                pend["lines"] = ["Back to an older version."]
            elif commits:
                pend["n"] = len(commits)
                pend["lines"] = [commit_line(repo, c) for c in reversed(commits)]
            paths = p.get("schema_paths") or []
            if paths and any(f.get("filename") in paths for f in (cmp or {}).get("files") or []):
                pend["schema"] = True
            msg = commits[-1]["commit"]["message"] if commits else (await self.gh.commit(repo, new))["commit"]["message"]
            pend["msg"] = ui.first_line(msg, 120)
        except Exception as e:
            log.warning("[%s] compare %s..%s: %s", p["key"], old[:7], new[:7], e)
        self.deploying.add(p["key"])
        if not p.get("self"):
            m = await self.send(self.chan(None, "deploys"), embed=self.deploy_embed(p, pend, "run"))
            pend["msg_id"] = m.id if m else None
            await self.feed(f"🔨 Deploying **{self.title(p)}** · `{new[:7]}` · {pend['msg']}")
        return pend

    async def deploy_done(self, p: dict, pend: dict, now: float) -> Tuple[Optional[bool], str]:
        """(True = done, False = stuck, None = still running; reason)."""
        if p.get("self"):
            return True, ""                  # Forge already runs the new version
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
                return True, ""              # only files pulled, no container rebuilt
        elif ok and age > 45:
            return True, ""
        if age > DEPLOY_TIMEOUT:
            return False, "Site does not respond" if not ok else "Containers are not running cleanly"
        return None, ""

    # ------------------------------------------------------------ monitoring (every minute)
    @loops.loop(seconds=60)
    async def monitor_loop(self):
        now = time.time()
        try:
            cpu, mem = self.host.cpu(), self.host.mem()
            self.host_now = {"cpu": cpu, "mem": mem, "load": self.host.load(), "uptime": self.host.uptime(), "cores": self.host.cores()}
            self.history.add_host(now, cpu, None if not mem else 100 * mem[0] / mem[1])
            for p in self.projects:
                if p.get("health"):
                    await self.watch_site(p, now)
            self.containers = await docker.containers(self.session, self.docker_api)
            await self.watch_containers()
            await self.scan_errors()
            await self.watch_restarts()
            await self.werkstatt.check_runner()
            self.write_status()
            self.history.prune(now)
            await asyncio.to_thread(self.history.save)
            await self.update_presence()
            await self.update_dashboard()
        except Exception:
            log.exception("monitoring")
        self.state.save()

    async def watch_site(self, p: dict, now: float):
        ok, ms, err = await self.check_health(p)
        self.last_health[p["key"]] = (ok, ms, err, now)
        self.history.add_health(p["key"], now, ms if ok else None)
        self.record_day(p["key"], ok)
        h, st = self.health[p["key"]], self.state.project(p["key"])
        ev = h.update(ok, now, err)
        site = site_name(p)
        inc = st.get("incident")
        alerts = self.chan(None, "alerts")
        if ev == "down" and not inc:
            e = discord.Embed(title=f"🔴 {site} is down", color=ui.RED, url=p.get("site"),
                              description=f"**{h.last_error}** · since {ui.ts(h.down_since)}\nChecked again every minute.")
            msg = await self.alert(e, view=link_view(("Open site", p.get("site"))), ping=True, critical=True)
            st["incident"] = {"msg": msg.id if msg else None, "since": h.down_since, "error": h.last_error}
            self.schedule_panels()
        elif inc and not ok:
            await self.edit(alerts, inc.get("msg"), embed=discord.Embed(
                title=f"🔴 {site} is down", color=ui.RED, url=p.get("site"),
                description=f"**{h.last_error}** · since {ui.ts(inc['since'])} ({ui.dur(now - inc['since'])})\nChecked again every minute."))
        elif inc and ok:
            took = now - inc["since"]
            e = discord.Embed(title=f"✅ {site} is back up", color=ui.GREEN, url=p.get("site"),
                              description=f"was down for {ui.dur(took)} ({inc.get('error')}) · back since {ui.ts(now)}")
            await self.edit(alerts, inc.get("msg"), content="", embed=e, view=None)
            await self.feed(f"✅ **{site}** is back up (was down for {ui.dur(took)})")
            st.setdefault("incidents", []).insert(0, {"since": inc["since"], "took": round(took), "error": inc.get("error")})
            del st["incidents"][50:]
            st.pop("incident", None)
            self.schedule_panels()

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
                    await self.alert(discord.Embed(title=f"🔴 Container {name} is not running cleanly", color=ui.RED,
                                                   description=f"`{c['status'] or c['state']}`\nLogs and restart: #control → Containers"),
                                     ping=True)
            elif not docker.bad(c):
                self.cbad.pop(name, None)
                if name in alerted:
                    alerted.pop(name)
                    await self.alert(discord.Embed(title=f"✅ Container {name} is running again", color=ui.GREEN, description=f"`{c['status']}`"))
        for name in [n for n in alerted if n not in seen]:      # container is gone: forget the warning
            alerted.pop(name)

    async def update_presence(self):
        bad = [p for p in self.projects if p.get("health") and self.state.project(p["key"]).get("incident")]
        first = next((p for p in self.projects if p.get("health")), None)
        if bad:
            text = f"🔴 {site_name(bad[0])} is down"
        elif self.werkstatt.current:
            text = f"🛠️ working on job #{self.werkstatt.current}"
        elif self.deploying:
            text = f"🔨 deploying {', '.join(self.title(self.by_key[k]) for k in self.deploying)}"
        elif first and first["key"] in self.last_health:
            text = f"🟢 {site_name(first)} · {self.last_health[first['key']][1]} ms"
        else:
            text = "⚒️ ready"
        if text != self.presence:
            self.presence = text
            await self.change_presence(activity=discord.CustomActivity(name=text))

    # ------------------------------------------------------------ status texts
    def problems(self) -> List[str]:
        out = []
        for p in self.projects:
            if p.get("health") and self.state.project(p["key"]).get("incident"):
                out.append(f"{site_name(p)} is down")
            if p.get("backups"):
                b = checks.newest_backup(p["backups"])
                if b is None or (time.time() - b[1]) / 3600 > BACKUP_MAX_H:
                    out.append(f"{self.title(p)} backup is missing")
        out += [f"Container {name} is not running" for name in self.state.data.get("container_alerts", {})]
        return out

    def overall(self) -> Tuple[str, str, List[str]]:
        probs = self.problems()
        if probs:
            return "down", probs[0] if len(probs) == 1 else ui.plural(len(probs), "problem"), probs if len(probs) > 1 else []
        if self.deploying:
            return "busy", "Deploying " + ", ".join(self.title(self.by_key[k]) for k in self.deploying), []
        return "ok", "All systems operational", []

    def project_line(self, p: dict) -> str:
        st, now, repo = self.state.project(p["key"]), time.time(), p.get("repo")
        parts = []
        if p["key"] in self.deploying:
            parts.append("🔨 **Deploying**")
        elif p.get("health"):
            lh = self.last_health.get(p["key"])
            inc = st.get("incident")
            if inc:
                parts.append(f"🔴 **Down** for {ui.dur(now - inc['since'])} · {inc.get('error')}")
            elif lh:
                parts.append(f"🟢 **Online** · {lh[1]} ms" if lh[0] else f"🟡 **{lh[2]}**")
            else:
                parts.append("⚪ checking …")
            up = self.history.uptime(p["key"], now - 86400)
            if up is not None and not inc:
                parts.append(f"{up:.2f} % (24h)")
        else:
            parts.append("🟢 **Running**")
        if self.containers is not None and p.get("compose"):
            cs = [c for c in self.containers if c["project"] == p["compose"]]
            if cs:
                ok = sum(not docker.bad(c) for c in cs)
                parts.append(f"📦 {ok}/{len(cs)} up")
        sub = []
        live = st.get("deployed")
        if live:
            sub.append(f"live `{live['sha'][:7]}` {ui.ts(live['at'])}")
        act = st.get("activity")
        if act:
            sub.append(f"{act['today']} commits today · {act['week']} this week")
        prs = sum(v == "open" for v in (st.get("prs") or {}).values())
        if prs:
            sub.append(f"[{ui.plural(prs, 'open PR')}](https://github.com/{repo}/pulls)")
        return " · ".join(parts) + ("\n-# " + " · ".join(sub) if sub else "")

    def dashboard_lines(self) -> str:
        lines = [f"{p.get('emoji', '◆')} **{self.title(p)}** · {self.project_line(p).split(chr(10))[0]}" for p in self.projects]
        h, srv = self.host_now, []
        if h.get("cpu") is not None:
            srv.append(f"CPU {h['cpu']:.0f} %")
        if h.get("mem"):
            srv.append(f"RAM {ui.gb(h['mem'][0])} / {ui.gb(h['mem'][1])}")
        if (d := self.disk()):
            srv.append(f"{ui.gb(d[0])} free")
        if h.get("load"):
            srv.append(f"load {h['load'][0]:.2f}")
        if srv:
            lines.append("🖥️ **Server** · " + " · ".join(srv))
        lines.append("🛠️ **Workshop** · " + self.workshop_summary())
        return "\n".join(lines)

    def dashboard_block(self, p: dict) -> str:
        """Per project for the dashboard: big number, status, details, containers."""
        st, now, key = self.state.project(p["key"]), time.time(), p["key"]
        head = f"### {p.get('emoji', '◆')} {self.title(p)}"
        inc, lh = st.get("incident"), self.last_health.get(key)
        if key in self.deploying:
            state = "🔨 Deploying"
        elif p.get("health"):
            state = f"🔴 Down for {ui.dur(now - inc['since'])} · {inc.get('error')}" if inc else (
                "🟢 Online" if lh and lh[0] else (f"🟡 {lh[2]}" if lh else "⚪ checking"))
        else:
            state = "🟢 Running"
        lines = [f"{head}  ·  {state}"]
        if p.get("health"):
            up24, up7 = self.history.uptime(key, now - 86400), self.history.uptime(key, now - 7 * 86400)
            nums = []
            if lh and lh[0]:
                nums.append(f"**{lh[1]} ms**")
            if up24 is not None:
                nums.append(f"**{up24:.2f} %** 24h")
            if up7 is not None:
                nums.append(f"**{up7:.2f} %** 7d")
            if nums:
                lines.append(" · ".join(nums))
        sub = []
        live = st.get("deployed")
        if live:
            sub.append(f"live `{live['sha'][:7]}` {ui.ts(live['at'])}")
        act = st.get("activity")
        if act:
            sub.append(f"{act['today']} commits today · {act['week']} this week")
        prs = sum(v == "open" for v in (st.get("prs") or {}).values())
        if prs:
            sub.append(f"[{ui.plural(prs, 'open PR')}](https://github.com/{p['repo']}/pulls)")
        if sub:
            lines.append(" · ".join(sub))
        if self.containers is not None and p.get("compose"):
            cs = [c for c in self.containers if c["project"] == p["compose"]]
            if cs:
                lines.append("-# " + "  ".join(f"{'🟢' if not docker.bad(c) else '🔴'} {c['service']}" for c in cs))
        return "\n".join(lines)

    def server_block(self) -> str:
        h, parts = self.host_now, []
        if h.get("cpu") is not None:
            parts.append(f"CPU **{h['cpu']:.0f} %** `{ui.bar(h['cpu'] / 100, 8)}`")
        if h.get("mem"):
            u, t = h["mem"]
            parts.append(f"RAM **{100 * u / t:.0f} %** `{ui.bar(u / t, 8)}`")
        d = self.disk()
        if d:
            parts.append(f"Disk **{100 * (1 - d[0] / d[1]):.0f} %** `{ui.bar(1 - d[0] / d[1], 8)}`")
        sub = []
        if h.get("mem"):
            sub.append(f"RAM {ui.gb(h['mem'][0])} / {ui.gb(h['mem'][1])}")
        if d:
            sub.append(f"{ui.gb(d[0])} free")
        if h.get("load"):
            sub.append(f"load {h['load'][0]:.2f}")
        if h.get("uptime"):
            sub.append(f"up {ui.dur(h['uptime'])}")
        return "### 🖥️ Server\n" + ("\n".join(parts) or "–") + ("\n-# " + " · ".join(sub) if sub else "")

    def disk(self) -> Optional[Tuple[int, int]]:
        return next((x for x in (checks.disk(p["git_dir"]) for p in self.projects if p.get("git_dir")) if x), None)

    def workshop_summary(self) -> str:
        if (prob := self.werkstatt.problem()):
            return f"not set up ({prob})"
        running, queued = self.werkstatt.counts()
        if not running and not queued:
            return "idle"
        s = f"{running} working · {queued} queued"
        if self.werkstatt.current and (j := self.werkstatt.jobs.get(self.werkstatt.current)):
            s += f" · now: <#{j['thread']}>"
        return s

    def preview_text(self) -> str:
        pv = self.preview
        if not pv:
            return ""
        return f"\n-# 👀 Preview of job **#{pv['job']}** running until {ui.ts(pv['until'])} · <#{pv['thread']}>"

    async def job_delivered(self, job: dict):
        p = self.by_key.get(job["project"])
        if p and p.get("preview") and self.deployer:
            task = asyncio.create_task(self.start_preview(job))
            self.background.add(task)
            task.add_done_callback(self.background.discard)

    @loops.loop(seconds=60)
    async def minute_loop(self):
        """Routines, morning brief (8:00), backup test (Sunday 5:00), preview expiry."""
        try:
            await self.check_routines()
            await self.daily()
            now = datetime.now(TZ)
            day = now.strftime("%Y-%m-%d")
            if now.hour >= 8 and self.state.get("morning_sent") != day:
                first = self.state.get("morning_sent") is None
                self.state.set("morning_sent", day)
                if not first or now.hour == 8:
                    await self.send(self.chan(None, "feed"), embed=await self.morning_embed())
            week = now.strftime("%G-W%V")
            weekly = now.weekday() == 6 and now.hour >= 5 and self.state.get("backuptest_week") != week
            if weekly:
                self.state.set("backuptest_week", week)
            for p in self.projects:
                if not (p.get("preview") or {}).get("backups_host"):
                    continue
                bt = self.state.project(p["key"]).get("backuptest") or {}
                # a failed test is repeated the next morning instead of staying red for a week
                if weekly or (now.hour >= 5 and bt and not bt.get("ok") and time.time() - bt.get("at", 0) > BACKUP_RETRY_H * 3600):
                    await self.backup_test(p)
            if now.hour >= 4 and self.state.get("prune_day") != day:
                self.state.set("prune_day", day)
                code, out = await self.deployer_call("POST", "dockerprune", timeout=900)
                if code is None and any(" 409 " in x for x in out):
                    self.state.set("prune_day", None)       # a deploy is running: try again in a minute
                else:
                    log.info("docker prune: %s %s", code, " / ".join(out[-2:]))
            pv = self.preview
            if pv and pv.get("until", 0) < time.time():
                await self.stop_preview(f"Expired after {PREVIEW_HOURS} hours.")
            self.state.save()
        except Exception:
            log.exception("minute loop")

    def workshop_text(self) -> str:
        lines = ["### 🛠️ Workshop", self.workshop_summary()]
        for j in self.werkstatt.recent(5):
            p = self.by_key.get(j["project"])
            lines.append(f"-# {panels.JOB_STATUS.get(j['status'], j['status'])} · **#{j['id']}** <#{j['thread']}>"
                         + (f" · {self.title(p)}" if p else "") + (f" · [PR #{j['pr']}]({j['pr_url']})" if j.get("pr") else ""))
        if len(lines) == 2:
            lines.append("-# No jobs yet. Press **Job** above or use `/job`.")
        return "\n".join(lines)

    # ------------------------------------------------------------ dashboard image
    def board_data(self) -> dict:
        now = time.time()
        jobs = self.werkstatt.jobs.values()
        projects = []
        for p in self.projects:
            key, st = p["key"], self.state.project(p["key"])
            act, live = st.get("activity") or {}, st.get("deployed")
            prs = sum(v == "open" for v in (st.get("prs") or {}).values())
            d = {"name": self.title(p)}
            deploying = key in self.deploying
            if p.get("health"):
                lh, inc = self.last_health.get(key), st.get("incident")
                if deploying:
                    d["state"], d["state_text"] = "busy", "DEPLOYING"
                elif inc:
                    d["state"], d["state_text"] = "down", "DOWN"
                elif lh and not lh[0]:
                    d["state"], d["state_text"] = "warn", "FAILING"
                else:
                    d["state"], d["state_text"] = "ok", "ONLINE" if lh else "CHECKING"
                if lh and lh[0]:
                    d["ms"] = lh[1]
                    d["spark"] = [ms for _, ms in self.history.since(key, now - 7200)]
                else:
                    d["big"] = "DOWN" if inc else "–"
                    d["big_label"] = (lh[2] if lh else "waiting for the first check") + (f" · {ui.dur(now - inc['since'])}" if inc else "")
                up24, up7 = self.history.uptime(key, now - 86400), self.history.uptime(key, now - 7 * 86400)
                d["stats"] = [(f"{up24:.2f} %" if up24 is not None else "–", "uptime 24h"),
                              (f"{up7:.2f} %" if up7 is not None else "–", "uptime 7d"),
                              (f"{act.get('today', 0)} / {act.get('week', 0)}", "commits today / 7d")]
                foot = [f"Live {live['sha'][:7]} · deployed {ui.dur(now - live['at'])} ago" if live else (p.get("repo") or site_name(p))]
                if prs:
                    foot.append(ui.plural(prs, "open PR"))
                d["footer"] = " · ".join(foot)
            else:
                working = any(j["status"] == "running" and j["project"] == key for j in jobs)
                d["state"], d["state_text"] = ("busy", "DEPLOYING") if deploying else (("busy", "WORKING") if working else ("ok", "RUNNING"))
                d["big"] = live["sha"][:7] if live else "–"
                d["big_label"] = f"live for {ui.dur(now - live['at'])}" if live else "live version"
                d["stats"] = [(str(act.get("today", 0)), "commits today"), (str(act.get("week", 0)), "commits 7d"), (str(prs), "open PRs")]
                d["footer"] = p.get("repo") or site_name(p)
            projects.append(d)
        h = self.host_now
        server = {"footer": ""}
        if h.get("cpu") is not None:
            server.update(cpu_frac=h["cpu"] / 100, cpu_text=f"{h['cpu']:.0f}%")
        foot = []
        if h.get("mem"):
            u, t = h["mem"]
            server.update(ram_frac=u / t, ram_text=f"{100 * u / t:.0f}%")
            foot.append(f"RAM {ui.gb(u)} / {ui.gb(t)}")
        if (dk := self.disk()):
            server.update(disk_frac=1 - dk[0] / dk[1], disk_text=f"{100 * (1 - dk[0] / dk[1]):.0f}%")
            foot.append(f"{ui.gb(dk[0])} free")
        if h.get("load"):
            foot.append(f"load {h['load'][0]:.2f}")
        if h.get("uptime"):
            foot.append(f"up {ui.dur(h['uptime'])}")
        server["footer"] = " · ".join(foot)
        known = {p.get("compose") for p in self.projects if p.get("compose")}
        cs = None
        if self.containers is not None:
            cs = sorted(({"name": f"{c['project']}/{c['service']}", "ok": not docker.bad(c),
                          "note": docker.uptime_text(c["status"]) if not docker.bad(c) else (c["status"] or c["state"])[:18]}
                         for c in self.containers if c["project"] in known), key=lambda x: (x["ok"], x["name"]))
        running, queued = self.werkstatt.counts()
        kind, label, _ = self.overall()
        return {"status": (kind, label), "title": self.guild.name if self.guild else "kenzxo.dev", "now": now,
                "projects": projects, "server": server,
                "health": {p["key"]: (site_name(p), self.history.since(p["key"], now - 86400)) for p in self.projects if p.get("health")},
                "host": self.history.host, "containers": cs,
                "jobs": {"ready": not self.werkstatt.problem(), "running": running, "queued": queued,
                         "recent": [(j["id"], ui.first_line(j["prompt"], 60), j["status"]) for j in self.werkstatt.recent(4)]}}

    async def update_dashboard(self):
        ch = self.chan(None, "dashboard")
        if ch is None:
            return
        old = self.state.data.pop("dash_msg", None)          # old embed dashboard: replace with the new layout
        if old:
            try:
                await ch.get_partial_message(old).delete()
            except discord.HTTPException:
                pass
        now = time.time()
        health = {p["key"]: (site_name(p), self.history.since(p["key"], now - 86400)) for p in self.projects if p.get("health")}
        png = await asyncio.to_thread(charts.live, health, self.history.host, now)
        fname = f"live-{int(now)}.png"
        await self.upsert(ch, "dash_v2", make_file=lambda: discord.File(io.BytesIO(png), fname), view=panels.dashboard(self, fname))

    async def update_panels(self):
        try:
            await self.upsert(self.chan(None, "control"), "panel_msg", view=panels.control(self))
            await self.upsert(self.chan_key("workshop", "board"), "board_msg", view=panels.board(self))
            await self.upsert(self.chan_key("workshop", "routines"), "routines_msg", view=panels.routines_panel(self))
        except Exception:
            log.exception("panels")

    def schedule_panels(self, delay: float = 2.0):
        """Redraw control panel and task board soon (several changes in a row = one edit)."""
        if self.pending_panels and not self.pending_panels.done():
            return

        async def later():
            await asyncio.sleep(delay)
            await self.update_panels()
        try:
            self.pending_panels = asyncio.get_running_loop().create_task(later())
        except RuntimeError:
            pass

    # ------------------------------------------------------------ tasks (board)
    @property
    def tasks(self) -> Dict[str, dict]:
        return self.state.data.setdefault("tasks", {})

    def add_task(self, key: str, text: str, by) -> dict:
        tid = str(int(self.state.get("task_seq", 0)) + 1)
        self.state.set("task_seq", int(tid))
        t = {"id": tid, "project": key, "text": text, "status": "open", "created": time.time(), "by": by.id, "job": None}
        self.tasks[tid] = t
        self.state.save()
        self.schedule_panels(0.5)
        return t

    def sync_tasks(self):
        for t in self.tasks.values():
            job = self.werkstatt.jobs.get(str(t.get("job") or ""))
            if not job:
                continue
            if job["status"] == "merged" and t["status"] != "done":
                t["status"], t["done_at"] = "done", time.time()
            elif job["status"] == "dropped" and t["status"] == "doing":
                t["status"], t["job"] = "open", None
            elif job["status"] in ("queued", "running", "done", "answered") and t["status"] == "open":
                t["status"] = "doing"

    async def workshop_changed(self):
        self.sync_tasks()
        self.state.save()
        self.schedule_panels()
        try:
            await self.update_presence()
        except Exception:
            pass

    # ------------------------------------------------------------ project details (every 10 minutes)
    @loops.loop(minutes=10)
    async def details_loop(self):
        for p in self.projects:
            try:
                await self.update_activity(p)
                await self.update_project_status(p)
                await self.check_alerts(p)
            except Exception as e:
                log.warning("[%s] details: %s", p["key"], e)
        await self.update_panels()
        await self.update_infos()
        self.state.save()

    async def update_infos(self):
        """One card at the top of every channel that has no live message of its own: what lands here + current state."""
        for ck, _, _, chans in self.layout():
            p = self.by_key.get(ck)
            for key, *_ in chans:
                if (ck, key) in panels.OWN_MESSAGE or (p and key == "status"):
                    continue
                try:
                    await self.upsert(self.chan_key(ck, key), f"info:{ck}/{key}", view=panels.info(self, ck, key, p))
                except Exception:
                    log.exception("info card %s/%s", ck, key)

    async def update_activity(self, p: dict):
        st = self.state.project(p["key"])
        if not p.get("repo"):
            return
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
        st, repo, now = self.state.project(p["key"]), p.get("repo"), time.time()
        e = discord.Embed(title=f"{p.get('emoji', '◆')} {self.title(p)}", url=p.get("site") or f"https://github.com/{repo}",
                          color=ui.ORANGE, description=self.project_line(p))
        hist = st.get("deploys") or []
        if hist:
            e.add_field(name="🚀 Recent deploys", inline=False, value=ui.lines_capped(
                [f"{'✅' if d.get('ok', True) else '⚠️'} {ui.commit_link(repo, d['sha'])} {ui.first_line(d['msg'], 60)} · {ui.ts(d['at'])}"
                 + (f" · {ui.dur(d['took'])}" if d.get("took") else "") for d in hist[:5]], 1000))
        if p.get("health"):
            incs = st.get("incidents") or []
            avg = self.history.avg_ms(p["key"], now - 86400)
            e.add_field(name="📶 Reachability", inline=True, value=(f"avg {avg:.0f} ms (24h)\n" if avg else "")
                        + (f"last incident {ui.ts(incs[0]['since'])} ({ui.dur(incs[0]['took'])})" if incs else "no incident yet"))
        if self.containers is not None and p.get("compose"):
            cs = [c for c in self.containers if c["project"] == p["compose"]]
            if cs:
                e.add_field(name="📦 Containers", inline=True, value="\n".join(
                    f"{docker.icon(c)} {c['service']} · {docker.uptime_text(c['status'])}" for c in cs)[:1024])
        if p.get("backups"):
            b = checks.newest_backup(p["backups"])
            e.add_field(name="💾 Backup", inline=True, value="⚠️ none found" if not b else f"{b[0]}\n{ui.ts(b[1])}")
        prs = sum(v == "open" for v in (st.get("prs") or {}).values())
        iss = sum(v == "open" for v in (st.get("issues") or {}).values())
        if repo:
            e.add_field(name="🐙 GitHub", inline=True, value=f"[{ui.plural(prs, 'open PR')}](https://github.com/{repo}/pulls)\n"
                                                             f"[{ui.plural(iss, 'open issue')}](https://github.com/{repo}/issues)")
        for name, value in self.extra_status_fields(p):
            e.add_field(name=name, value=value, inline=False)
        if st.get("heat"):
            e.set_image(url="attachment://activity.png")
        e.set_footer(text="Updated every 10 minutes")
        e.timestamp = discord.utils.utcnow()
        return e

    async def update_project_status(self, p: dict):
        ch, st = self.chan(p, "status"), self.state.project(p["key"])
        if ch is None:
            return
        e = self.project_embed(p)
        view = link_view(("GitHub", f"https://github.com/{p['repo']}" if p.get("repo") else None), ("Open site", p.get("site")))
        new_img = bool(st.pop("heat_new", False) and st.get("heat")) or not st.get("status_en")
        mid = st.get("status_msg")
        if mid and not new_img:
            if await self.edit(ch, mid, embed=e, view=view) is not None:
                return
            mid = None

        async def img():
            if not st.get("heat"):
                return None
            return discord.File(io.BytesIO(await asyncio.to_thread(charts.heatmap, st["heat"], self.title(p))), "activity.png")
        st["status_en"] = True
        if mid and await self.edit(ch, mid, embed=e, view=view, attachments=[f] if (f := await img()) else []) is not None:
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
                await self.alert(discord.Embed(title=f"🔴 {self.title(p)}: backup is missing", color=ui.RED,
                                               description="no backup found" if b is None else f"last backup {b[0]} from {ui.ts(b[1])}"),
                                 ping=True)
        for label, path in (("server", p.get("git_dir")), ("storage box", p.get("backups"))):
            d = checks.disk(path) if path else None
            if d and d[0] / d[1] < DISK_MIN and now - st.get(f"disk_alert_{label}", 0) > 86400:
                st[f"disk_alert_{label}"] = now
                await self.alert(discord.Embed(title=f"🔴 {self.title(p)}: disk almost full ({label})", color=ui.RED,
                                               description=f"only {ui.gb(d[0])} free of {ui.gb(d[1])}"), ping=True)

    # ------------------------------------------------------------ weekly report (Monday from 9:00)
    @loops.loop(minutes=15)
    async def weekly_loop(self):
        now = datetime.now(TZ)
        key = now.strftime("%G-W%V")
        if self.state.get("weekly_sent") is None:      # first start: only from next week on
            self.state.set("weekly_sent", key)
            return
        if now.weekday() != 0 or now.hour < 9 or self.state.get("weekly_sent") == key:
            return
        try:
            await self.send(self.chan(None, "feed"), embed=await self.weekly_embed())
            self.state.set("weekly_sent", key)
            self.state.save()
        except Exception as e:
            log.warning("weekly report: %s", e)

    async def weekly_embed(self) -> discord.Embed:
        t = time.time()
        week = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        e = discord.Embed(title="📊 Weekly report", color=ui.ORANGE, description=f"The last 7 days up to {ui.ts(t, 'f')}")
        for p in self.projects:
            st = self.state.project(p["key"])
            cs = await self.gh.commits(p["repo"], p.get("branch", "main"), 100, since=week) if p.get("repo") else []
            deps = [d for d in st.get("deploys", []) if d["at"] >= t - 7 * 86400]
            incs = [i for i in st.get("incidents", []) if i["since"] >= t - 7 * 86400]
            lines = [f"📝 {ui.plural(len(cs), 'commit')} · 🚀 {ui.plural(len(deps), 'deploy')}"]
            if p.get("health"):
                up, avg = self.history.uptime(p["key"], t - 7 * 86400), self.history.avg_ms(p["key"], t - 7 * 86400)
                if up is not None:
                    lines.append(f"📶 {up:.2f} % up · avg {avg or 0:.0f} ms · {ui.plural(len(incs), 'incident')}")
            jobs = [j for j in self.werkstatt.jobs.values() if j["project"] == p["key"] and j.get("created", 0) >= t - 7 * 86400]
            if jobs:
                lines.append(f"🛠️ {ui.plural(len(jobs), 'job')} · {sum(j['status'] == 'merged' for j in jobs)} merged")
            done = [x for x in self.tasks.values() if x["project"] == p["key"] and x.get("done_at", 0) >= t - 7 * 86400]
            if done:
                lines.append(f"📋 {ui.plural(len(done), 'task')} done")
            top = [ui.first_line(c["commit"]["message"], 60) for c in cs[:3]]
            if top:
                lines.append("\n".join(f"· {x}" for x in top))
            e.add_field(name=f"{p.get('emoji', '◆')} {self.title(p)}", value="\n".join(lines)[:1024], inline=False)
        return e

    # ------------------------------------------------------------ actions through the deployer (logged in #audit)
    async def run_action(self, key: str, by, service: Optional[str] = None, force: bool = False) -> Optional[discord.Message]:
        """Deploy a project (service=None) or restart one service. The live output goes to #audit."""
        p = self.by_key.get(key)
        if not p or not p.get("deploy") or not self.deployer:
            return None
        what = f"Restart {self.title(p)} · {service}" if service else f"Deploy {self.title(p)}"
        path = f"restart/{key}/{service}" if service else f"deploy/{key}"
        e = discord.Embed(title=f"🔨 {what} …", color=ui.YELLOW, description=ui.code(["…"]))
        e.set_author(name=by.display_name, icon_url=by.display_avatar.url)
        msg = await self.send(self.chan_key("system", "audit"), embed=e)
        task = asyncio.create_task(self._stream_action(p, path, what, e, msg, snapshot=not service and bool(p.get("db")) and not force))
        self.background.add(task)
        task.add_done_callback(self.background.discard)
        return msg

    async def _stream_action(self, p: dict, path: str, what: str, e: discord.Embed, msg, snapshot: bool = False):
        out: List[str] = []
        last, code, t0 = 0.0, None, time.time()
        if snapshot:
            live = (self.state.project(p["key"]).get("deployed") or {}).get("sha") or "manual"
            e.title = f"🗄️ {what}: database snapshot first …"
            ok, name, lines = await self.snapshot(p, live[:7], e, msg)
            if not ok:
                e.title, e.color = f"❌ {what} cancelled: the database snapshot failed", ui.RED
                e.description = ui.code(lines[-12:] or ["(no output)"], 3900)
                v = discord.ui.View(timeout=None)
                v.add_item(discord.ui.Button(label="Deploy without snapshot", emoji="⚠️", style=discord.ButtonStyle.danger,
                                             custom_id=f"forge:deploynosnap:{p['key']}"))
                if msg:
                    await self.attempt(msg.edit(embed=e, view=v), "snapshot failed")
                return
            out.append(f"snapshot {name} saved")
            e.title = f"🔨 {what} …"
        if msg:        # remembered: if Forge restarts itself during this (deploy of Forge), it finishes the card afterwards
            self.state.set("open_action", {"msg": msg.id, "what": what, "key": p["key"], "path": path, "at": t0})
            self.state.save()
        try:
            async with self.session.post(f"{self.deployer.rstrip('/')}/{path}",
                                         headers={"X-Forge-Secret": os.environ.get("DEPLOY_SECRET", "")},
                                         timeout=aiohttp.ClientTimeout(total=DEPLOY_TIMEOUT)) as r:
                if r.status != 200:
                    raise RuntimeError(f"deployer: {r.status} {await r.text()}")
                async for raw in r.content:
                    line = raw.decode("utf-8", "replace").rstrip()
                    if line.startswith("__EXIT__"):
                        code = int(line.split()[1])
                        continue
                    if line:
                        out.append(line[:150])
                    if msg and time.time() - last > 2:
                        last = time.time()
                        e.description = ui.code(out[-16:], 3900)
                        await self.attempt(msg.edit(embed=e), "action output")
        except Exception as ex:
            out.append(f"{type(ex).__name__}: {ex}")
        ok = code == 0
        e.title = f"{'✅' if ok else '❌'} {what} {'done' if ok else 'failed'}"
        e.color = ui.GREEN if ok else ui.RED
        e.description = ui.code(out[-16:] or ["(no output)"], 3900)
        e.set_footer(text=f"took {ui.dur(time.time() - t0)}" + (" · the live status follows in #deploys" if ok and "deploy/" in path else ""))
        if msg:
            await self.attempt(msg.edit(embed=e), "action result")
        self.state.data.pop("open_action", None)
        self.state.save()

    async def finish_open_action(self):
        """An action card that never got its result because Forge restarted (its own deploy): finish it now."""
        act = self.state.data.pop("open_action", None)
        if not act:
            return
        self.state.save()
        ch = self.chan_key("system", "audit")
        try:
            msg = await ch.fetch_message(act["msg"]) if ch else None
        except discord.HTTPException:
            msg = None
        if msg is None or not msg.embeds:
            return
        e = msg.embeds[0]
        p = self.by_key.get(act["key"]) or {}
        mine = act["path"] == f"deploy/{act['key']}" and p.get("compose") == "forge"
        sha = gitref.head_sha(p.get("git_dir") or "") if mine else None
        if mine:
            e.title, e.color = f"✅ {act['what']} done", ui.GREEN
            e.set_footer(text=f"took {ui.dur(time.time() - act['at'])} · Forge restarted itself and runs"
                              + (f" {sha[:7]}" if sha else "") + " now")
        else:
            e.title, e.color = f"⚠️ {act['what']}: result unknown", ui.YELLOW
            e.set_footer(text="Forge restarted while this ran · check #deploys and the containers")
        await self.attempt(msg.edit(embed=e), "finish open action")
    async def on_interaction(self, i: discord.Interaction):
        if i.type != discord.InteractionType.component:
            return
        cid = (i.data or {}).get("custom_id", "")
        if not cid.startswith("forge:"):
            return
        parts = cid.split(":")
        if i.guild is None:                 # DMs: only the owner, only what lives there
            if not self.is_owner(i.user) or parts[1] not in ("inbox", "previewlinks", "previewstop"):
                return
        elif not self.ours(i.guild):
            return
        act, args = parts[1], parts[2:]
        try:
            await self.handle(i, act, args)
        except Exception as ex:
            log.exception("button %s", cid)
            msg = f"❌ That did not work: {type(ex).__name__}: {ex}"[:1900]
            if i.response.is_done():
                await self.attempt(i.followup.send(msg, ephemeral=True), "error reply")
            else:
                await self.attempt(i.response.send_message(msg, ephemeral=True), "error reply")

    async def handle(self, i: discord.Interaction, act: str, args: List[str]):
        if act == "refresh":
            await i.response.defer()
            if time.time() - self.refresh_at.get(args[0], 0) > 10:
                self.refresh_at[args[0]] = time.time()
                await (self.update_dashboard() if args[0] == "dash" else self.update_panels())
            return
        if act == "fullboard":
            await i.response.defer(ephemeral=True, thinking=True)
            png = await asyncio.to_thread(charts.board, self.board_data())
            await i.followup.send(file=discord.File(io.BytesIO(png), "board.png"), ephemeral=True)
            return
        if not self.is_owner(i.user):
            await i.response.send_message("Only the server owner can do that.", ephemeral=True)
            return
        if act == "new":
            await self.open_job_form(i, args[0], self.by_key[args[1]])
        elif act == "deploy":
            p = self.by_key[args[0]]
            await i.response.send_message(f"Deploy **{self.title(p)}** now? This runs `{p['deploy']['cmd']}`.", ephemeral=True,
                                          view=panels.confirm("Deploy now", f"forge:deploygo:{p['key']}", "🚀", discord.ButtonStyle.success))
        elif act == "deploygo":
            p = self.by_key[args[0]]
            msg = await self.run_action(p["key"], i.user)
            await i.response.edit_message(content=f"🔨 Deploying **{self.title(p)}** · live output: {msg.jump_url if msg else '#audit'}", view=None)
        elif act in ("svc", "svcpick", "logs"):
            await self.show_logs(i, self.by_key[args[0]], (i.data.get("values") or [None])[0] if act == "svcpick" else (args[1] if act == "logs" else None))
        elif act == "restart":
            p, svc = self.by_key[args[0]], args[1]
            await i.response.send_message(f"Restart **{p['compose']}/{svc}**? It will be unavailable for a few seconds.", ephemeral=True,
                                          view=panels.confirm(f"Restart {svc}", f"forge:restartgo:{p['key']}:{svc}", "♻️"))
        elif act == "restartgo":
            p, svc = self.by_key[args[0]], args[1]
            msg = await self.run_action(p["key"], i.user, svc)
            await i.response.edit_message(content=f"♻️ Restarting **{svc}** · output: {msg.jump_url if msg else '#audit'}", view=None)
        elif act in ("stop", "merge", "drop"):
            await self.job_button(i, act, args[0])
        elif act == "rollback":
            p, sha = self.by_key[args[0]], args[1]
            target = self.previous_version(p, sha)
            await i.response.send_message(
                f"Roll **{self.title(p)}** back from `{sha[:7]}` to `{(target or '?')[:7]}`? Forge commits the old files as a new "
                f"commit on `{p.get('branch', 'main')}` and deploys it.", ephemeral=True,
                view=panels.confirm("Roll back now", f"forge:rollbackgo:{p['key']}:{sha}", "↩️"))
        elif act == "rollbackgo":
            await self.do_rollback(i, self.by_key[args[0]], args[1])
        elif act == "preview":
            job = self.werkstatt.jobs.get(args[0])
            if not job or job["status"] != "done":
                await i.response.send_message("This job has no open pull request.", ephemeral=True)
                return
            await i.response.send_message("👀 Building the preview, it appears in this thread.", ephemeral=True)
            await self.start_preview(job)
        elif act == "previewlinks":
            pv, v = self.preview, self.links_view()
            if not self.is_owner(i.user):
                await i.response.send_message("Only the server owner gets the preview links.", ephemeral=True)
            elif v is None or pv.get("job") != args[0]:
                await i.response.send_message("This preview is no longer running.", ephemeral=True)
            else:
                await i.response.send_message(f"👀 Only you see this · valid until {ui.ts(pv['until'])}", view=v, ephemeral=True)
        elif act == "previewstop":
            await i.response.defer(ephemeral=True)
            await self.stop_preview(f"Stopped by {i.user.display_name}.")
            await i.followup.send("⏹️ Preview stopped.", ephemeral=True)
        elif act in ("errfix", "errmute"):
            await self.error_button(i, act, args[0])
        elif act.startswith("routine"):
            await self.routine_button(i, act[7:], args)
        elif act == "projectnew":
            await self.project_form(i)
        elif act == "inbox":
            await self.inbox_button(i, args[0], args[1], args[2])
        elif act == "quick":
            await self.quick_menu(i, args[0])
        elif act == "quickpick":
            k = ((i.data or {}).get("values") or ["bug"])[0]
            await self.open_job_form(i, "job", self.by_key[args[0]], prefill=QUICK[k][2])
        elif act == "restoredb":
            await self.restore_card(i, args[0], args[1])
        elif act == "restoredbgo":
            await self.restore_db(i, args[0], args[1])
        elif act == "deploynosnap":
            p = self.by_key[args[0]]
            await i.response.send_message(f"Deploy **{self.title(p)}** without a database snapshot? Rolling back the data is then "
                                          "only possible from the nightly backup.", ephemeral=True,
                                          view=panels.confirm("Deploy without snapshot", f"forge:deploynosnapgo:{p['key']}", "⚠️"))
        elif act == "deploynosnapgo":
            msg = await self.run_action(args[0], i.user, force=True)
            await i.response.edit_message(content=f"🔨 Deploying without snapshot · {msg.jump_url if msg else '#audit'}", view=None)
        elif act == "slowfix":
            p = self.by_key[args[0]]
            _, job_text = await self.slow_queries(p)
            if not job_text:
                await i.response.send_message("No query statistics right now.", ephemeral=True)
                return
            await self.open_job_form(i, "job", p, prefill=job_text)
        elif act == "rebuildgo":
            await i.response.edit_message(content="🔁 Starting the full rebuild …", view=None)
            ok, err = await self.rebuild_forge(i.user)
            await i.edit_original_response(content="🔁 Rebuilding Forge completely. It is offline for a minute or two and reports "
                                                   "the result in 🧾 audit." if ok else f"❌ Could not start the rebuild:\n{ui.code(err.splitlines(), 1500)}")
        elif act == "followup":
            job = self.werkstatt.jobs.get(args[0])
            fu = (job or {}).pop("followup", None)
            if not job or not fu:
                await i.response.send_message("This was already started.", ephemeral=True)
                return
            await self.attempt(i.message.edit(view=None), "follow-up button")
            await self.start_job(i, "job", self.by_key[job["project"]], fu["text"], files=fu["files"] or None)
        elif act == "budgetgo":
            pend = self.__dict__.setdefault("_budget_pending", {}).pop(args[0], None)
            if pend is None:
                await i.response.edit_message(content="This expired, start the job again.", view=None)
                return
            await self.start_job(i, *pend, force=True)
        elif act.startswith("task"):
            await self.task_button(i, act[4:], args[0])

    async def open_job_form(self, i: discord.Interaction, kind: str, p: dict, task: Optional[dict] = None, prefill: str = "",
                            after=None):
        if (prob := self.werkstatt.problem()):
            await i.response.send_message(f"The workshop is not set up yet: {prob}", ephemeral=True)
            return
        emoji, label = KINDS[kind]
        if kind == "review":
            fields = [("pr", "Pull request number", False, "e.g. 42", "", True),
                      ("text", "Anything to focus on?", True, "optional", "", False)]
        else:
            fields = [("text", "What should the worker do?" if kind == "job" else "What do you want to know?", True,
                       "Be specific: what, where, what done looks like" if kind == "job" else "e.g. How does the VOD sync work?",
                       task["text"] if task else prefill, True)]

        async def done(mi: discord.Interaction, v: Dict[str, str]):
            pr = None
            text = v.get("text", "")
            if kind == "review":
                if not v["pr"].lstrip("#").isdigit():
                    await mi.response.send_message("The PR number must be a number.", ephemeral=True)
                    return
                pr = int(v["pr"].lstrip("#"))
                text = f"Review pull request #{pr}." + (f" Focus on: {text}" if text else "")
            job = await self.start_job(mi, kind, p, text, pr, task)
            if after and job:
                await after(job)
        await i.response.send_modal(panels.Form(f"{label} · {self.title(p)}", fields, done))

    async def on_chat(self, m: discord.Message):
        """#chat: every message from the owner becomes a general job (no project) in a thread on that message."""
        if not self.is_owner(m.author) or m.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        text, files, problem = await self.read_message(m, f"chat-{m.id}")
        if problem:
            await self.attempt(m.reply(f"⚠️ {problem}"), "chat problem")
        if not text and not files:
            return
        if self.over_budget():
            await self.attempt(m.reply(f"🪙 The monthly token limit is used up ({self.budget_text()}). Raise it with `/budget`."), "chat budget")
            return
        job = await self.werkstatt.submit("ask", self.by_key["general"], text or "Look at the attached files.", m.author,
                                          files=files, origin=m)
        await self.audit(f"💡 {m.author.display_name} started chat **#{job['id']}** · <#{job['thread']}>")

    async def start_job(self, i: discord.Interaction, kind: str, p: dict, text: str, pr: Optional[int] = None, task: Optional[dict] = None,
                        after: Optional[str] = None, files: Optional[List[str]] = None, force: bool = False):
        if self.over_budget() and not force:
            token = str(int(time.time() * 1000))[-9:]
            self.__dict__.setdefault("_budget_pending", {})[token] = (kind, p, text, pr, task, after, files)
            if i.response.is_done():
                send, kw = i.followup.send, {"ephemeral": True}
            elif i.message is not None and i.message.flags.ephemeral:
                send, kw = i.response.edit_message, {}
            else:
                send, kw = i.response.send_message, {"ephemeral": True}
            await send(content=f"🪙 The monthly token limit is used up ({self.budget_text()}). Start anyway?",
                       view=panels.confirm("Start anyway", f"forge:budgetgo:{token}", "🪙"), **kw)
            return None
        if i.response.is_done():
            await i.followup.send("⏳ Starting …", ephemeral=True)
        else:
            await i.response.defer(ephemeral=True, thinking=True)
        job = await self.werkstatt.submit(kind, p, text, i.user, pr, task["id"] if task else None, after=after, files=files)
        if task:
            task["job"], task["status"] = job["id"], "doing"
            self.state.save()
            self.schedule_panels(0.5)
        await self.audit(f"{KINDS[kind][0]} {i.user.display_name} started {KINDS[kind][1].lower()} **#{job['id']}** for {self.title(p)} · <#{job['thread']}>")
        await i.followup.send(f"{KINDS[kind][0]} Started job **#{job['id']}**: <#{job['thread']}>", ephemeral=True)
        return job

    async def show_logs(self, i: discord.Interaction, p: dict, svc: Optional[str]):
        cs = [c for c in self.containers or [] if c["project"] == p.get("compose")]
        if not cs:
            await i.response.send_message("No containers found (is the docker proxy running?).", ephemeral=True)
            return
        if i.message is not None and i.message.flags.ephemeral:          # select/button in the ephemeral card: update it
            await i.response.defer()
            reply = i.edit_original_response
        else:
            await i.response.defer(ephemeral=True, thinking=True)

            async def reply(**kw):
                await i.followup.send(ephemeral=True, **kw)
        e = discord.Embed(title=f"📦 {self.title(p)} · containers", color=ui.BLUE)
        if svc:
            c = next((c for c in cs if c["service"] == svc), None)
            text = await docker.logs(self.session, self.docker_api, c["name"], 40) if c else None
            e.title = f"📦 {p['compose']}/{svc}"
            e.description = (f"{docker.icon(c)} `{c['status'] or c['state']}`\n" if c else "") + ui.code(
                (text or "(no logs)").splitlines()[-40:], 3600)
            e.set_footer(text=f"last 40 lines · {datetime.now(TZ).strftime('%H:%M:%S')}")
        else:
            e.description = "\n".join(f"{docker.icon(c)} **{c['service']}** · {c['status'] or c['state']}" for c in cs)
            e.set_footer(text="Pick a container below for its logs")
        view = panels.services(p, self.containers, svc)
        await reply(embed=e, view=view)

    async def job_button(self, i: discord.Interaction, act: str, jid: str):
        job = self.werkstatt.jobs.get(jid)
        if job is None:
            await i.response.send_message("This job does not exist any more.", ephemeral=True)
            return
        if act == "stop":
            ok = await self.werkstatt.stop(job)
            await i.response.send_message("⏹️ Stopping …" if ok else "It is not running right now.", ephemeral=True)
            return
        if act == "merge":
            if job["status"] != "done" or not job.get("pr"):
                await i.response.send_message("Nothing (left) to merge here.", ephemeral=True)
                return
            await i.response.defer()
            e, v = await self.do_merge(job, i.user)
            await self.attempt(i.message.edit(view=link_view(("Open PR", job.get("pr_url")))), "merge buttons")
            await i.followup.send(embed=e, view=v) if v else await i.followup.send(embed=e)
            await self.close_thread_later(job)
        else:
            await i.response.defer()
            await self.do_drop(job, i.user)
            await self.attempt(i.message.edit(view=None), "drop buttons")
            await i.followup.send("🗑️ Discarded: PR closed, branch deleted.")
            await self.close_thread_later(job)
        self.state.save()

    async def close_thread_later(self, job: dict):
        """Finished jobs: Discord archives the thread after a day without messages (buttons keep working until then)."""
        thread = await self.werkstatt.thread(job)
        if thread is not None:
            await self.attempt(thread.edit(auto_archive_duration=1440), "thread auto-archive")

    async def task_button(self, i: discord.Interaction, act: str, arg: str):
        if act == "add":
            p = self.by_key[arg]

            async def added(mi: discord.Interaction, v: Dict[str, str]):
                t = self.add_task(p["key"], v["text"], mi.user)
                await mi.response.send_message(f"📋 Added task **#{t['id']}** to {self.title(p)}.", ephemeral=True)
            await i.response.send_modal(panels.Form(f"New task · {self.title(p)}",
                                                    [("text", "What needs doing?", True, "One task, as concrete as possible", "", True)], added))
            return
        t = self.tasks.get(arg)
        if t is None:
            await i.response.send_message("This task does not exist any more.", ephemeral=True)
            return
        if act == "open":
            e, v = panels.task_card(self, t)
            await i.response.send_message(embed=e, view=v, ephemeral=True)
        elif act == "run":
            await self.open_job_form(i, "job", self.by_key[t["project"]], t)
        elif act == "edit":
            async def edited(mi: discord.Interaction, v: Dict[str, str]):
                t["text"] = v["text"]
                self.state.save()
                self.schedule_panels(0.5)
                e, view = panels.task_card(self, t)
                await mi.response.edit_message(embed=e, view=view)
            await i.response.send_modal(panels.Form(f"Task #{t['id']}", [("text", "Task", True, "", t["text"], True)], edited))
        elif act in ("done", "reopen", "del"):
            if act == "del":
                self.tasks.pop(arg, None)
                await i.response.edit_message(content=f"🗑️ Task #{arg} deleted.", embed=None, view=None)
            else:
                t["status"] = "done" if act == "done" else "open"
                t["done_at"] = time.time() if act == "done" else 0
                e, v = panels.task_card(self, t)
                await i.response.edit_message(embed=e, view=v)
            self.state.save()
            self.schedule_panels(0.5)

    async def error_button(self, i: discord.Interaction, act: str, eid: str):
        e = self.errors.get(eid)
        if e is None:
            await i.response.send_message("Forge no longer knows this error.", ephemeral=True)
            return
        if act == "errmute":
            e["muted"] = not e.get("muted")
            self.state.save()
            await i.response.edit_message(embed=self.error_embed(e), view=panels.error_view(e))
            return
        p = self.by_key.get(e["project"])

        async def after(job):
            e["job"] = job["id"]
            self.state.save()
            await self.edit(self.chan(None, "alerts"), e.get("msg"), embed=self.error_embed(e), view=panels.error_view(e))
        await self.open_job_form(i, "job", p, prefill=self.error_prompt(e)[:3900], after=after)

    async def routine_button(self, i: discord.Interaction, act: str, args: List[str]):
        if act in ("add", "tpl"):
            p = self.by_key[args[0]]
            if act == "tpl":
                emoji, name, kind, when, prompt = routines_mod.TEMPLATES[args[1]]
                r = self.add_routine(p["key"], kind, prompt, when, name)
                r["template"] = args[1]
                self.state.save()
                await i.response.send_message(f"⏰ Added **{name}** for {self.title(p)}: {routines_mod.describe(r['schedule'])}, "
                                              f"first run {ui.ts(r['next'])}.", ephemeral=True)
                return

            async def added(mi, v):
                try:
                    r = self.add_routine(p["key"], v.get("kind", "job").lower(), v["prompt"], v["when"], v.get("name", ""))
                except ValueError as ex:
                    await mi.response.send_message(str(ex), ephemeral=True)
                    return
                await mi.response.send_message(f"⏰ Added **{r['name']}**, first run {ui.ts(r['next'])}.", ephemeral=True)
            await i.response.send_modal(panels.Form(f"New routine · {self.title(p)}", [
                ("name", "Name", False, "e.g. Weekly dependency updates", "", False),
                ("prompt", "What should the worker do?", True, "Same as a job description", "", True),
                ("when", "When (Berlin time)", False, "daily 06:00 · mon 09:00 · monthly 1 09:00", "mon 06:00", True),
                ("kind", "job (may change code) or ask (read only)", False, "job or ask", "job", True)], added))
            return
        r = self.routines.get(args[0])
        if r is None:
            await i.response.send_message("This routine does not exist any more.", ephemeral=True)
            return
        if act == "open":
            e, v = panels.routine_card(self, r)
            await i.response.send_message(embed=e, view=v, ephemeral=True)
        elif act == "run":
            await i.response.defer(ephemeral=True, thinking=True)
            job = await self.run_routine(r, i.user)
            await i.followup.send(f"▶️ Started job **#{job['id']}**: <#{job['thread']}>" if job else "The workshop is not ready.", ephemeral=True)
        elif act == "pause":
            r["paused"] = not r.get("paused")
            if not r["paused"]:
                r["next"] = routines_mod.next_run(r["schedule"], time.time())
            self.state.save()
            self.schedule_panels(0.5)
            e, v = panels.routine_card(self, r)
            await i.response.edit_message(embed=e, view=v)
        elif act == "del":
            self.routines.pop(r["id"], None)
            self.state.save()
            self.schedule_panels(0.5)
            await i.response.edit_message(content=f"🗑️ Routine **{r['name']}** deleted.", embed=None, view=None)
        elif act == "edit":
            async def edited(mi, v):
                sched = routines_mod.parse(v["when"])
                if not sched:
                    await mi.response.send_message("Could not read the schedule. Examples: `daily 06:00`, `mon 09:00`, `monthly 1 09:00`.",
                                                   ephemeral=True)
                    return
                r.update(name=v["name"] or r["name"], prompt=v["prompt"], schedule=sched, next=routines_mod.next_run(sched, time.time()))
                self.state.save()
                self.schedule_panels(0.5)
                e, view = panels.routine_card(self, r)
                await mi.response.edit_message(embed=e, view=view)
            await i.response.send_modal(panels.Form(f"Routine · {r['name']}", [
                ("name", "Name", False, "", r["name"], False),
                ("prompt", "What should the worker do?", True, "", r["prompt"], True),
                ("when", "When (Berlin time)", False, "", routines_mod.describe(r["schedule"]), True)], edited))

    async def project_form(self, i: discord.Interaction):
        async def done(mi: discord.Interaction, v: Dict[str, str]):
            await mi.response.defer(ephemeral=True, thinking=True)
            try:
                p, notes = await self.add_project(v)
            except ValueError as ex:
                await mi.followup.send(f"❌ {ex}", ephemeral=True)
                return
            await self.audit(f"➕ {mi.user.display_name} added the project **{self.title(p)}** ({p['repo']})")
            await mi.followup.send(f"{p['emoji']} **{self.title(p)}** is set up: channels, status, commits, workshop."
                                   + "".join(f"\n· {n}" for n in notes), ephemeral=True)
        await i.response.send_modal(panels.Form("New project", [
            ("name", "Name", False, "e.g. kenzxo.dev", "", True),
            ("repo", "GitHub repo (owner/name)", False, "e.g. k3nzxo/kenzxo-site · created if missing", "", True),
            ("site", "Website (optional)", False, "https://… · health check and smoke check", "", False),
            ("folder", "Server folder (optional, enables deploy)", False, "e.g. ~/kenzxo-site", "", False),
            ("rules", "Notes for the workers (optional)", True, "Stack, how to test, style rules …", "", False)], done))

    # ------------------------------------------------------------ messages in job threads
    async def on_message(self, m: discord.Message):
        if m.author.bot:
            return
        if m.guild is None:
            if self.is_owner(m.author):
                try:
                    await self.on_dm(m)
                except Exception:
                    log.exception("DM")
                    await self.attempt(m.reply("❌ Something went wrong, details are in the Forge log."), "DM error")
            return
        if not self.ours(m.guild):
            return
        chat = self.chan_key("workshop", "chat")
        if chat is not None and m.channel.id == chat.id:
            await self.on_chat(m)
            return
        if not isinstance(m.channel, discord.Thread):
            return
        job = self.werkstatt.by_thread(m.channel.id)
        if job is None or not self.is_owner(m.author):
            return
        if await self.thread_command(m, job):
            return
        text, files, problem = await self.read_message(m, f"job-{job['id']}")
        if problem:
            await m.channel.send(f"⚠️ {problem}")
        if not text and not files:
            return
        if text and m.attachments and any(self.is_voice(a) for a in m.attachments):
            await m.channel.send(embed=discord.Embed(color=ui.GREY, description=f"🎙️ {ui.first_line(text, 1500)}"))
        await self.werkstatt.follow(job, text or "Look at the attached files.", m.channel, files)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("DISCORD_TOKEN is missing (put it in .env)")
    gid = os.environ.get("GUILD_ID", "").strip()
    state_path = os.environ.get("STATE_PATH", "data/state.json")
    projects = projmod.load(os.environ.get("PROJECTS_PATH", "projects.json"),
                            os.path.join(os.path.dirname(state_path) or ".", "projects.json"))

    def make(content: bool) -> Forge:
        return Forge(projects, State(state_path), History(os.path.join(os.path.dirname(state_path) or ".", "history.json")),
                     os.environ.get("GITHUB_TOKEN", "").strip(), os.environ.get("GUILD_NAME", "kenzxo.dev"),
                     int(gid) if gid.isdigit() else None, content)
    try:
        make(True).run(token, log_handler=None)
    except discord.PrivilegedIntentsRequired:
        log.warning("Message Content Intent is off in the Developer Portal: use /continue in job threads")
        make(False).run(token, log_handler=None)
