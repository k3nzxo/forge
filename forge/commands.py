"""Forge slash commands."""
import asyncio
import io
import time
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import discord
from discord import app_commands

from . import charts, panels, ui

TZ = ZoneInfo("Europe/Berlin")


def add_commands(bot):
    from .bot import commit_line      # only here: bot.py imports this module
    tree = bot.tree
    all_choices = [app_commands.Choice(name=bot.title(p), value=p["key"]) for p in bot.projects]
    choices = [app_commands.Choice(name=bot.title(p), value=p["key"]) for p in bot.code_projects]
    ask_choices = choices + [app_commands.Choice(name="💡 General question (no project)", value="general")]
    deploy_choices = [c for c in all_choices if bot.by_key[c.value].get("deploy")] or all_choices

    def pick(choice: Optional[app_commands.Choice[str]]) -> dict:
        return bot.by_key[choice.value] if choice else bot.projects[0]

    async def allowed(i: discord.Interaction, owner: bool = False) -> bool:
        if not bot.ours(i.guild):
            await i.response.send_message("Forge only works on kenzxo.dev.", ephemeral=True)
            return False
        if owner and not bot.is_owner(i.user):
            await i.response.send_message("Only the server owner can do that.", ephemeral=True)
            return False
        return True

    @tree.command(name="status", description="Project status: site, deploys, containers, backup, GitHub")
    @app_commands.describe(project="Which project")
    @app_commands.choices(project=all_choices)
    async def status(i: discord.Interaction, project: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i):
            return
        p = pick(project)
        if p.get("health"):
            ok, ms, err = await bot.check_health(p)
            bot.last_health[p["key"]] = (ok, ms, err, time.time())
        e = bot.project_embed(p)
        e.set_image(url=None)
        await i.response.send_message(embed=e, ephemeral=True)

    @tree.command(name="commits", description="The latest commits")
    @app_commands.describe(project="Which project", count="How many (1–20)")
    @app_commands.choices(project=choices)
    async def commits(i: discord.Interaction, project: Optional[app_commands.Choice[str]] = None,
                      count: app_commands.Range[int, 1, 20] = 8):
        if not await allowed(i):
            return
        p = pick(project)
        await i.response.defer(ephemeral=True)
        try:
            cs = await bot.gh.commits(p["repo"], p.get("branch", "main"), count)
        except Exception as ex:
            await i.followup.send(f"GitHub is not answering right now: {ex}")
            return
        lines = [f"{commit_line(p['repo'], c)} · {ui.author(c)} · "
                 f"{ui.ts(discord.utils.parse_time(c['commit']['committer']['date']).timestamp())}" for c in cs]
        await i.followup.send(embed=discord.Embed(title=f"{bot.title(p)} · last {len(cs)} commits", color=ui.ORANGE,
                                                  url=f"https://github.com/{p['repo']}/commits", description=ui.lines_capped(lines)))

    @tree.command(name="deploys", description="The latest deploys")
    @app_commands.describe(project="Which project")
    @app_commands.choices(project=all_choices)
    async def deploys(i: discord.Interaction, project: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i):
            return
        p = pick(project)
        hist = bot.state.project(p["key"]).get("deploys") or []
        if not hist:
            await i.response.send_message(f"Forge has not seen a deploy of {bot.title(p)} yet.", ephemeral=True)
            return
        lines = [f"{'✅' if d.get('ok', True) else '⚠️'} {ui.commit_link(p['repo'], d['sha'])} {ui.first_line(d['msg'], 70)} · "
                 f"{ui.plural(d['n'], 'commit')} · {ui.ts(d['at'])}" + (f" · {ui.dur(d['took'])}" if d.get("took") else "")
                 for d in hist[:12]]
        await i.response.send_message(embed=discord.Embed(title=f"{bot.title(p)} · recent deploys", color=ui.GREEN,
                                                          description=ui.lines_capped(lines)), ephemeral=True)

    @tree.command(name="deploy", description="Deploy a project now (git pull and rebuild)")
    @app_commands.describe(project="Which project")
    @app_commands.choices(project=deploy_choices)
    async def deploy(i: discord.Interaction, project: app_commands.Choice[str]):
        if not await allowed(i, owner=True):
            return
        p = bot.by_key[project.value]
        msg = await bot.run_action(p["key"], i.user)
        await i.response.send_message(f"🔨 Deploying **{bot.title(p)}** · live output: {msg.jump_url if msg else 'not available'}",
                                      ephemeral=True)

    @tree.command(name="logs", description="Container logs and restart buttons")
    @app_commands.describe(project="Which project")
    @app_commands.choices(project=all_choices)
    async def logs(i: discord.Interaction, project: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i, owner=True):
            return
        await bot.show_logs(i, pick(project), None)

    async def submit(i: discord.Interaction, kind: str, project, text: str, pr: Optional[int] = None,
                     attachment: Optional[discord.Attachment] = None, after: Optional[int] = None):
        if not await allowed(i, owner=True):
            return
        if (prob := bot.werkstatt.problem()):
            await i.response.send_message(f"The workshop is not set up yet: {prob}", ephemeral=True)
            return
        if after is not None and str(after) not in bot.werkstatt.jobs:
            await i.response.send_message(f"There is no job #{after}.", ephemeral=True)
            return
        files = None
        if attachment is not None:
            await i.response.defer(ephemeral=True, thinking=True)
            files = await bot.save_attachments(f"cmd-{i.id}", [attachment])
        await bot.start_job(i, kind, pick(project), text, pr, after=str(after) if after else None, files=files)

    @tree.command(name="job", description="Claude worker: build something (own branch, pull request at the end)")
    @app_commands.describe(task="What should be done?", project="Which project", screenshot="An image or file for the worker",
                           after="Start only after this job's pull request is merged (job number)")
    @app_commands.choices(project=choices)
    async def job(i: discord.Interaction, task: str, project: Optional[app_commands.Choice[str]] = None,
                  screenshot: Optional[discord.Attachment] = None, after: Optional[int] = None):
        await submit(i, "job", project, task, attachment=screenshot, after=after)

    @tree.command(name="ask", description="Claude worker: answer a question about the code or anything else (changes nothing)")
    @app_commands.describe(question="What do you want to know?", project="Which project, or General for anything else")
    @app_commands.choices(project=ask_choices)
    async def ask(i: discord.Interaction, question: str, project: Optional[app_commands.Choice[str]] = None):
        await submit(i, "ask", project, question)

    @tree.command(name="review", description="Claude worker: review a pull request")
    @app_commands.describe(pr="Pull request number", project="Which project", focus="Anything to focus on? (optional)")
    @app_commands.choices(project=choices)
    async def review(i: discord.Interaction, pr: int, project: Optional[app_commands.Choice[str]] = None, focus: str = ""):
        await submit(i, "review", project, f"Review pull request #{pr}." + (f" Focus on: {focus}" if focus else ""), pr)

    @tree.command(name="jobs", description="Jobs of the Claude workers")
    async def jobs(i: discord.Interaction):
        if not await allowed(i):
            return
        js = bot.werkstatt.recent(15)
        if not js:
            await i.response.send_message("No jobs yet. Start one with `/job` or in #control.", ephemeral=True)
            return
        lines = [f"{panels.JOB_STATUS.get(j['status'], j['status'])} · **#{j['id']}** <#{j['thread']}> · {bot.title(bot.by_key[j['project']])}"
                 + (f" · [PR #{j['pr']}]({j['pr_url']})" if j.get("pr") else "") + f" · {ui.ts(j['created'])}" for j in js]
        run, queued = bot.werkstatt.counts()
        e = discord.Embed(title="🛠️ Workshop", color=ui.ORANGE, description=ui.lines_capped(lines))
        e.set_footer(text=f"{run} working · {queued} queued · {ui.tok(sum(j.get('tokens', 0) for j in bot.werkstatt.jobs.values()))} tokens so far")
        await i.response.send_message(embed=e, ephemeral=True)

    @tree.command(name="continue", description="In a job thread: give the worker further instructions")
    @app_commands.describe(text="What should it do next?")
    async def cont(i: discord.Interaction, text: str):
        if not await allowed(i, owner=True):
            return
        job = bot.werkstatt.by_thread(i.channel_id) if isinstance(i.channel, discord.Thread) else None
        if job is None:
            await i.response.send_message("This only works inside a job thread.", ephemeral=True)
            return
        await i.response.send_message(f"➡️ {text[:1800]}")
        await bot.werkstatt.follow(job, text, i.channel)

    @tree.command(name="task", description="Put a task on the board")
    @app_commands.describe(text="What needs doing?", project="Which project")
    @app_commands.choices(project=choices)
    async def task(i: discord.Interaction, text: str, project: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i, owner=True):
            return
        p = pick(project)
        t = bot.add_task(p["key"], text, i.user)
        await i.response.send_message(f"📋 Added task **#{t['id']}** to {bot.title(p)}.", ephemeral=True)

    @tree.command(name="tasks", description="All tasks on the board")
    async def tasks_(i: discord.Interaction):
        if not await allowed(i):
            return
        ts = sorted(bot.tasks.values(), key=lambda t: (t["status"] == "done", int(t["id"])))
        if not ts:
            await i.response.send_message("The board is empty. Add a task with `/task`.", ephemeral=True)
            return
        icon = {"open": "⬜", "doing": "🔄", "done": "✅"}
        lines = [f"{icon.get(t['status'], '·')} **#{t['id']}** {ui.first_line(t['text'], 90)} · {bot.title(bot.by_key[t['project']])}"
                 for t in ts[:40]]
        await i.response.send_message(embed=discord.Embed(title="📋 Tasks", color=ui.PURPLE, description=ui.lines_capped(lines)),
                                      ephemeral=True)

    project = app_commands.Group(name="project", description="Add or remove projects")

    @project.command(name="new", description="Add a project: channels, status, commits, deploy and workshop")
    async def project_new(i: discord.Interaction):
        if not await allowed(i, owner=True):
            return
        await bot.project_form(i)

    @project.command(name="remove", description="Stop tracking a project you added (channels are kept and archived)")
    @app_commands.describe(project="Which project")
    @app_commands.choices(project=[c for c in choices if bot.by_key[c.value].get("added")] or choices)
    async def project_remove(i: discord.Interaction, project: app_commands.Choice[str]):
        if not await allowed(i, owner=True):
            return
        await i.response.defer(ephemeral=True, thinking=True)
        ok = await bot.remove_project(project.value)
        await i.followup.send(f"🗄 {project.name} is no longer tracked, its channels are archived." if ok else
                              "Only projects added from Discord can be removed here.", ephemeral=True)
    tree.add_command(project)

    @tree.command(name="usage", description="What the Claude workers used")
    async def usage(i: discord.Interaction):
        if not await allowed(i):
            return
        await i.response.send_message(embed=discord.Embed(title="🪙 Claude usage", color=ui.ORANGE, description=bot.usage_text()),
                                      ephemeral=True)

    @tree.command(name="backuptest", description="Restore the newest backup into a throwaway database and check it")
    @app_commands.describe(project="Which project")
    @app_commands.choices(project=all_choices)
    async def backuptest(i: discord.Interaction, project: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i, owner=True):
            return
        p = pick(project)
        if not (p.get("preview") or {}).get("backups_host"):
            await i.response.send_message(f"No backups configured for {bot.title(p)}.", ephemeral=True)
            return
        await i.response.defer(ephemeral=True, thinking=True)
        res = await bot.backup_test(p, i.user)
        await i.followup.send("✅ The restore works, details in 📰 feed." if res and res["ok"] else "❌ The restore failed, details in 🚨 alerts.",
                              ephemeral=True)

    @tree.command(name="errors", description="Errors Forge found in the logs")
    async def errors(i: discord.Interaction):
        if not await allowed(i):
            return
        es = sorted(bot.errors.values(), key=lambda e: e["last"], reverse=True)[:15]
        if not es:
            await i.response.send_message("🟢 No errors seen in the logs so far.", ephemeral=True)
            return
        lines = [f"{'🔕' if e.get('muted') else '🐞'} **{ui.first_line(e['title'], 70)}** · {e['container']} · {e['count']}× · "
                 f"last {ui.ts(e['last'])}" for e in es]
        await i.response.send_message(embed=discord.Embed(title="🐞 Errors", color=ui.RED, description=ui.lines_capped(lines)), ephemeral=True)

    @tree.command(name="preview", description="Preview status, or stop the running preview")
    @app_commands.describe(stop="Stop the running preview")
    async def preview(i: discord.Interaction, stop: bool = False):
        if not await allowed(i, owner=True):
            return
        pv = bot.preview
        if not pv:
            await i.response.send_message("No preview is running. Jobs with a pull request get one automatically.", ephemeral=True)
            return
        if stop:
            await i.response.defer(ephemeral=True)
            await bot.stop_preview(f"Stopped by {i.user.display_name}.")
            await i.followup.send("⏹️ Preview stopped.", ephemeral=True)
            return
        v = bot.links_view()
        await i.response.send_message(f"👀 Preview of job **#{pv['job']}** · <#{pv['thread']}> · until {ui.ts(pv['until'])}",
                                      view=v, ephemeral=True)

    # ------------------------------------------------------------ Forge 5
    @tree.command(name="budget", description="Monthly token limit for the Claude workers (0 = no limit)")
    @app_commands.describe(million_tokens="Million tokens per month, e.g. 20")
    async def budget(i: discord.Interaction, million_tokens: Optional[float] = None):
        if not await allowed(i, owner=True):
            return
        if million_tokens is not None:
            bot.budget["mtok"] = max(0.0, million_tokens)
            bot.budget.pop("usd", None)
            bot.state.save()
        await i.response.send_message(f"🪙 {bot.budget_text()}\n-# At 80 % you get a warning. At 100 % routines pause and new jobs ask first.",
                                      ephemeral=True)

    @tree.command(name="quiet", description="Quiet hours: no pings at night except outages")
    @app_commands.describe(on="Quiet hours on or off", start="From (hour, 0-23)", end="Until (hour, 0-23)")
    async def quiet(i: discord.Interaction, on: Optional[bool] = None, start: Optional[app_commands.Range[int, 0, 23]] = None,
                    end: Optional[app_commands.Range[int, 0, 23]] = None):
        if not await allowed(i, owner=True):
            return
        q = bot.quiet
        if on is not None:
            q["on"] = on
        if start is not None:
            q["from"] = start
        if end is not None:
            q["to"] = end
        bot.state.save()
        await i.response.send_message(f"🌙 Quiet hours {'on' if q['on'] else 'off'}: {q['from']:02d}:00–{q['to']:02d}:00 (Berlin). "
                                      "Outages, stuck deploys and restart loops still ping you." + (" Quiet right now." if bot.quiet_now() else ""),
                                      ephemeral=True)

    @tree.command(name="remember", description="A note every future worker on this project gets")
    @app_commands.describe(note="e.g. 'Buttons always use the orange accent' or 'Never touch the raid helper sync'", project="Which project")
    @app_commands.choices(project=choices)
    async def remember(i: discord.Interaction, note: str, project: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i, owner=True):
            return
        p = pick(project)
        item = bot.add_memory(p["key"], note)
        await i.response.send_message(f"📌 Noted for {bot.title(p)} as #{item['id']}. `/memory` shows all notes.", ephemeral=True)

    @tree.command(name="memory", description="Notes the workers get for a project, or remove one")
    @app_commands.describe(project="Which project", remove="Number of the note to remove")
    @app_commands.choices(project=choices)
    async def memory(i: discord.Interaction, project: Optional[app_commands.Choice[str]] = None, remove: Optional[int] = None):
        if not await allowed(i, owner=True):
            return
        p = pick(project)
        mem = bot.memory(p["key"])
        if remove is not None:
            before = len(mem)
            mem[:] = [m for m in mem if m["id"] != remove]
            bot.state.save()
            if len(mem) == before:
                await i.response.send_message(f"There is no note #{remove}.", ephemeral=True)
                return
        lines = [f"**#{m['id']}** {m['text']}" for m in mem]
        await i.response.send_message(embed=discord.Embed(title=f"📌 Notes for {bot.title(p)}", color=ui.ORANGE,
                                                          description=ui.lines_capped(lines) if lines else
                                                          "No notes yet. Add one with `/remember` or `!remember` in a job thread."),
                                      ephemeral=True)

    @tree.command(name="server", description="Server: OS updates, reboot, certificates, domains, storage")
    async def server(i: discord.Interaction):
        if not await allowed(i):
            return
        await i.response.defer(ephemeral=True, thinking=True)
        await bot.check_expiry()
        info = await bot.host_info()
        e = bot.host_embed(info) if info else discord.Embed(title="🖥️ Server", color=ui.GREY, description="The deployer did not answer.")
        exp = bot.expiry_lines()
        if exp:
            e.add_field(name="Certificates, domains, storage", value="\n".join(exp)[:1024], inline=False)
        await i.followup.send(embed=e, ephemeral=True)

    @tree.command(name="rebuild", description="Rebuild all of Forge, the deployer included (after changes to the deployer)")
    async def rebuild(i: discord.Interaction):
        if not await allowed(i, owner=True):
            return
        await i.response.send_message(
            "Rebuild **all of Forge**, the deployer included? Forge is offline for a minute or two and reports the result in 🧾 audit. "
            "For normal updates the 🚀 Deploy button of Forge is enough.", ephemeral=True,
            view=panels.confirm("Rebuild Forge completely", "forge:rebuildgo", "🔁", style=discord.ButtonStyle.primary))

    @tree.command(name="tidy", description="Archive the busy channels into log files and clear them now")
    async def tidy(i: discord.Interaction):
        if not await allowed(i, owner=True):
            return
        await i.response.defer(ephemeral=True, thinking=True)
        counts = await bot.tidy(cutoff=time.time(), by=i.user)
        jobs = await bot.tidy_jobs()
        parts = [", ".join(f"{k} ({n})" for k, n in counts.items())] if counts else []
        parts += [f"{n} job {'thread' if n == 1 else 'threads'} {what}" for what, n in jobs.items() if n]
        await i.followup.send("🗂️ " + (" · ".join(parts) if parts else "Nothing to clear."), ephemeral=True)

    @tree.command(name="offsite", description="Copy the backups to the offsite storage now")
    @app_commands.describe(project="Which project (default: all with backups)")
    @app_commands.choices(project=all_choices)
    async def offsite(i: discord.Interaction, project: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i, owner=True):
            return
        await i.response.defer(ephemeral=True, thinking=True)
        ps = [bot.by_key[project.value]] if project else [p for p in bot.projects
                                                          if (p.get("preview") or {}).get("backups_host") or p.get("backups_host")]
        lines = []
        for p in ps:
            res = await bot.offsite_backup(p, i.user)
            lines.append(f"{p.get('emoji', '◆')} {bot.title(p)}: " + ("not configured (RESTIC_* in .env)" if res is None else
                                                                     ("✅ copied" if res["ok"] else "❌ failed, see #alerts")))
        await i.followup.send("☁️ " + ("\n".join(lines) or "No project has backups configured."), ephemeral=True)

    @tree.command(name="snapshot", description="Save the database now (as before a deploy)")
    @app_commands.describe(project="Which project")
    @app_commands.choices(project=all_choices)
    async def snapshot(i: discord.Interaction, project: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i, owner=True):
            return
        p = pick(project)
        if not p.get("db"):
            await i.response.send_message(f"No database configured for {bot.title(p)}.", ephemeral=True)
            return
        await i.response.defer(ephemeral=True, thinking=True)
        ok, name, out = await bot.snapshot(p, "manual")
        await bot.audit(f"🗄️ {i.user.display_name} took a snapshot of {bot.title(p)}: `{name}`" if ok else
                        f"❌ snapshot of {bot.title(p)} failed")
        await i.followup.send(f"🗄️ Saved `{name}`." if ok else "❌ Failed:\n" + ui.code(out[-8:], 1500), ephemeral=True)

    @tree.command(name="snapshots", description="Database snapshots, with a button to restore one")
    @app_commands.describe(project="Which project")
    @app_commands.choices(project=all_choices)
    async def snapshots(i: discord.Interaction, project: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i, owner=True):
            return
        p = pick(project)
        await i.response.defer(ephemeral=True, thinking=True)
        snaps = await bot.list_snapshots(p)
        if not snaps:
            await i.followup.send(f"No snapshots of {bot.title(p)} yet. They are taken before every deploy.", ephemeral=True)
            return
        v = discord.ui.View(timeout=600)
        for d in snaps[:5]:
            v.add_item(discord.ui.Button(label=f"Restore {datetime.fromtimestamp(d['at'], TZ).strftime('%d.%m. %H:%M')}", emoji="🗄️",
                                         custom_id=f"forge:restoredb:{p['key']}:{d['file']}"))
        lines = [f"`{d['file']}` · {d['size'] / 1e6:.1f} MB · {ui.ts(d['at'])}" for d in snaps[:12]]
        await i.followup.send(embed=discord.Embed(title=f"🗄️ Snapshots of {bot.title(p)}", color=ui.BLUE, description=ui.lines_capped(lines)),
                              view=v, ephemeral=True)

    @tree.command(name="slowqueries", description="The slowest database queries, with a button to let a worker optimize them")
    @app_commands.describe(project="Which project")
    @app_commands.choices(project=all_choices)
    async def slowqueries(i: discord.Interaction, project: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i):
            return
        p = pick(project)
        await i.response.defer(ephemeral=True, thinking=True)
        e, job_text = await bot.slow_queries(p)
        if e is None:
            await i.followup.send(f"No database configured for {bot.title(p)}.", ephemeral=True)
            return
        v = discord.ui.View(timeout=600)
        if job_text:
            v.add_item(discord.ui.Button(label="Optimize with worker", emoji="🔧", style=discord.ButtonStyle.primary,
                                         custom_id=f"forge:slowfix:{p['key']}"))
        await i.followup.send(embed=e, view=v, ephemeral=True)

    @tree.command(name="visitors", description="Page views and visitors (from the access log, no cookies)")
    @app_commands.describe(project="Which project", days="How many days (default 7)")
    @app_commands.choices(project=all_choices)
    async def visitors(i: discord.Interaction, project: Optional[app_commands.Choice[str]] = None,
                       days: Optional[app_commands.Range[int, 1, 60]] = 7):
        if not await allowed(i):
            return
        p = pick(project)
        text = bot.visitors_text(p, days or 7)
        await i.response.send_message(embed=discord.Embed(title=f"👀 {bot.title(p)} visitors", color=ui.BLUE, description=text or (
            "No data yet. Visits are counted from the web server's access log." if p.get("access_log") else
            "This project has no access log connected.")), ephemeral=True)

    @tree.command(name="lighthouse", description="Google PageSpeed scores of a site (mobile)")
    @app_commands.describe(project="Which project")
    @app_commands.choices(project=all_choices)
    async def lighthouse(i: discord.Interaction, project: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i):
            return
        p = pick(project)
        if not p.get("site"):
            await i.response.send_message("This project has no website.", ephemeral=True)
            return
        await i.response.defer(ephemeral=True, thinking=True)
        res = await bot.lighthouse(p)
        await i.followup.send(embed=discord.Embed(title=f"⚡ {bot.title(p)} · Lighthouse", color=ui.BLUE, url=p["site"],
                                                  description=bot.lighthouse_text(p) if res else "PageSpeed did not answer, try again later."),
                              ephemeral=True)

    @tree.command(name="report", description="Monthly report image (this month so far, or the last one)")
    @app_commands.describe(last="The previous month instead of this one")
    async def report(i: discord.Interaction, last: bool = False):
        if not await allowed(i):
            return
        await i.response.defer(ephemeral=True, thinking=True)
        first = datetime.now(TZ).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if last:
            first = (first - timedelta(days=1)).replace(day=1)
        data = await bot.monthly_data(first)
        png = await asyncio.to_thread(charts.monthly, data)
        await i.followup.send(file=discord.File(io.BytesIO(png), "month.png"), ephemeral=True)

    @tree.command(name="help", description="Everything Forge can do")
    async def help_(i: discord.Interaction):
        if not await allowed(i):
            return
        e = discord.Embed(title="⚒️ Forge", color=ui.ORANGE, description=(
            "**HQ**\n#dashboard everything live · #control buttons for everything · #deploys every deploy live · "
            "#alerts incidents · #feed one line per event\n\n"
            "**Workshop** (Claude workers)\n"
            "`/job` build something: own branch, live in a thread, pull request with *Merge* / *Discard*, then *Deploy*\n"
            "`/ask` question about the code, changes nothing\n`/review` review a pull request\n"
            "Keep writing in the thread (or `/continue`): the same worker carries on\n\n"
            "**Task board**\n`/task` add a task · `/tasks` list all · in #board: *Open* → *Run as job*\n\n"
            "**Previews**\nEvery job with a pull request gets a private preview site with its own copy of the database · `/preview`\n\n"
            "**Routines**\n⏰ routines: jobs on a schedule (dependency updates, security review, your own)\n\n"
            "**Safety net**\n🐞 errors from the logs land in #alerts with *Fix with worker* · smoke check after every deploy · "
            "*Roll back* in #deploys · weekly backup test · `/errors` · `/backuptest`\n\n"
            "**Projects**\n`/project new` · `/project remove` · `/usage` what the workers used\n\n"
            "**From your phone**\nDM Forge text, a voice message or a screenshot: it asks which project and starts the job. "
            "In job threads: `!merge` `!drop` `!preview` `!next …` `!remember …` (`!help`)\n\n"
            "**Workers**\n⚡ *Quick* in #control: templates for common jobs · `/job screenshot:` · `/job after:` chains jobs · "
            "`/remember` `/memory` notes for every worker · `/budget` monthly limit · previews get screenshots and a self-check\n\n"
            "**More safety**\nDatabase snapshot before every deploy, *Restore data* in #deploys · `/snapshots` · restart-loop alarm · "
            "certificate, domain and storage warnings · `/server` OS updates · offsite backup · `/quiet` quiet hours\n\n"
            "**Overview**\n`/lighthouse` · `/visitors` · `/slowqueries` · `/report` · public status page · morning brief at 8:00\n\n"
            "**Info**\n`/status` · `/commits` · `/deploys` · `/jobs`\n\n"
            "**Actions** (owner)\n`/deploy` deploy now · `/logs` container logs and restart"))
        await i.response.send_message(embed=e, ephemeral=True)
