"""Forge slash commands."""
import time
from typing import Optional

import discord
from discord import app_commands

from . import panels, ui


def add_commands(bot):
    from .bot import commit_line      # only here: bot.py imports this module
    tree = bot.tree
    choices = [app_commands.Choice(name=bot.title(p), value=p["key"]) for p in bot.projects]
    deploy_choices = [c for c in choices if bot.by_key[c.value].get("deploy")] or choices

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
    @app_commands.choices(project=choices)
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
    @app_commands.choices(project=choices)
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
    @app_commands.choices(project=choices)
    async def logs(i: discord.Interaction, project: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i, owner=True):
            return
        await bot.show_logs(i, pick(project), None)

    async def submit(i: discord.Interaction, kind: str, project, text: str, pr: Optional[int] = None):
        if not await allowed(i, owner=True):
            return
        if (prob := bot.werkstatt.problem()):
            await i.response.send_message(f"The workshop is not set up yet: {prob}", ephemeral=True)
            return
        await bot.start_job(i, kind, pick(project), text, pr)

    @tree.command(name="job", description="Claude worker: build something (own branch, pull request at the end)")
    @app_commands.describe(task="What should be done?", project="Which project")
    @app_commands.choices(project=choices)
    async def job(i: discord.Interaction, task: str, project: Optional[app_commands.Choice[str]] = None):
        await submit(i, "job", project, task)

    @tree.command(name="ask", description="Claude worker: answer a question about the code (changes nothing)")
    @app_commands.describe(question="What do you want to know?", project="Which project")
    @app_commands.choices(project=choices)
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
        e.set_footer(text=f"{run} working · {queued} queued · cost so far ≈ ${sum(j.get('cost', 0) for j in bot.werkstatt.jobs.values()):.2f}")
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
        await i.response.send_message(embed=discord.Embed(title="💸 Claude usage", color=ui.ORANGE, description=bot.usage_text()),
                                      ephemeral=True)

    @tree.command(name="backuptest", description="Restore the newest backup into a throwaway database and check it")
    @app_commands.describe(project="Which project")
    @app_commands.choices(project=choices)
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
        p = bot.by_key.get(pv["key"])
        v = discord.ui.View()
        for label, url in bot.preview_links(p, pv["token"]):
            v.add_item(discord.ui.Button(label=label, url=url, emoji="👀"))
        await i.response.send_message(f"👀 Preview of job **#{pv['job']}** · <#{pv['thread']}> · until {ui.ts(pv['until'])}",
                                      view=v, ephemeral=True)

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
            "**Info**\n`/status` · `/commits` · `/deploys` · `/jobs`\n\n"
            "**Actions** (owner)\n`/deploy` deploy now · `/logs` container logs and restart"))
        await i.response.send_message(embed=e, ephemeral=True)
