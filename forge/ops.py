"""Forge operations on top of the basics in bot.py: roles, error watcher, smoke checks, rollback, previews, routines,
morning brief, backup test and projects added from Discord. Mixed into the Forge client."""
import json
import logging
import os
import secrets
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import aiohttp
import discord

from . import docker, logscan, panels, projects as projmod, routines, ui

log = logging.getLogger("forge")
TZ = ZoneInfo("Europe/Berlin")
ROLES = [("owner", "Owner", ui.ORANGE), ("bots", "Bots", 0x5B6EE1)]
ERROR_EDIT_EVERY = 300          # edit a repeating error's message at most every 5 minutes
LOG_LAG = 2                     # seconds: the log scan stops this far behind now
NEW_ERRORS_PER_HOUR = 6         # more new errors than this in an hour: one summary instead of a message each
PREVIEW_HOURS = 12
SMOKE_SLOW_MS = 3000


class Ops:
    # ------------------------------------------------------------ roles (member list on the right)
    async def ensure_roles(self, guild: discord.Guild):
        ids = self.state.data.setdefault("roles", {})
        made = {}
        for key, name, color in ROLES:
            role = guild.get_role(ids.get(key) or 0) or discord.utils.get(guild.roles, name=name)
            if role is None:
                role = await self.attempt(guild.create_role(name=name, colour=discord.Colour(color), hoist=True, mentionable=False,
                                                            reason="Forge: member list"), f"create role {name}")
            elif (role.colour.value != color or not role.hoist) and not role.managed:
                await self.attempt(role.edit(colour=discord.Colour(color), hoist=True), f"edit role {name}")
            if role is not None:
                ids[key] = role.id
                made[key] = role
        owner = guild.get_member(self.owner_id) if self.owner_id else None
        if owner is None and self.owner_id:
            try:
                owner = await guild.fetch_member(self.owner_id)
            except discord.HTTPException:
                owner = None
        for member, key in ((owner, "owner"), (guild.me, "bots")):
            role = made.get(key)
            if member is not None and role is not None and role not in member.roles:
                await self.attempt(member.add_roles(role, reason="Forge: member list"), f"give role {role.name}")
        if made.get("owner") and made.get("bots") and made["owner"].position < made["bots"].position:
            await self.attempt(guild.edit_role_positions({made["owner"]: made["bots"].position}), "order roles")
        self.state.save()

    async def owner_member(self):
        if not self.guild or not self.owner_id:
            return None
        m = self.guild.get_member(self.owner_id)
        if m is None:
            try:
                m = await self.guild.fetch_member(self.owner_id)
            except discord.HTTPException:
                return None
        return m

    # ------------------------------------------------------------ deployer
    async def deployer_call(self, method: str, path: str, body: Optional[dict] = None, on_line=None, timeout: int = 1800) -> Tuple[Optional[int], List[str]]:
        """Call the deployer, collect (and optionally stream) the output. -> (exit code or None, lines)."""
        out: List[str] = []
        code = None
        if not self.deployer:
            return None, ["no deployer configured"]
        try:
            async with self.session.request(method, f"{self.deployer.rstrip('/')}/{path}", json=body,
                                            headers={"X-Forge-Secret": os.environ.get("DEPLOY_SECRET", "")},
                                            timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                if r.status != 200:
                    return None, [f"deployer: {r.status} {(await r.text())[:300]}"]
                async for raw in r.content:
                    line = raw.decode("utf-8", "replace").rstrip()
                    if line.startswith("__EXIT__"):
                        code = int(line.split()[1])
                        continue
                    if line:
                        out.append(line[:200])
                        if on_line:
                            await on_line(out)
        except Exception as e:
            out.append(f"{type(e).__name__}: {e}")
        return code, out

    async def remote_head(self, p: dict) -> Optional[str]:
        if not self.deployer or not p.get("deploy"):
            return None
        try:
            async with self.session.get(f"{self.deployer.rstrip('/')}/head/{p['key']}",
                                        headers={"X-Forge-Secret": os.environ.get("DEPLOY_SECRET", "")},
                                        timeout=aiohttp.ClientTimeout(total=10)) as r:
                return (await r.json()).get("sha") if r.status == 200 else None
        except Exception:
            return None

    # ------------------------------------------------------------ smoke check after a deploy
    async def smoke(self, p: dict) -> Tuple[bool, str]:
        pages = p.get("pages")
        if pages is None:
            pages = ["/"] if p.get("site") else []
        if not pages or not p.get("site"):
            return True, ""
        res = []
        for path in pages:
            url = p["site"].rstrip("/") + path
            t0 = time.monotonic()
            try:
                async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=15), allow_redirects=True) as r:
                    await r.read()
                    res.append((path, r.status, int((time.monotonic() - t0) * 1000)))
            except Exception as e:
                res.append((path, type(e).__name__, int((time.monotonic() - t0) * 1000)))
        bad = [(pa, st) for pa, st, ms in res if st != 200]
        slow = [(pa, ms) for pa, st, ms in res if st == 200 and ms > SMOKE_SLOW_MS]
        avg = sum(ms for _, st, ms in res if st == 200) / max(1, sum(1 for _, st, _ in res if st == 200))
        if bad:
            return False, "⚠️ " + " · ".join(f"`{pa}` {st}" for pa, st in bad) + f" ({len(res) - len(bad)}/{len(res)} pages OK)"
        text = f"✅ {len(res)}/{len(res)} pages OK · avg {avg:.0f} ms"
        if slow:
            text += " · slow: " + ", ".join(f"`{pa}` {ms} ms" for pa, ms in slow)
        return True, text

    # ------------------------------------------------------------ rollback
    def deploy_view(self, p: dict, sha: str, compare: Optional[str], dump: Optional[str] = None) -> discord.ui.View:
        v = discord.ui.View(timeout=None)
        if p.get("site"):
            v.add_item(discord.ui.Button(label="Open site", url=p["site"]))
        if compare:
            v.add_item(discord.ui.Button(label="Changes", url=compare))
        if p.get("deploy") and self.deployer and not p.get("self"):
            v.add_item(discord.ui.Button(label="Roll back", emoji="↩️", style=discord.ButtonStyle.secondary,
                                         custom_id=f"forge:rollback:{p['key']}:{sha}"))
        if dump and len(f"forge:restoredb:{p['key']}:{dump}") <= 100:
            v.add_item(discord.ui.Button(label="Restore data", emoji="🗄️", style=discord.ButtonStyle.secondary,
                                         custom_id=f"forge:restoredb:{p['key']}:{dump}"))
        return v

    def previous_version(self, p: dict, sha: str) -> Optional[str]:
        hist = self.state.project(p["key"]).get("deploys") or []
        for n, d in enumerate(hist):
            if d["sha"] == sha:
                return d.get("old") or (hist[n + 1]["sha"] if n + 1 < len(hist) else None)
        return None

    async def do_rollback(self, i: discord.Interaction, p: dict, sha: str):
        live = (self.state.project(p["key"]).get("deployed") or {}).get("sha")
        target = self.previous_version(p, sha)
        if live != sha:
            await i.response.edit_message(content="This is not the live version any more. Roll back from the newest deploy.", view=None)
            return
        if not target:
            await i.response.edit_message(content="Forge does not know the version before this one.", view=None)
            return
        await i.response.edit_message(content=f"↩️ Rolling back **{self.title(p)}** to `{target[:7]}` …", view=None)
        try:
            new = await self.werkstatt.rollback(p, target, sha)
        except Exception as e:
            await i.edit_original_response(content=f"❌ Roll back failed: {e}")
            return
        msg = await self.run_action(p["key"], i.user)
        await self.audit(f"↩️ {i.user.display_name} rolled back **{self.title(p)}** to `{target[:7]}` (new commit `{new[:7]}`)")
        await i.edit_original_response(content=f"↩️ Rolled back to `{target[:7]}` with commit `{new[:7]}`, deploying now · "
                                               f"{msg.jump_url if msg else '#audit'}")

    # ------------------------------------------------------------ error watcher
    @property
    def errors(self) -> Dict[str, dict]:
        return self.state.data.setdefault("errors", {})

    async def scan_errors(self):
        if self.containers is None or not self.docker_api:
            return
        known = {p.get("compose"): p for p in self.projects if p.get("compose")}
        marks = self.state.data.setdefault("log_marks", {})
        # Each scan reads (last mark, now - LOG_LAG]: the windows don't overlap, so a line is counted once
        # (whole-second marks read the same second twice), and the lag lets lines still in flight land first.
        now = time.time() - LOG_LAG
        for c in self.containers:
            p = known.get(c["project"])
            if p is None or c["state"] != "running":
                continue
            since = marks.get(c["name"])
            marks[c["name"]] = now
            if since is None:
                continue                         # first look: start from now, no backfill
            text = await docker.logs(self.session, self.docker_api, c["name"], 2000, since=since, until=now)
            if not text:
                continue
            if c["service"] in (p.get("access_log") or []):
                self.count_visits(p, text)
            if any(docker.fresh(x) for x in self.containers if x["project"] == c["project"]):
                continue                         # just (re)started: shutdown and start-up lines are not errors
            for sig, title, block in logscan.scan(text):
                await self.record_error(p, f"{c['project']}/{c['service']}", sig, title, block)

    async def record_error(self, p: dict, container: str, sig: str, title: str, block: str):
        eid, now = logscan.sig_id(container, sig), time.time()
        e = self.errors.get(eid)
        if e is None:
            e = {"id": eid, "project": p["key"], "container": container, "title": title, "text": block[-3000:], "count": 0,
                 "first": now, "last": now, "msg": None, "muted": False, "edited": 0}
            self.errors[eid] = e
            recent = [x for x in self.errors.values() if x["first"] > now - 3600 and x.get("msg")]
            if len(recent) >= NEW_ERRORS_PER_HOUR:
                e["msg"] = None
                e["flood"] = True
            else:
                msg = await self.alert(self.error_embed(e), view=panels.error_view(e), ping=True)
                e["msg"] = msg.id if msg else None
        e["count"] += 1
        e["last"] = now
        e["text"] = block[-3000:]
        if e.get("muted") or not e.get("msg"):
            return
        if now - e.get("edited", 0) > ERROR_EDIT_EVERY and e["count"] > 1:
            e["edited"] = now
            await self.edit(self.chan(None, "alerts"), e["msg"], embed=self.error_embed(e), view=panels.error_view(e))

    def error_embed(self, e: dict) -> discord.Embed:
        p = self.by_key.get(e["project"])
        em = discord.Embed(title=f"🐞 {ui.first_line(e['title'], 200)}", color=ui.GREY if e.get("muted") else ui.RED,
                           description=ui.code(e["text"].splitlines()[-25:], 3500, "py"))
        em.set_author(name=f"{self.title(p) if p else e['project']} · {e['container']}", icon_url=self.icon_url)
        em.add_field(name="Seen", value=f"{ui.plural(e['count'], 'time')}")
        em.add_field(name="First", value=ui.ts(e["first"]))
        em.add_field(name="Last", value=ui.ts(e["last"]))
        if e.get("job"):
            em.add_field(name="Worker", value=f"job #{e['job']}", inline=False)
        em.set_footer(text="Muted: still counted, no more updates" if e.get("muted") else "Updated at most every 5 minutes")
        return em

    def error_prompt(self, e: dict) -> str:
        return (f"Fix this error from the live logs of {e['container']} (seen {e['count']}× since "
                f"{datetime.fromtimestamp(e['first'], TZ).strftime('%d.%m. %H:%M')}):\n\n```\n{e['text'][-2500:]}\n```\n\n"
                "Find the cause, fix it and add a test for it if the project has tests.")

    # ------------------------------------------------------------ previews
    @property
    def preview(self) -> dict:
        return self.state.data.get("preview") or {}

    def preview_links(self, p: dict, token: str) -> List[Tuple[str, str]]:
        host = p["preview"]["host"]
        out = [("Open preview", f"https://{host}/__forge?t={token}&next=/")]
        if p["preview"].get("login"):
            out.append(("Open logged in", f"https://{host}/__forge?t={token}&next={p['preview']['login']}"))
        return out

    def write_gate(self, data: dict):
        path = os.path.join(os.path.dirname(self.state.path) or ".", "preview.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)

    async def start_preview(self, job: dict, by=None):
        p = self.by_key.get(job["project"])
        if not p or not p.get("preview") or job.get("kind") != "job":
            return
        thread = await self.werkstatt.thread(job)
        e = discord.Embed(title=f"👀 Building preview of job #{job['id']} …", color=ui.BLUE, description=ui.code(["…"]))
        e.set_footer(text="Own database from the newest backup · nothing from the live site is touched")
        msg = await thread.send(embed=e) if thread else None
        last = [0.0]

        async def on_line(lines):
            if msg and time.time() - last[0] > 4:
                last[0] = time.time()
                e.description = ui.code(lines[-12:], 1800)
                await self.attempt(msg.edit(embed=e), "preview output")
        old = self.preview
        if old and old.get("job") != job["id"] and old.get("key") != p["key"]:
            await self.stop_preview("replaced")
        code, out = await self.deployer_call("POST", f"preview/{p['key']}", {"job": job["id"]}, on_line)
        if code != 0:
            e.title, e.color = f"❌ Preview of job #{job['id']} failed", ui.RED
            e.description = ui.code(out[-14:], 1800)
            if msg:
                await self.attempt(msg.edit(embed=e), "preview result")
            return
        token = secrets.token_urlsafe(24)
        until = time.time() + PREVIEW_HOURS * 3600
        self.state.data["preview"] = {"key": p["key"], "job": job["id"], "token": token, "until": until, "msg": msg.id if msg else None,
                                      "thread": job["thread"]}
        self.write_gate({"token": token, "upstream": p["preview"].get("upstream", "http://juiced-preview-web:80"), "until": until})
        self.state.save()
        e.title, e.color = f"👀 Preview of job #{job['id']} is ready", ui.GREEN
        e.description = (f"**{p['preview']['host']}** · own copy of the database from the newest backup, no emails, Discord or "
                         f"uploads to the outside.\nThe secret links went to you by DM, *Get my links* shows them again "
                         f"(only to you). They expire {ui.ts(until)}.")
        v = discord.ui.View(timeout=None)
        v.add_item(discord.ui.Button(label="Get my links", emoji="🔑", style=discord.ButtonStyle.primary,
                                     custom_id=f"forge:previewlinks:{job['id']}"))
        v.add_item(discord.ui.Button(label="Stop preview", emoji="⏹️", custom_id=f"forge:previewstop:{job['id']}"))
        if msg:
            await self.attempt(msg.edit(embed=e, view=v), "preview ready")
        await self.dm_preview_links()
        await self.werkstatt.say(job, content="👀 Preview is ready, the links are in your DMs.", ping=True)
        self.schedule_panels()
        if p.get("site"):
            await self.preview_shots(job, p)          # screenshots live vs preview, self-check

    def links_view(self) -> Optional[discord.ui.View]:
        pv = self.preview
        p = self.by_key.get(pv.get("key", "")) if pv else None
        if not p:
            return None
        v = discord.ui.View(timeout=None)
        for label, url in self.preview_links(p, pv["token"]):
            v.add_item(discord.ui.Button(label=label, url=url, emoji="👀"))
        return v

    async def dm_preview_links(self):
        """The secret links only ever go to the owner: by DM, or as an answer only they can see."""
        owner, pv, v = await self.owner_member(), self.preview, self.links_view()
        if owner is None or v is None:
            return
        try:
            m = await owner.send(f"👀 Preview of job **#{pv['job']}** · <#{pv['thread']}> · valid until {ui.ts(pv['until'])}. "
                                 "Do not share these links: whoever opens one is in.", view=v)
            pv["dm"] = [m.channel.id, m.id]
            self.state.save()
        except discord.HTTPException:
            log.info("could not DM the preview links (DMs closed?)")

    async def stop_preview(self, why: str = ""):
        pv = self.preview
        if not pv:
            return
        p = self.by_key.get(pv["key"])
        if pv.get("dm"):
            try:
                dm = await self.fetch_channel(pv["dm"][0])
                await dm.get_partial_message(pv["dm"][1]).edit(content=f"⏹️ Preview of job **#{pv['job']}** stopped, the links no longer work.",
                                                               view=None)
            except (discord.HTTPException, AttributeError):
                pass
        self.state.data.pop("preview", None)
        self.write_gate({})
        self.state.save()
        if p:
            await self.deployer_call("DELETE", f"preview/{p['key']}")
        ch = self.get_channel(pv.get("thread") or 0)
        if ch is not None and pv.get("msg"):
            await self.edit(ch, pv["msg"], embed=discord.Embed(title=f"⏹️ Preview of job #{pv['job']} stopped", color=ui.GREY,
                                                               description=why or None), view=None)
        self.schedule_panels()

    # ------------------------------------------------------------ routines
    @property
    def routines(self) -> Dict[str, dict]:
        return self.state.data.setdefault("routines", {})

    def add_routine(self, key: str, kind: str, prompt: str, when: str, name: str = "") -> dict:
        sched = routines.parse(when)
        if not sched:
            raise ValueError("Could not read the schedule. Examples: `daily 06:00`, `mon 09:00`, `monthly 1 09:00`.")
        rid = str(int(self.state.get("routine_seq", 0)) + 1)
        self.state.set("routine_seq", int(rid))
        r = {"id": rid, "project": key, "kind": kind if kind in ("job", "ask") else "job", "prompt": prompt, "name": name or ui.first_line(prompt, 50),
             "schedule": sched, "paused": False, "next": routines.next_run(sched, time.time()), "runs": 0, "last": None, "job": None}
        self.routines[rid] = r
        self.state.save()
        self.schedule_panels(0.5)
        return r

    async def run_routine(self, r: dict, by=None) -> Optional[dict]:
        p = self.by_key.get(r["project"])
        user = by or await self.owner_member()
        if p is None or user is None or self.werkstatt.problem():
            return None
        job = await self.werkstatt.submit(r["kind"], p, f"[Routine: {r['name']}] {r['prompt']}", user)
        r.update(last=time.time(), job=job["id"], runs=r.get("runs", 0) + 1)
        self.state.save()
        await self.audit(f"⏰ Routine **{r['name']}** started job **#{job['id']}** for {self.title(p)} · <#{job['thread']}>")
        self.schedule_panels()
        return job

    async def check_routines(self):
        now = time.time()
        if self.over_budget():
            return
        for r in list(self.routines.values()):
            if r.get("paused") or r.get("next", now + 1) > now:
                continue
            r["next"] = routines.next_run(r["schedule"], now + 60)
            await self.run_routine(r)

    # ------------------------------------------------------------ morning brief
    async def morning_embed(self) -> discord.Embed:
        t = time.time()
        since = t - 86400
        e = discord.Embed(title="☀️ Good morning", color=ui.ORANGE, description=f"The last 24 hours up to {ui.ts(t, 'f')}")
        kind, label, probs = self.overall()
        e.add_field(name="Status", value=f"{panels.STATE_ICON[kind]} {label}" + ("".join(f"\n· {x}" for x in probs[:5])), inline=False)
        for p in self.projects:
            st = self.state.project(p["key"])
            act = st.get("activity") or {}
            deps = [d for d in st.get("deploys") or [] if d["at"] >= since]
            incs = [i for i in st.get("incidents") or [] if i["since"] >= since]
            errs = [x for x in self.errors.values() if x["project"] == p["key"] and x["last"] >= since]
            lines = [f"📝 {act.get('today', 0)} commits today · {act.get('week', 0)} this week · 🚀 {ui.plural(len(deps), 'deploy')}"] if p.get("repo") else []
            if p.get("health"):
                up = self.history.uptime(p["key"], since)
                lines.append((f"📶 {up:.2f} % up" if up is not None else "📶 measuring") + (f" · {ui.plural(len(incs), 'incident')}" if incs else ""))
            if (v := self.yesterday_visits(p)):
                lines.append(f"👀 yesterday {v['views']} page views · ~{v['uniq']} visitors")
            off = st.get("offsite") or {}
            if off.get("configured"):
                lines.append(f"☁️ offsite copy {'✅' if off.get('ok') else '❌'} {ui.ts(off['at'])}")
            if errs:
                lines.append(f"🐞 {ui.plural(len(errs), 'error')} seen ({sum(x['count'] for x in errs)}×)")
            prs = sum(v == "open" for v in (st.get("prs") or {}).values())
            if prs:
                lines.append(f"🔀 [{ui.plural(prs, 'open PR')}](https://github.com/{p['repo']}/pulls)")
            bt = st.get("backuptest")
            if bt:
                lines.append(f"💾 backup test {'✅' if bt.get('ok') else '❌'} {ui.ts(bt['at'])}")
            e.add_field(name=f"{p.get('emoji', '◆')} {self.title(p)}", value="\n".join(lines)[:1024], inline=False)
        ready = [j for j in self.werkstatt.jobs.values() if j["status"] == "done"]
        todo = sum(t_["status"] != "done" for t_ in self.tasks.values())
        ws = [f"{ui.plural(len(ready), 'pull request')} waiting for you"] if ready else []
        ws += [f"<#{j['thread']}> #{j['id']}" for j in ready[:5]]
        ws.append(f"📋 {ui.plural(todo, 'open task')} on the board")
        upcoming = sorted((r for r in self.routines.values() if not r.get("paused")), key=lambda r: r["next"])[:3]
        ws += [f"⏰ {r['name']} {ui.ts(r['next'])}" for r in upcoming]
        e.add_field(name="🔧 Workshop", value="\n".join(ws)[:1024], inline=False)
        e.add_field(name="🪙 Claude usage", value=self.budget_text(), inline=False)
        srv = []
        host = self.state.data.get("host") or {}
        if host.get("updates") or host.get("reboot"):
            srv.append(f"🖥️ {host.get('updates', 0)} OS updates" + (f" ({host['security']} security)" if host.get("security") else "")
                       + (" · **reboot needed**" if host.get("reboot") else "") + " · `/server`")
        srv += [f"⏳ {text}" for _, text, _ in self.expiry_problems()]
        if srv:
            e.add_field(name="🛟 Needs attention", value="\n".join(srv)[:1024], inline=False)
        if self.quiet.get("on"):
            e.set_footer(text=f"Quiet hours {self.quiet['from']:02d}:00–{self.quiet['to']:02d}:00: only outages ping you")
        return e

    def usage(self, since: float) -> Tuple[int, float]:
        js = [j for j in self.werkstatt.jobs.values() if j.get("created", 0) >= since]
        return len(js), sum(j.get("tokens", 0) for j in js)

    def usage_text(self) -> str:
        now = datetime.now(TZ)
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        parts = []
        for label, start in (("today", day), ("7 days", now - timedelta(days=7)), ("this month", day.replace(day=1))):
            n, cost = self.usage(start.timestamp())
            parts.append(f"{label}: {ui.plural(n, 'job')} · {ui.tok(cost)} tokens")
        return " · ".join(parts) + "\n-# New tokens the workers used (input + output); they count against your Claude plan's limits."

    # ------------------------------------------------------------ backup test
    async def backup_test(self, p: dict, by=None) -> Optional[dict]:
        if not (p.get("preview") or {}).get("backups_host"):
            return None
        code, out = await self.deployer_call("POST", f"backuptest/{p['key']}", timeout=900)
        rows = [line.split(" ", 2)[1:] for line in out if line.startswith("ROWS ")]
        tables = next((line.split()[1] for line in out if line.startswith("TABLES ")), "?")
        file_ = next((line.split()[1:] for line in out if line.startswith("FILE ")), ["?", "0"])
        ok = code == 0 and "RESTORE_OK" in out
        res = {"ok": ok, "at": time.time(), "tables": tables, "rows": rows, "file": file_[0],
               "size": int(file_[1]) if len(file_) > 1 and file_[1].isdigit() else 0, "log": out[-12:]}
        self.state.project(p["key"])["backuptest"] = res
        self.state.save()
        e = discord.Embed(title=f"{'✅' if ok else '❌'} Backup test {self.title(p)}: {'restore works' if ok else 'restore FAILED'}",
                          color=ui.GREEN if ok else ui.RED)
        if ok:
            e.description = (f"`{res['file']}` ({res['size'] / 1e6:.1f} MB) restored into a throwaway database: {tables} tables\n"
                             + "\n".join(f"· {name}: {cnt} rows" for name, cnt in rows))
        else:
            e.description = ui.code(out[-14:], 1800)
        if ok:
            await self.send(self.chan(None, "feed"), embed=e)
        else:
            await self.alert(e, ping=True)
        if by:
            await self.audit(f"💾 {by.display_name} ran the backup test for {self.title(p)}", embed=e)
        return res

    # ------------------------------------------------------------ projects added from Discord
    def dynamic_path(self) -> str:
        return os.path.join(os.path.dirname(self.state.path) or ".", "projects.json")

    async def add_project(self, values: Dict[str, str]) -> Tuple[dict, List[str]]:
        p = projmod.new(values.get("name", ""), values.get("repo", ""), values.get("site", ""), values.get("folder", ""),
                        values.get("rules", ""), taken=set(self.by_key))
        notes = []
        info = await self.gh.repo(p["repo"])
        if info is None:
            try:
                made = await self.gh.create_repo(p["repo"].split("/", 1)[1])
                p["repo"] = made.get("full_name") or p["repo"]
                notes.append(f"Created the private repo [{p['repo']}](https://github.com/{p['repo']}).")
            except Exception as e:
                notes.append(f"The repo does not exist and Forge could not create it ({e}). Create it on GitHub and give the "
                             "Forge token access to it.")
        else:
            p["branch"] = info.get("default_branch") or "main"
        dyn = [q for q in self.projects if q.get("added")] + [p]
        projmod.save_dynamic(self.dynamic_path(), dyn)
        p["added"] = True
        await self.reload_projects()
        if p.get("folder"):
            notes.append(f"Deploy runs `{projmod.TEMPLATE_CMD}` in `{p['folder']}` on the server. The folder must be a git "
                         "checkout of the repo with a docker-compose.yml.")
        return p, notes

    async def remove_project(self, key: str) -> bool:
        p = self.by_key.get(key)
        if not p or not p.get("added"):
            return False
        projmod.save_dynamic(self.dynamic_path(), [q for q in self.projects if q.get("added") and q["key"] != key])
        cat = self.guild.get_channel(self.state.data.get("layout", {}).get(key) or 0) if self.guild else None
        await self.reload_projects()
        if isinstance(cat, discord.CategoryChannel):
            await self.attempt(cat.edit(name=f"🗄 {self.title(p).upper()} (ARCHIVED)"), "archive category")
        return True

    async def reload_projects(self):
        from .events import Health
        bundled = os.environ.get("PROJECTS_PATH", "projects.json")
        self.projects = projmod.load(bundled, self.dynamic_path()) if os.path.exists(bundled) else self.projects
        self.by_key = {p["key"]: p for p in self.projects}
        for p in self.projects:
            self.health.setdefault(p["key"], Health())
        if self.guild:
            await self.ensure_layout(self.guild)
            from .commands import add_commands
            self.tree.clear_commands(guild=None)
            self.tree.clear_commands(guild=self.guild)
            add_commands(self)
            self.tree.copy_global_to(guild=self.guild)
            await self.tree.sync(guild=self.guild)
            await self.update_panels()
            await self.update_infos()
