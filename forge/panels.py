"""Discord layouts (components v2): live dashboard, control panel and task board, plus the forms (modals).

Every button carries a custom_id `forge:<action>:<args>`; Forge handles them in on_interaction, so they keep
working after restarts without registering views."""
import time
from typing import Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

import discord
from discord import ui as dui

from . import ui

Btn = discord.ButtonStyle
STATE_ICON = {"ok": "🟢", "warn": "🟡", "down": "🔴", "busy": "🔨"}
ACCENT = {"ok": ui.GREEN, "warn": ui.YELLOW, "down": ui.RED, "busy": ui.BLUE}
JOB_STATUS = {"queued": "⏳ queued", "running": "🔄 working", "done": "🟣 PR ready", "answered": "✅ answered",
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


# ------------------------------------------------------------------ control panel
def control(bot) -> dui.LayoutView:
    v = dui.LayoutView(timeout=None)
    c = dui.Container(accent_colour=discord.Colour(ui.ORANGE))
    c.add_item(dui.TextDisplay("# 🎛️ Control panel\nDeploy, restart, read logs and hand work to Claude workers.\n"
                               "-# Only the server owner can use these buttons. Everything you do here is logged in #audit."))
    for p in bot.projects:
        c.add_item(dui.Separator(spacing=discord.SeparatorSpacing.large))
        acc = link("Open site" if p.get("site") else "GitHub", p.get("site") or f"https://github.com/{p['repo']}", "↗️")
        c.add_item(dui.Section(dui.TextDisplay(f"### {p.get('emoji', '◆')} {bot.title(p)}\n{bot.project_line(p)}"), accessory=acc))
        k = p["key"]
        c.add_item(row(button("Job", f"forge:new:job:{k}", "🛠️", Btn.primary),
                       button("Ask", f"forge:new:ask:{k}", "💬"),
                       button("Review PR", f"forge:new:review:{k}", "🔍"),
                       button("Deploy", f"forge:deploy:{k}", "🚀", Btn.success, disabled=not (p.get("deploy") and bot.deployer)),
                       button("Containers", f"forge:svc:{k}", "📦", disabled=not p.get("compose"))))
    c.add_item(dui.Separator(spacing=discord.SeparatorSpacing.large))
    c.add_item(dui.TextDisplay(bot.workshop_text()))
    jobs_ch, board_ch = bot.chan_key("workshop", "jobs"), bot.chan_key("workshop", "board")
    c.add_item(row(link("All jobs", chan_url(jobs_ch), "🛠️") if jobs_ch else None,
                   link("Task board", chan_url(board_ch), "📋") if board_ch else None,
                   button("Refresh", "forge:refresh:panel", "🔄")))
    v.add_item(c)
    return v


# ------------------------------------------------------------------ task board
def board(bot) -> dui.LayoutView:
    v = dui.LayoutView(timeout=None)
    c = dui.Container(accent_colour=discord.Colour(ui.PURPLE))
    tasks = bot.tasks
    open_n = sum(t["status"] != "done" for t in tasks.values())
    n = max(1, len(bot.projects))
    cap = max(1, (40 - 6 - 5 * n) // (3 * n))          # Discord allows 40 components per message
    c.add_item(dui.TextDisplay("# 📋 Task board\nCollect what needs doing. **Open** a task to hand it to a Claude worker, "
                               f"edit it, mark it done or delete it.\n-# {ui.plural(open_n, 'open task')}"))
    for p in bot.projects:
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
