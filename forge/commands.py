"""Slash-Befehle von Forge."""
import time
from typing import Optional

import discord
from discord import app_commands

from . import ui
from .werkstatt import KINDS

JOB_ICON = {"queued": "⏳", "running": "🔄", "done": "🟣", "answered": "✅", "merged": "✅", "dropped": "🗑️",
            "failed": "❌", "stopped": "⏹️"}


def add_commands(bot):
    from .bot import commit_line      # erst hier: bot.py importiert dieses Modul
    tree = bot.tree
    choices = [app_commands.Choice(name=p["name"], value=p["key"]) for p in bot.projects]
    deploy_choices = [c for c in choices if bot.by_key[c.value].get("deploy")] or choices

    def pick(choice: Optional[app_commands.Choice[str]]) -> dict:
        return bot.by_key[choice.value] if choice else bot.projects[0]

    async def allowed(i: discord.Interaction, owner: bool = False) -> bool:
        if not bot.ours(i.guild):
            await i.response.send_message("Forge ist nur auf kenzxo.dev aktiv.", ephemeral=True)
            return False
        if owner and not bot.is_owner(i.user):
            await i.response.send_message("Das darf nur der Owner.", ephemeral=True)
            return False
        return True

    @tree.command(name="status", description="Stand eines Projekts: Seite, Deploys, Container, Backup, GitHub")
    @app_commands.describe(projekt="Welches Projekt")
    @app_commands.choices(projekt=choices)
    async def status(i: discord.Interaction, projekt: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i):
            return
        p = pick(projekt)
        if p.get("health"):
            ok, ms, err = await bot.check_health(p)
            bot.last_health[p["key"]] = (ok, ms, err, time.time())
        e = bot.project_embed(p)
        e.set_image(url=None)
        await i.response.send_message(embed=e)

    @tree.command(name="commits", description="Die letzten Commits")
    @app_commands.describe(projekt="Welches Projekt", anzahl="Wie viele (1–20)")
    @app_commands.choices(projekt=choices)
    async def commits(i: discord.Interaction, projekt: Optional[app_commands.Choice[str]] = None,
                      anzahl: app_commands.Range[int, 1, 20] = 8):
        if not await allowed(i):
            return
        p = pick(projekt)
        await i.response.defer()
        try:
            cs = await bot.gh.commits(p["repo"], p.get("branch", "main"), anzahl)
        except Exception as ex:
            await i.followup.send(f"GitHub antwortet gerade nicht: {ex}")
            return
        lines = [f"{commit_line(p['repo'], c)} · {ui.author(c)} · "
                 f"{ui.ts(discord.utils.parse_time(c['commit']['committer']['date']).timestamp())}" for c in cs]
        await i.followup.send(embed=discord.Embed(title=f"{p['name']} · letzte {len(cs)} Commits", color=ui.ORANGE,
                                                  url=f"https://github.com/{p['repo']}/commits", description=ui.lines_capped(lines)))

    @tree.command(name="deploys", description="Die letzten Deploys")
    @app_commands.describe(projekt="Welches Projekt")
    @app_commands.choices(projekt=choices)
    async def deploys(i: discord.Interaction, projekt: Optional[app_commands.Choice[str]] = None):
        if not await allowed(i):
            return
        p = pick(projekt)
        hist = bot.state.project(p["key"]).get("deploys") or []
        if not hist:
            await i.response.send_message(f"Für {p['name']} hat Forge noch keinen Deploy gesehen.", ephemeral=True)
            return
        lines = [f"{'✅' if d.get('ok', True) else '⚠️'} {ui.commit_link(p['repo'], d['sha'])} {ui.first_line(d['msg'], 70)} · "
                 f"{ui.plural(d['n'], 'Commit', 'Commits')} · {ui.ts(d['at'])}" + (f" · {ui.dur(d['took'])}" if d.get("took") else "")
                 for d in hist[:12]]
        await i.response.send_message(embed=discord.Embed(title=f"{p['name']} · letzte Deploys", color=ui.GREEN,
                                                          description=ui.lines_capped(lines)))

    @tree.command(name="deploy", description="Projekt jetzt deployen (git pull und neu bauen)")
    @app_commands.describe(projekt="Welches Projekt")
    @app_commands.choices(projekt=deploy_choices)
    async def deploy(i: discord.Interaction, projekt: app_commands.Choice[str]):
        if not await allowed(i, owner=True):
            return
        await i.response.send_message(f"🔨 Deploy {bot.by_key[projekt.value]['name']} startet …", ephemeral=True)
        await bot.run_deploy(projekt.value, i.channel, i.user)

    async def submit(i: discord.Interaction, kind: str, projekt, text: str, pr: Optional[int] = None):
        if not await allowed(i, owner=True):
            return
        if (prob := bot.werkstatt.problem()):
            await i.response.send_message(f"Die Werkstatt ist noch nicht eingerichtet: {prob}", ephemeral=True)
            return
        await i.response.defer(ephemeral=True)
        job = await bot.werkstatt.submit(kind, pick(projekt), text, i.user, pr)
        await i.followup.send(f"{KINDS[kind][0]} Angenommen: <#{job['thread']}>", ephemeral=True)

    @tree.command(name="auftrag", description="Claude-Arbeiter: etwas umsetzen (eigener Zweig, am Ende Pull Request)")
    @app_commands.describe(beschreibung="Was soll gemacht werden?", projekt="Welches Projekt")
    @app_commands.choices(projekt=choices)
    async def auftrag(i: discord.Interaction, beschreibung: str, projekt: Optional[app_commands.Choice[str]] = None):
        await submit(i, "auftrag", projekt, beschreibung)

    @tree.command(name="frage", description="Claude-Arbeiter: Frage zum Code beantworten (ändert nichts)")
    @app_commands.describe(frage="Was willst du wissen?", projekt="Welches Projekt")
    @app_commands.choices(projekt=choices)
    async def frage(i: discord.Interaction, frage: str, projekt: Optional[app_commands.Choice[str]] = None):
        await submit(i, "frage", projekt, frage)

    @tree.command(name="review", description="Claude-Arbeiter: Pull Request prüfen")
    @app_commands.describe(pr="Nummer des Pull Requests", projekt="Welches Projekt", hinweis="Worauf besonders achten? (optional)")
    @app_commands.choices(projekt=choices)
    async def review(i: discord.Interaction, pr: int, projekt: Optional[app_commands.Choice[str]] = None, hinweis: str = ""):
        await submit(i, "review", projekt, f"Prüfe Pull Request #{pr}." + (f" Besonders: {hinweis}" if hinweis else ""), pr)

    @tree.command(name="werkstatt", description="Aufträge der Claude-Arbeiter")
    async def werkstatt(i: discord.Interaction):
        if not await allowed(i):
            return
        jobs = sorted(bot.werkstatt.jobs.values(), key=lambda j: int(j["id"]), reverse=True)[:15]
        if not jobs:
            await i.response.send_message("Noch keine Aufträge. Leg los mit `/auftrag`.", ephemeral=True)
            return
        lines = [f"{JOB_ICON.get(j['status'], '·')} **#{j['id']}** <#{j['thread']}> · {bot.by_key[j['project']]['name'].title()}"
                 + (f" · [PR #{j['pr']}]({j['pr_url']})" if j.get("pr") else "") + f" · {ui.ts(j['created'])}" for j in jobs]
        run, queued = bot.werkstatt.counts()
        e = discord.Embed(title="🛠️ Werkstatt", color=ui.ORANGE, description=ui.lines_capped(lines))
        e.set_footer(text=f"{run} läuft · {queued} wartet · Kosten bisher ca. {sum(j.get('cost', 0) for j in bot.werkstatt.jobs.values()):.2f} $")
        await i.response.send_message(embed=e, ephemeral=True)

    @tree.command(name="weiter", description="Im Auftrags-Thread: dem Arbeiter weitere Anweisungen geben")
    @app_commands.describe(text="Was soll er als Nächstes tun?")
    async def weiter(i: discord.Interaction, text: str):
        if not await allowed(i, owner=True):
            return
        job = bot.werkstatt.by_thread(i.channel_id) if isinstance(i.channel, discord.Thread) else None
        if job is None:
            await i.response.send_message("Das geht nur in einem Auftrags-Thread.", ephemeral=True)
            return
        await i.response.send_message(f"➡️ {text[:1800]}")
        await bot.werkstatt.follow(job, text, i.channel)

    @tree.command(name="hilfe", description="Was Forge alles kann")
    async def hilfe(i: discord.Interaction):
        if not await allowed(i):
            return
        e = discord.Embed(title="⚒️ Forge", color=ui.ORANGE, description=(
            "**Live**\n#dashboard: alles auf einen Blick · #deploys: jeder Deploy live · #alerts: Störungen\n\n"
            "**Werkstatt** (Claude-Arbeiter)\n"
            "`/auftrag` etwas umsetzen: eigener Zweig, live im Thread, am Ende PR mit *Mergen* / *Verwerfen*, danach *Deployen*\n"
            "`/frage` Frage zum Code, ändert nichts\n`/review` einen PR prüfen lassen\n"
            "Im Thread einfach weiterschreiben (oder `/weiter`): derselbe Arbeiter macht weiter\n\n"
            "**Infos**\n`/status` · `/commits` · `/deploys` · `/werkstatt`\n\n"
            "**Aktionen**\n`/deploy` Projekt jetzt deployen"))
        await i.response.send_message(embed=e, ephemeral=True)
