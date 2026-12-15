"""Discord layouts (components v2): live dashboard, control panel and task board, plus the forms (modals).

Every button carries a custom_id `forge:<action>:<args>`; Forge handles them in on_interaction, so they keep
working after restarts without registering views."""
import time
from typing import Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

import discord
from discord import ui as dui

from . import routines as rt
from . import ui

Btn = discord.ButtonStyle
STATE_ICON = {"ok": "🟢", "warn": "🟡", "down": "🔴", "busy": "🔨"}
ACCENT = {"ok": ui.GREEN, "warn": ui.YELLOW, "down": ui.RED, "busy": ui.BLUE}
JOB_STATUS = {"waiting": "⏸️ waiting", "queued": "⏳ queued", "running": "🔄 working", "done": "🟣 PR ready", "answered": "✅ answered",
              "merged": "✅ merged", "dropped": "🗑️ discarded", "failed": "❌ failed", "stopped": "⏹️ stopped"}


def button(label: str, cid: str, emoji: Optional[str] = None, style=Btn.secondary, disabled: bool = False) -> dui.Button:
    return dui.Button(label=label, custom_id=cid, emoji=emoji, style=style, disabled=disabled)


def link(label: str, url: str, emoji: Optional[str] = None) -> dui.Button:
    return dui.Button(label=label, url=url, emoji=emoji)


def chan_url(ch) -> Optional[str]:
    return f"https://discord.com/channels/{ch.guild.id}/{ch.id}" if ch is not None else None


def row(*items) -> dui.ActionRow:
    r = dui.ActionRow()
    for it in items:
        if it is not None:
            r.add_item(it)
    return r


# ------------------------------------------------------------------ dashboard
def dashboard(bot, fname: str) -> dui.LayoutView:
    kind, label, problems = bot.overall()
    now = time.time()
    v = dui.LayoutView(timeout=None)
    c = dui.Container(accent_colour=discord.Colour(ACCENT[kind]))
    head = f"# {STATE_ICON[kind]} {label}"
    if problems:
        head += "\n" + "\n".join(f"- {p}" for p in problems[:6])
    head += f"\n-# Live · updated {ui.ts(now)}"
    c.add_item(dui.TextDisplay(head))
    for p in bot.projects:
        c.add_item(dui.Separator())
        c.add_item(dui.TextDisplay(bot.dashboard_block(p)))
    c.add_item(dui.Separator())
    c.add_item(dui.TextDisplay(bot.server_block()))
    c.add_item(dui.MediaGallery(discord.MediaGalleryItem(f"attachment://{fname}", description="Response time, availability, CPU/RAM")))
    c.add_item(dui.TextDisplay("### 🔧 Workshop\n" + bot.workshop_summary()))
    c.add_item(dui.Separator())
    links = [link(bot.title(p), p["site"], p.get("emoji")) for p in bot.projects if p.get("site")][:1]
    c.add_item(row(button("Refresh", "forge:refresh:dash", "🔄"),
                   button("Full board", "forge:fullboard:x", "🖼️"),
                   *links,
                   link("Control", chan_url(bot.chan(None, "control")), "⚡") if bot.chan(None, "control") else None,
                   link("Board", chan_url(bot.chan_key("workshop", "board")), "📋") if bot.chan_key("workshop", "board") else None))
    v.add_item(c)
    return v


# ------------------------------------------------------------------ channel cards
OWN_MESSAGE = {("hq", "dashboard"), ("hq", "control"), ("workshop", "board"), ("workshop", "routines")}
INFO = {
    ("hq", "feed"): ("📰", "Feed", "Everything from every project in one line each: commits, pull requests, deploys, incidents. "
                     "Every Monday at 9:00 the weekly report lands here."),
    ("hq", "deploys"): ("🚀", "Deploys", "Every deploy live: **🔨 Deploying …** turns into **🚀 is live** with the time it took and "
                        "what changed. Deploy yourself in ⚡ control or with `/deploy`."),
    ("hq", "alerts"): ("🚨", "Alerts", "Forge pings you here when a site is down (the message counts up live and turns green when it "
                       "is back), a container stops or keeps restarting, errors show up in the logs, a backup is missing, a disk "
                       "fills up, or a certificate or domain is about to expire. During quiet hours only outages ping you."),
    ("commits",): ("📝", "Commits", "Every push to the main branch, with `+/−` lines per commit and a link to the changes."),
    ("github",): ("🔀", "Pull requests", "Pull requests and issues: opened, merged, closed. Pull requests of the Claude workers show up here too."),
    ("workshop", "chat"): ("💡", "Chat", "Write anything here that is not about one of your projects: a question, a text to write, "
                           "research, a script, a small tool. Every message gets its own thread with a worker, and you keep talking "
                           "in that thread. Attach screenshots or files, or send a voice message. Files the worker makes are attached."),
    ("workshop", "jobs"): ("🔧", "Jobs", "Every job of a Claude worker gets its own thread here: live plan and steps, then the result "
                           "or a pull request with **Merge** / **Discard**. Keep writing in a thread and the same worker continues."),
    ("system", "commands"): ("💬", "Commands", "Type `/` here to use Forge. Everything also works with the buttons in ⚡ control."),
    ("system", "audit"): ("🧾", "Audit log", "Everything Forge did on your behalf: deploys and restarts with their full output, "
                          "merges, discards and started jobs."),
    ("system", "archive"): ("🗂️", "Archive", "Every night at 4:30 Forge writes yesterday's messages of feed, deploys, alerts, "
                            "commits, pull requests, audit and commands into one file per channel, posts them here and clears "
                            "those channels. Live messages stay: these cards, pinned messages, open incidents, the newest deploy "
                            "and fresh errors. Job threads: archived a day after they are finished, deleted after 30 days (the whole "
                            "thread lands here as a file first). Open pull requests are never touched. `/tidy` does it right now."),
}
COMMANDS = [("/status", "project status"), ("/commits", "latest commits"), ("/deploys", "recent deploys"), ("/deploy", "deploy now"),
            ("/logs", "container logs and restart"), ("/job", "let a worker build something (screenshot, after)"),
            ("/ask", "question about the code"), ("/review", "review a pull request"), ("/jobs", "all jobs"),
            ("/continue", "more instructions in a job thread"), ("/task", "add a task to the board"), ("/tasks", "list all tasks"),
            ("/remember", "note for every future worker"), ("/memory", "list or remove notes"), ("/budget", "monthly Claude limit"),
            ("/preview", "preview links or stop it"), ("/errors", "errors found in the logs"), ("/snapshot", "save the database now"), ("/offsite", "copy backups offsite now"),
            ("/snapshots", "list and restore database snapshots"), ("/backuptest", "check that the newest backup restores"),
            ("/server", "OS updates, certificates, domains, storage"), ("/lighthouse", "PageSpeed scores"),
            ("/visitors", "page views without cookies"), ("/slowqueries", "slowest database queries"), ("/report", "monthly report image"),
            ("/quiet", "quiet hours at night"), ("/tidy", "archive and clear the channels now"), ("/rebuild", "rebuild all of Forge"), ("/usage", "what the workers used"), ("/project new", "add a project"),
            ("/help", "everything at a glance")]


def info(bot, ck: str, key: str, p: Optional[dict]) -> dui.LayoutView:
    emoji, title, text = INFO.get((ck, key)) or INFO[(key,)]
    if p:
        title = f"{title} · {bot.title(p)}"
    v = dui.LayoutView(timeout=None)
    c = dui.Container(accent_colour=discord.Colour(ui.GREY if not p else ui.ORANGE))
    c.add_item(dui.TextDisplay(f"## {emoji} {title}\n{text}"))
    body = info_body(bot, ck, key, p)
    if body:
        c.add_item(dui.Separator())
        c.add_item(dui.TextDisplay(body[:3500]))
    c.add_item(dui.TextDisplay(f"-# Kept up to date by Forge · {ui.ts(time.time())}"))
    v.add_item(c)
    return v


def info_body(bot, ck: str, key: str, p: Optional[dict]) -> str:
    now = time.time()
    if key == "commits" and p:
        cs = (bot.gh_cache.get(p["key"]) or {}).get("commits") or []
        act = bot.state.project(p["key"]).get("activity") or {}
        head = f"**Latest commits** · {act.get('today', 0)} today · {act.get('week', 0)} this week"
        return head + "\n" + ("\n".join(f"{ui.commit_link(p['repo'], c['sha'])} {ui.first_line(c['commit']['message'], 70)} · "
                                         f"{ui.ts(discord.utils.parse_time(c['commit']['committer']['date']).timestamp())}"
                                         for c in cs[:6]) or "-# loading …")
    if key == "github" and p:
        cache = bot.gh_cache.get(p["key"]) or {}
        prs, iss = cache.get("pulls") or [], cache.get("issues") or []
        out = [f"**Open pull requests** · {len(prs)}"] + [f"[#{x['number']}]({x['html_url']}) {ui.first_line(x['title'], 70)}" for x in prs[:6]]
        if not prs:
            out.append("-# none")
        out += [f"**Open issues** · {len(iss)}"] + [f"[#{x['number']}]({x['html_url']}) {ui.first_line(x['title'], 70)}" for x in iss[:6]]
        if not iss:
            out.append("-# none")
        return "\n".join(out)
    if (ck, key) == ("hq", "deploys"):
        out = []
        for q in bot.projects:
            st = bot.state.project(q["key"])
            live, hist = st.get("deployed"), st.get("deploys") or []
            line = f"{q.get('emoji', '◆')} **{bot.title(q)}** · " + (f"live `{live['sha'][:7]}` {ui.ts(live['at'])}" if live else "no deploy seen yet")
            if hist:
                line += "\n" + "\n".join(f"-# {'✅' if d.get('ok', True) else '⚠️'} `{d['sha'][:7]}` {ui.first_line(d['msg'], 60)} · "
                                         f"{ui.ts(d['at'])}" + (f" · {ui.dur(d['took'])}" if d.get("took") else "") for d in hist[:3])
            out.append(line)
        return "\n".join(out)
    if (ck, key) == ("hq", "alerts"):
        probs = bot.problems()
        out = ["**Right now:** " + ("🟢 no problems" if not probs else "🔴 " + " · ".join(probs))]
        for q in bot.projects:
            incs = [i for i in bot.state.project(q["key"]).get("incidents") or []]
            if q.get("health"):
                up = bot.history.uptime(q["key"], now - 7 * 86400)
                out.append(f"{q.get('emoji', '◆')} **{bot.title(q)}** · " + (f"{up:.2f} % up (7d)" if up is not None else "measuring")
                           + (f" · last incident {ui.ts(incs[0]['since'])}, {ui.dur(incs[0]['took'])}" if incs else " · no incident yet"))
        out += bot.expiry_lines()
        errs = sorted((e for e in bot.errors.values() if not e.get("muted")), key=lambda e: e["last"], reverse=True)
        if errs:
            out.append(f"**Errors in the logs** · {len(errs)} · " + " · ".join(f"{ui.first_line(e['title'], 40)} ({e['count']}×)" for e in errs[:3]))
        for q in bot.projects:
            bt = bot.state.project(q["key"]).get("backuptest")
            if bt:
                out.append(f"💾 {bot.title(q)} backup test {'✅ restore works' if bt.get('ok') else '❌ restore failed'} {ui.ts(bt['at'])}")
        return "\n".join(out)
    if (ck, key) == ("hq", "feed"):
        out = []
        for q in bot.projects:
            st = bot.state.project(q["key"])
            act = st.get("activity") or {}
            deps = [d for d in st.get("deploys") or [] if d["at"] >= now - 7 * 86400]
            out.append(f"{q.get('emoji', '◆')} **{bot.title(q)}** · {act.get('week', 0)} commits · {ui.plural(len(deps), 'deploy')} this week")
        return "\n".join(out)
    if (ck, key) == ("workshop", "jobs"):
        js = bot.werkstatt.recent(6)
        head = "**Workshop** · " + bot.workshop_summary() + "\n🪙 " + bot.usage_text().split("\n")[0]
        if not js:
            return head + "\n-# No jobs yet. Start one in ⚡ control (**Job** / **Ask**) or from a task on 📋 board."
        return head + "\n" + "\n".join(f"{JOB_STATUS.get(j['status'], j['status'])} · **#{j['id']}** <#{j['thread']}>"
                                        + (f" · [PR #{j['pr']}]({j['pr_url']})" if j.get("pr") else "") for j in js)
    if (ck, key) == ("system", "commands"):
        return "\n".join(f"`{c}` {d}" for c, d in COMMANDS)
    if (ck, key) == ("system", "audit"):
        return "-# Only actions taken through Forge are logged here. Automatic events go to 📰 feed."
    return ""


# ------------------------------------------------------------------ control panel
def control(bot) -> dui.LayoutView:
    v = dui.LayoutView(timeout=None)
    c = dui.Container(accent_colour=discord.Colour(ui.ORANGE))
    c.add_item(dui.TextDisplay("# 🎛️ Control panel\nDeploy, restart, read logs and hand work to Claude workers.\n"
                               "-# Only the server owner can use these buttons. Everything you do here is logged in #audit."))
    for p in bot.projects:
        c.add_item(dui.Separator(spacing=discord.SeparatorSpacing.large))
        acc = link("Open site" if p.get("site") else "GitHub", p.get("site") or f"https://github.com/{p.get('repo')}", "↗️")
        c.add_item(dui.Section(dui.TextDisplay(f"### {p.get('emoji', '◆')} {bot.title(p)}\n{bot.project_line(p)}"), accessory=acc))
        k, code = p["key"], bool(p.get("repo"))
        c.add_item(row(button("Job", f"forge:new:job:{k}", "🛠️", Btn.primary, disabled=not code),
                       button("Ask", f"forge:new:ask:{k}", "💬", disabled=not code),
                       button("Quick", f"forge:quick:{k}", "⚡", disabled=not code),
                       button("Deploy", f"forge:deploy:{k}", "🚀", Btn.success, disabled=not (p.get("deploy") and bot.deployer)),
                       button("Containers", f"forge:svc:{k}", "📦", disabled=not p.get("compose"))))
    c.add_item(dui.Separator(spacing=discord.SeparatorSpacing.large))
    c.add_item(dui.TextDisplay(bot.workshop_text() + bot.preview_text()))
    jobs_ch, board_ch = bot.chan_key("workshop", "jobs"), bot.chan_key("workshop", "board")
    c.add_item(row(link("All jobs", chan_url(jobs_ch), "🔧") if jobs_ch else None,
                   link("Task board", chan_url(board_ch), "📋") if board_ch else None,
                   button("New project", "forge:projectnew:x", "➕"),
                   button("Refresh", "forge:refresh:panel", "🔄")))
    v.add_item(c)
    return v


# ------------------------------------------------------------------ task board
def board(bot) -> dui.LayoutView:
    v = dui.LayoutView(timeout=None)
    c = dui.Container(accent_colour=discord.Colour(ui.PURPLE))
    tasks = bot.tasks
    open_n = sum(t["status"] != "done" for t in tasks.values())
    n = max(1, len(bot.code_projects))
    cap = max(1, (40 - 6 - 5 * n) // (3 * n))          # Discord allows 40 components per message
    c.add_item(dui.TextDisplay("# 📋 Task board\nCollect what needs doing. **Open** a task to hand it to a Claude worker, "
                               f"edit it, mark it done or delete it.\n-# {ui.plural(open_n, 'open task')}"))
    for p in bot.code_projects:
        mine = sorted((t for t in tasks.values() if t["project"] == p["key"] and t["status"] != "done"),
                      key=lambda t: (t["status"] != "doing", int(t["id"])))
        c.add_item(dui.Separator(spacing=discord.SeparatorSpacing.large))
        c.add_item(dui.TextDisplay(f"### {p.get('emoji', '◆')} {bot.title(p)}" + (f" · {len(mine)} open" if mine else "")
                                   + ("" if mine else "\n-# Nothing planned.")))
        for t in mine[:cap]:
            c.add_item(dui.Section(dui.TextDisplay(task_text(bot, t)),
                                   accessory=button("Open", f"forge:taskopen:{t['id']}", "📂")))
        if len(mine) > cap:
            c.add_item(dui.TextDisplay(f"-# … and {len(mine) - cap} more · `/tasks` lists all"))
        c.add_item(row(button("Add task", f"forge:taskadd:{p['key']}", "➕")))
    done = sorted((t for t in tasks.values() if t["status"] == "done"), key=lambda t: t.get("done_at", 0), reverse=True)[:4]
    if done:
        c.add_item(dui.Separator())
        c.add_item(dui.TextDisplay("-# ✅ Recently done: " + " · ".join(f"#{t['id']} {ui.first_line(t['text'], 40)}" for t in done)))
    v.add_item(c)
    return v


def task_text(bot, t: dict) -> str:
    s = f"**#{t['id']}** {ui.first_line(t['text'], 180)}"
    sub = [f"added {ui.ts(t['created'])}"]
    job = bot.werkstatt.jobs.get(str(t.get("job") or ""))
    if job:
        sub.insert(0, f"{JOB_STATUS.get(job['status'], job['status'])} in <#{job['thread']}>")
        if job.get("pr_url") and job["status"] == "done":
            sub.insert(1, f"[PR #{job['pr']}]({job['pr_url']})")
    return s + "\n-# " + " · ".join(sub)


def task_card(bot, t: dict) -> Tuple[discord.Embed, dui.View]:
    p = bot.by_key[t["project"]]
    e = discord.Embed(title=f"📋 Task #{t['id']}", description=t["text"][:3500], color=ui.PURPLE)
    e.set_author(name=bot.title(p))
    job = bot.werkstatt.jobs.get(str(t.get("job") or ""))
    if job:
        e.add_field(name="Worker", value=f"{JOB_STATUS.get(job['status'], job['status'])} · <#{job['thread']}>")
    e.set_footer(text=f"Status: {t['status']}")
    v = dui.View(timeout=600)
    busy = job is not None and job["status"] in ("queued", "running", "done")
    v.add_item(button("Run as job", f"forge:taskrun:{t['id']}", "▶️", Btn.primary, disabled=busy or t["status"] == "done"))
    v.add_item(button("Edit", f"forge:taskedit:{t['id']}", "✏️"))
    if t["status"] == "done":
        v.add_item(button("Reopen", f"forge:taskreopen:{t['id']}", "↩️"))
    else:
        v.add_item(button("Done", f"forge:taskdone:{t['id']}", "✅", Btn.success))
    v.add_item(button("Delete", f"forge:taskdel:{t['id']}", "🗑️", Btn.danger))
    return e, v


# ------------------------------------------------------------------ routines
def routines_panel(bot) -> dui.LayoutView:
    v = dui.LayoutView(timeout=None)
    c = dui.Container(accent_colour=discord.Colour(ui.BLUE))
    rs = bot.routines
    c.add_item(dui.TextDisplay("# ⏰ Routines\nJobs that run on their own on a schedule. Each run opens a normal job thread in 🔧 jobs, "
                               "so you get a pull request or an answer like always.\n"
                               "-# Schedules: `daily 06:00` · `mon 09:00` · `monthly 1 09:00` (Berlin time)"))
    n = max(1, len(bot.code_projects))
    cap = max(1, (40 - 4 - 6 * n) // (3 * n))
    for p in bot.code_projects:
        mine = sorted((r for r in rs.values() if r["project"] == p["key"]), key=lambda r: r["next"])
        c.add_item(dui.Separator(spacing=discord.SeparatorSpacing.large))
        c.add_item(dui.TextDisplay(f"### {p.get('emoji', '◆')} {bot.title(p)}" + ("" if mine else "\n-# No routines yet.")))
        for r in mine[:cap]:
            c.add_item(dui.Section(dui.TextDisplay(routine_text(bot, r)), accessory=button("Manage", f"forge:routineopen:{r['id']}", "⚙️")))
        have = {r.get("template") for r in mine}
        c.add_item(row(button("Add routine", f"forge:routineadd:{p['key']}", "➕"),
                       *[button(name, f"forge:routinetpl:{p['key']}:{k}", emoji) for k, (emoji, name, *_) in rt.TEMPLATES.items()
                         if k not in have]))
    v.add_item(c)
    return v


def routine_text(bot, r: dict) -> str:
    state = "⏸️ paused" if r.get("paused") else f"next {ui.ts(r['next'])}"
    sub = [f"{'🛠️ job' if r['kind'] == 'job' else '💬 ask'} · {rt.describe(r['schedule'])}", state]
    job = bot.werkstatt.jobs.get(str(r.get("job") or ""))
    if job:
        sub.append(f"last: {JOB_STATUS.get(job['status'], job['status'])} <#{job['thread']}>")
    return f"**{ui.first_line(r['name'], 80)}**\n-# " + " · ".join(sub)


def routine_card(bot, r: dict) -> Tuple[discord.Embed, dui.View]:
    p = bot.by_key.get(r["project"])
    e = discord.Embed(title=f"⏰ {r['name']}", description=r["prompt"][:3500], color=ui.BLUE)
    e.set_author(name=bot.title(p) if p else r["project"])
    e.add_field(name="Schedule", value=rt.describe(r["schedule"]))
    e.add_field(name="Next run", value="paused" if r.get("paused") else ui.ts(r["next"]))
    e.add_field(name="Runs", value=str(r.get("runs", 0)))
    v = dui.View(timeout=600)
    v.add_item(button("Run now", f"forge:routinerun:{r['id']}", "▶️", Btn.primary))
    v.add_item(button("Edit", f"forge:routineedit:{r['id']}", "✏️"))
    v.add_item(button("Resume" if r.get("paused") else "Pause", f"forge:routinepause:{r['id']}", "▶️" if r.get("paused") else "⏸️"))
    v.add_item(button("Delete", f"forge:routinedel:{r['id']}", "🗑️", Btn.danger))
    return e, v


# ------------------------------------------------------------------ errors
def error_view(e: dict) -> dui.View:
    v = dui.View(timeout=None)
    v.add_item(button("Fix with worker", f"forge:errfix:{e['id']}", "🔧", Btn.primary, disabled=bool(e.get("job"))))
    v.add_item(button("Unmute" if e.get("muted") else "Mute", f"forge:errmute:{e['id']}", "🔔" if e.get("muted") else "🔕"))
    return v


# ------------------------------------------------------------------ small ephemeral views
def confirm(label: str, cid: str, emoji: str, style=Btn.danger) -> dui.View:
    v = dui.View(timeout=120)
    v.add_item(button(label, cid, emoji, style))
    return v


def services(p: dict, containers: Optional[List[dict]], picked: Optional[str] = None) -> dui.View:
    v = dui.View(timeout=600)
    cs = [c for c in containers or [] if c["project"] == p.get("compose")]
    if cs:
        sel = dui.Select(custom_id=f"forge:svcpick:{p['key']}", placeholder="Pick a container for its logs",
                         options=[discord.SelectOption(label=c["service"], value=c["service"], default=c["service"] == picked,
                                                       description=(c["status"] or c["state"])[:100],
                                                       emoji="🟢" if c["state"] == "running" and c["health"] != "unhealthy" else "🔴")
                                  for c in cs[:25]])
        v.add_item(sel)
    if picked:
        v.add_item(button("Refresh logs", f"forge:logs:{p['key']}:{picked}", "🔄"))
        v.add_item(button(f"Restart {picked}", f"forge:restart:{p['key']}:{picked}", "♻️", Btn.danger))
    return v


# ------------------------------------------------------------------ forms
Field = Tuple[str, str, bool, str, str, bool]     # name, label, long, placeholder, default, required


class Form(dui.Modal):
    def __init__(self, title: str, fields: Sequence[Field], done: Callable[[discord.Interaction, Dict[str, str]], Awaitable[None]]):
        super().__init__(title=title[:45], timeout=1800)
        self.inputs: Dict[str, dui.TextInput] = {}
        for name, label, long, placeholder, default, required in fields:
            t = dui.TextInput(label=label[:45], style=discord.TextStyle.paragraph if long else discord.TextStyle.short,
                              placeholder=placeholder[:100] or None, default=default[:4000] or None, required=required,
                              max_length=4000 if long else 100)
            self.inputs[name] = t
            self.add_item(t)
        self.done = done

    async def on_submit(self, i: discord.Interaction):
        await self.done(i, {k: (t.value or "").strip() for k, t in self.inputs.items()})

    async def on_error(self, i: discord.Interaction, error: Exception):
        msg = f"❌ That did not work: {error}"
        if i.response.is_done():
            await i.followup.send(msg, ephemeral=True)
        else:
            await i.response.send_message(msg, ephemeral=True)
