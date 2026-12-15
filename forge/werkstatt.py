"""Werkstatt: Claude-Arbeiter, die Aufträge aus Discord abarbeiten.

Ein Auftrag bekommt einen Thread. Claude Code arbeitet in einem eigenen Git-Worktree auf einem eigenen Zweig, der
Thread zeigt live, was passiert. Am Ende: Zweig pushen, Pull Request öffnen, Buttons zum Mergen oder Verwerfen.
Schreibt der Owner im Thread weiter, macht derselbe Arbeiter mit demselben Gesprächsverlauf weiter.
Immer nur ein Arbeiter gleichzeitig: der Server hat nur 2 Kerne und juiced läuft mit."""
import asyncio
import base64
import json
import logging
import os
import re
import shutil
import signal
import time
from typing import Dict, List, Optional, Tuple

import discord

from . import ui

log = logging.getLogger("forge.werkstatt")

WORK = os.environ.get("WORK_DIR", "/work")
MAX_RUNTIME = int(os.environ.get("WORKER_MAX_MIN", "60")) * 60
KINDS = {"auftrag": ("🛠️", "Auftrag"), "frage": ("💬", "Frage"), "review": ("🔍", "Review")}
SECRET_ENV = ("DISCORD_TOKEN", "GITHUB_TOKEN", "DEPLOY_SECRET")
BASE_RULES = """Du arbeitest als Forge-Arbeiter auf einem Server, ohne Rückfragen: niemand kann dir während der Arbeit antworten.
Entscheide selbst sinnvoll und nenne Annahmen am Ende. Antworte auf Deutsch, kurz und klar.
Arbeite nur in diesem Repository (aktuelles Verzeichnis). Kein git push, keine Pull Requests: das macht Forge danach.
Commit-Nachrichten auf Deutsch, ohne Hinweise auf KI, Claude oder Co-Authored-By.
Am Ende: kurze Zusammenfassung, was du geändert hast und wie es geprüft wurde (oder was offen ist)."""
KIND_RULES = {
    "auftrag": "Setze den Auftrag um. Prüfe deine Änderung (Tests, Build) soweit möglich. Committe am Ende alles mit einer passenden Nachricht.",
    "frage": "Beantworte die Frage anhand des Codes. Ändere nichts und committe nichts.",
    "review": "Prüfe die Änderungen dieses Pull Requests (git diff origin/{base}...HEAD) auf Fehler, Sicherheitsprobleme und Unklarheiten. "
              "Ändere nichts. Liste die Befunde nach Schwere, jeweils mit Datei:Zeile und einem Satz, warum es ein Problem ist.",
}


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:32].strip("-") or "auftrag"


def step_text(name: str, inp: dict, root: str) -> str:
    def rel(p):
        p = str(p or "")
        return p[len(root):].lstrip("/\\") if root and p.startswith(root) else p
    if name == "Read":
        return f"📖 {rel(inp.get('file_path'))}"
    if name in ("Edit", "MultiEdit"):
        return f"✏️ {rel(inp.get('file_path'))}"
    if name == "Write":
        return f"📝 {rel(inp.get('file_path'))}"
    if name == "Bash":
        cmd = " ".join(str(inp.get("command", "")).split())
        return f"▶️ `{cmd[:80].replace('`', 'ˋ')}`"
    if name in ("Grep", "Glob"):
        return f"🔎 {str(inp.get('pattern', ''))[:60]}"
    if name == "TodoWrite":
        todos = inp.get("todos") or []
        done = sum(t.get("status") == "completed" for t in todos)
        return f"🗒️ Plan: {done}/{len(todos)} erledigt"
    if name in ("WebFetch", "WebSearch"):
        return f"🌐 {str(inp.get('url') or inp.get('query') or '')[:60]}"
    if name in ("Task", "Agent"):
        return f"🤖 {str(inp.get('description', 'Unteragent'))[:60]}"
    return f"⚙️ {name}"


class Run:
    """Was ein laufender Arbeiter gerade tut (für die Live-Nachricht)."""

    def __init__(self):
        self.steps: List[str] = []
        self.text = ""
        self.todos: List[dict] = []
        self.session: Optional[str] = None
        self.result: Optional[dict] = None
        self.started = time.time()

    def feed(self, ev: dict, root: str):
        t = ev.get("type")
        if t == "system" and ev.get("session_id"):
            self.session = ev["session_id"]
        elif t == "assistant":
            for part in (ev.get("message") or {}).get("content") or []:
                if part.get("type") == "text" and part.get("text", "").strip():
                    self.text = part["text"].strip()
                elif part.get("type") == "tool_use":
                    inp = part.get("input") or {}
                    if part.get("name") == "TodoWrite":
                        self.todos = inp.get("todos") or []
                    self.steps.append(step_text(part.get("name", ""), inp, root))
        elif t == "result":
            self.result = ev
            self.session = ev.get("session_id") or self.session


def git_env(token: str) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {basic}")
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


async def sh(*cmd: str, cwd: Optional[str] = None, env: Optional[dict] = None, timeout: int = 600) -> Tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=cwd, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, "Zeitüberschreitung"
    return proc.returncode, out.decode("utf-8", "replace")


class Werkstatt:
    def __init__(self, bot):
        self.bot = bot
        self.queue: asyncio.Queue = asyncio.Queue()
        self.current: Optional[str] = None
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.task: Optional[asyncio.Task] = None
        self.token = os.environ.get("GITHUB_TOKEN", "").strip()
        self.claude_cmd: List[str] = ["claude"]
        self.git_base = os.environ.get("GIT_BASE_URL", "https://github.com")

    # ------------------------------------------------------------ Zustand
    @property
    def jobs(self) -> Dict[str, dict]:
        return self.bot.state.data.setdefault("jobs", {})

    def problem(self) -> Optional[str]:
        if not shutil.which(self.claude_cmd[0]):
            return "Claude Code ist im Container nicht installiert."
        if not (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY")):
            return "Es ist kein Claude-Zugang eingetragen (CLAUDE_CODE_OAUTH_TOKEN in .env)."
        return None

    def by_thread(self, thread_id: int) -> Optional[dict]:
        return next((j for j in self.jobs.values() if j.get("thread") == thread_id), None)

    def counts(self) -> Tuple[int, int]:
        running = sum(j["status"] == "running" for j in self.jobs.values())
        queued = sum(j["status"] == "queued" for j in self.jobs.values())
        return running, queued

    def start(self):
        self.ensure_settings()
        for j in self.jobs.values():          # nach einem Neustart: Laufendes gilt als abgebrochen, Wartendes kommt wieder dran
            if j["status"] == "running":
                j["status"] = "failed"
                j["error"] = "Forge wurde neu gestartet"
        for jid in sorted((k for k, j in self.jobs.items() if j["status"] == "queued"), key=int):
            self.queue.put_nowait(jid)
        self.task = asyncio.create_task(self.worker())

    @staticmethod
    def ensure_settings():
        """Claude Code: keine Co-Authored-By-Zeilen, keine Telemetrie."""
        path = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            data = {}
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            data.update(includeCoAuthoredBy=False)
            data.setdefault("env", {}).update(DISABLE_TELEMETRY="1", DISABLE_AUTOUPDATER="1")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
        except (OSError, ValueError) as e:
            log.warning("Claude-Einstellungen: %s", e)

    # ------------------------------------------------------------ Aufträge annehmen
    async def submit(self, kind: str, project: dict, prompt: str, user: discord.abc.User, pr: Optional[int] = None) -> dict:
        jid = str(int(self.bot.state.get("job_seq", 0)) + 1)
        self.bot.state.set("job_seq", int(jid))
        emoji, label = KINDS[kind]
        title = f"{emoji} #{jid} · {ui.first_line(prompt if kind != 'review' else f'Review PR #{pr}', 80)}"
        ch = self.bot.chan_named("WERKSTATT", "auftraege")
        e = discord.Embed(title=title, color=ui.ORANGE, description=prompt[:3000])
        e.add_field(name="Projekt", value=project["name"]).add_field(name="Art", value=label)
        e.set_footer(text=f"von {user.display_name}")
        starter = await ch.send(embed=e)
        thread = await starter.create_thread(name=title[:95], auto_archive_duration=10080)
        job = {"id": jid, "kind": kind, "project": project["key"], "prompt": prompt, "thread": thread.id, "starter": starter.id,
               "status": "queued", "by": user.id, "created": time.time(), "runs": 0, "cost": 0.0, "pr": None, "review_of": pr,
               "next": prompt}
        self.jobs[jid] = job
        self.bot.state.save()
        await thread.add_user(user)
        await self.post_waiting(job, thread)
        self.queue.put_nowait(jid)
        return job

    async def follow(self, job: dict, text: str, thread: discord.Thread):
        if job["status"] in ("queued", "running"):
            job.setdefault("later", []).append(text)
            await thread.send("📥 Notiert, kommt dran, sobald der aktuelle Durchgang fertig ist.")
            return
        if job["status"] in ("merged", "dropped"):
            await thread.send("Dieser Auftrag ist abgeschlossen. Für Neues bitte `/auftrag`.")
            return
        job["next"], job["status"] = text, "queued"
        self.bot.state.save()
        await self.post_waiting(job, thread)
        self.queue.put_nowait(job["id"])

    async def post_waiting(self, job: dict, thread: discord.Thread):
        ahead = self.queue.qsize() + (1 if self.current else 0)
        msg = await thread.send(embed=discord.Embed(color=ui.GREY, title="⏳ Wartet",
                                                    description="Kommt gleich dran." if not ahead else f"{ui.plural(ahead, 'Auftrag', 'Aufträge')} vor dir."))
        job["live"] = msg.id

    async def stop(self, job: dict) -> bool:
        if job["status"] == "queued":
            job["status"] = "stopped"
            return True
        if job["status"] == "running" and self.current == job["id"] and self.proc:
            job["stop"] = True
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except (ProcessLookupError, AttributeError, PermissionError):
                self.proc.terminate()
            return True
        return False

    # ------------------------------------------------------------ Abarbeiten
    async def worker(self):
        while True:
            jid = await self.queue.get()
            job = self.jobs.get(jid)
            if not job or job["status"] != "queued":
                continue
            self.current = jid
            try:
                await self.execute(job)
            except Exception as e:
                log.exception("Auftrag %s", jid)
                job["status"], job["error"] = "failed", f"{type(e).__name__}: {e}"
                await self.say(job, embed=discord.Embed(color=ui.RED, title=f"❌ #{jid} abgebrochen", description=job["error"][:1500]))
            finally:
                self.current, self.proc = None, None
                job.pop("stop", None)
                self.bot.state.save()
                if job.get("later") and job["status"] in ("done", "failed", "stopped", "answered"):
                    text = "\n\n".join(job.pop("later"))
                    thread = await self.thread(job)
                    if thread:
                        await self.follow(job, text, thread)

    async def thread(self, job: dict) -> Optional[discord.Thread]:
        ch = self.bot.get_channel(job["thread"])
        if ch is None:
            try:
                ch = await self.bot.fetch_channel(job["thread"])
            except discord.HTTPException:
                return None
        if isinstance(ch, discord.Thread) and ch.archived:
            try:
                await ch.edit(archived=False)
            except discord.HTTPException:
                pass
        return ch

    async def say(self, job: dict, content: Optional[str] = None, embed: Optional[discord.Embed] = None, view=None, ping: bool = False):
        t = await self.thread(job)
        if t is None:
            return None
        kw = {"content": content, "embed": embed}
        if view is not None:
            kw["view"] = view
        if ping:
            kw["content"] = f"<@{job['by']}> " + (content or "")
            kw["allowed_mentions"] = discord.AllowedMentions(users=True)
        return await t.send(**kw)

    async def prepare(self, job: dict, project: dict) -> str:
        env = git_env(self.token)
        base = os.path.join(WORK, "repos", project["key"])
        os.makedirs(os.path.dirname(base), exist_ok=True)
        if not os.path.isdir(os.path.join(base, ".git")):
            code, out = await sh("git", "clone", "--quiet", f"{self.git_base}/{project['repo']}.git", base, env=env, timeout=900)
            if code:
                raise RuntimeError(f"Klonen ging nicht: {out[-400:]}")
        await sh("git", "config", "user.name", os.environ.get("GIT_NAME", "k3nzxo"), cwd=base)
        await sh("git", "config", "user.email", os.environ.get("GIT_EMAIL", "k3nzxo@users.noreply.github.com"), cwd=base)
        code, out = await sh("git", "fetch", "--quiet", "--prune", "origin", cwd=base, env=env)
        if code:
            raise RuntimeError(f"git fetch ging nicht: {out[-400:]}")
        wt = os.path.join(WORK, "jobs", job["id"])
        if os.path.isdir(wt):
            return wt
        branch_base = project.get("branch", "main")
        if job["kind"] == "review":
            code, out = await sh("git", "fetch", "--quiet", "origin", f"pull/{job['review_of']}/head", cwd=base, env=env)
            if code:
                raise RuntimeError(f"PR #{job['review_of']} nicht gefunden: {out[-300:]}")
            code, out = await sh("git", "worktree", "add", "--detach", wt, "FETCH_HEAD", cwd=base)
        else:
            job["branch"] = f"forge/{job['id']}-{slug(job['prompt'])}"
            code, out = await sh("git", "worktree", "add", "-b", job["branch"], wt, f"origin/{branch_base}", cwd=base)
        if code:
            raise RuntimeError(f"Arbeitskopie ging nicht: {out[-400:]}")
        return wt

    def command(self, job: dict, project: dict) -> List[str]:
        rules = "\n\n".join(x for x in (BASE_RULES, project.get("rules", ""),
                                        KIND_RULES[job["kind"]].format(base=project.get("branch", "main"))) if x)
        cmd = [*self.claude_cmd, "-p", job["next"], "--output-format", "stream-json", "--verbose",
               "--permission-mode", "bypassPermissions", "--append-system-prompt", rules]
        if job["kind"] != "auftrag":
            cmd += ["--disallowedTools", "Edit", "Write", "NotebookEdit"]
        if job.get("session"):
            cmd += ["--resume", job["session"]]
        if os.environ.get("CLAUDE_MODEL"):
            cmd += ["--model", os.environ["CLAUDE_MODEL"]]
        return cmd

    def live_embed(self, job: dict, run: Run, project: dict, final: Optional[str] = None) -> discord.Embed:
        emoji = KINDS[job["kind"]][0]
        e = discord.Embed(color=ui.BLUE if not final else (ui.GREEN if final == "ok" else ui.RED))
        e.title = {None: f"{emoji} #{job['id']} arbeitet …", "ok": f"✅ #{job['id']} fertig", "stop": f"⏹️ #{job['id']} gestoppt",
                   "fail": f"❌ #{job['id']} fehlgeschlagen"}[final]
        parts = []
        if run.todos:
            marks = {"completed": "✅", "in_progress": "🔄", "pending": "⬜"}
            parts.append("\n".join(f"{marks.get(t.get('status'), '⬜')} {ui.first_line(t.get('content') or t.get('activeForm'), 70)}" for t in run.todos[:10]))
        if run.text and not final:
            parts.append(f"> {ui.first_line(run.text, 300)}")
        if run.steps:
            parts.append("\n".join(run.steps[-8:]))
        e.description = "\n\n".join(parts)[:4000] or "Startet …"
        e.set_footer(text=f"{project['name']} · {ui.dur(time.time() - run.started)} · {ui.plural(len(run.steps), 'Schritt', 'Schritte')}")
        return e

    async def execute(self, job: dict):
        project = self.bot.by_key[job["project"]]
        if (p := self.problem()):
            job["status"], job["error"] = "failed", p
            await self.say(job, embed=discord.Embed(color=ui.RED, title="❌ Werkstatt nicht eingerichtet", description=p))
            return
        job["status"], job["runs"] = "running", job.get("runs", 0) + 1
        thread = await self.thread(job)
        live = None
        if thread and job.get("live"):
            try:
                live = await thread.fetch_message(job["live"])
            except discord.HTTPException:
                live = None
        run = Run()
        stop_view = WorkView(job["id"], running=True)
        if live is None:
            live = await self.say(job, embed=self.live_embed(job, run, project), view=stop_view)
        else:
            await live.edit(embed=self.live_embed(job, run, project), view=stop_view)
        wt = await self.prepare(job, project)
        env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
        env["CI"] = "1"
        self.proc = await asyncio.create_subprocess_exec(*self.command(job, project), cwd=wt, env=env, limit=32 * 1024 * 1024,
                                                         stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                         start_new_session=True)
        last_edit, err_tail = 0.0, []

        async def read_err():
            async for line in self.proc.stderr:
                err_tail.append(line.decode("utf-8", "replace").rstrip())
                del err_tail[:-20]
        err_task = asyncio.create_task(read_err())
        try:
            async with asyncio.timeout(MAX_RUNTIME):
                async for line in self.proc.stdout:
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    run.feed(ev, wt)
                    if run.session:
                        job["session"] = run.session
                    if time.time() - last_edit > 3 and live:
                        last_edit = time.time()
                        try:
                            await live.edit(embed=self.live_embed(job, run, project))
                        except discord.HTTPException:
                            pass
                await self.proc.wait()
        except TimeoutError:
            job["stop"] = True
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except Exception:
                self.proc.kill()
            await self.proc.wait()
            err_tail.append(f"nach {MAX_RUNTIME // 60} Minuten abgebrochen")
        await asyncio.wait([err_task], timeout=2)
        res = run.result or {}
        job["cost"] = round(job.get("cost", 0) + float(res.get("total_cost_usd") or 0), 4)
        job["turns"] = job.get("turns", 0) + int(res.get("num_turns") or 0)
        stopped = bool(job.get("stop"))
        failed = not stopped and (self.proc.returncode != 0 or res.get("is_error") or not res)
        if live:
            await live.edit(embed=self.live_embed(job, run, project, "stop" if stopped else ("fail" if failed else "ok")), view=None)
        if stopped or failed:
            job["status"] = "stopped" if stopped else "failed"
            detail = "\n".join(err_tail[-8:]) or str(res.get("result") or "")[:800]
            await self.say(job, embed=discord.Embed(color=ui.RED, title="⏹️ Gestoppt" if stopped else "❌ Fehlgeschlagen",
                                                    description=f"```\n{detail[:1800]}\n```" if detail else None,
                                                    ).set_footer(text="Im Thread weiterschreiben, um es nochmal zu versuchen"), ping=not stopped)
            return
        answer = str(res.get("result") or run.text or "").strip()
        if job["kind"] == "auftrag":
            await self.deliver(job, project, wt, answer, run)
        else:
            job["status"] = "answered"
            await self.post_answer(job, answer, run)

    async def post_answer(self, job: dict, answer: str, run: Run, extra: Optional[discord.Embed] = None, view=None):
        chunks = [answer[i:i + 3900] for i in range(0, len(answer), 3900)] or ["(keine Antwort)"]
        for n, chunk in enumerate(chunks[:4]):
            e = discord.Embed(color=ui.GREEN, description=chunk)
            if n == 0:
                e.title = "Ergebnis"
            if n == len(chunks[:4]) - 1:
                e.set_footer(text=f"{ui.dur(time.time() - run.started)} · {ui.plural(len(run.steps), 'Schritt', 'Schritte')}"
                                  f" · ca. {job.get('cost', 0):.2f} $ bisher")
            last = n == len(chunks[:4]) - 1
            await self.say(job, embed=e, view=view if last and not extra else None, ping=n == 0)
        if extra:
            await self.say(job, embed=extra, view=view)

    async def deliver(self, job: dict, project: dict, wt: str, answer: str, run: Run):
        env, base = git_env(self.token), project.get("branch", "main")
        code, out = await sh("git", "status", "--porcelain", cwd=wt)
        if out.strip():                        # nicht committet? dann übernimmt Forge das
            await sh("git", "add", "-A", cwd=wt)
            await sh("git", "commit", "-q", "-m", ui.first_line(job["prompt"], 70), cwd=wt)
        code, out = await sh("git", "rev-list", "--count", f"origin/{base}..HEAD", cwd=wt)
        ahead = int(out.strip() or 0) if code == 0 else 0
        if not ahead:
            job["status"] = "answered"
            await self.post_answer(job, answer, run)
            return
        # KI-Hinweise aus den Commit-Nachrichten entfernen (falls doch welche drin sind)
        code, msgs = await sh("git", "log", "--format=%B", f"origin/{base}..HEAD", cwd=wt)
        if re.search(r"co-authored-by:.*(claude|anthropic)|generated with \[?claude", msgs, re.I):
            await sh("git", "filter-branch", "-f", "--msg-filter",
                     r"sed -E '/[Cc]o-[Aa]uthored-[Bb]y:.*([Cc]laude|[Aa]nthropic)/d; /[Gg]enerated with \[?[Cc]laude/d'",
                     f"origin/{base}..HEAD", cwd=wt, env={**env, "FILTER_BRANCH_SQUELCH_WARNING": "1"})
        code, out = await sh("git", "push", "--quiet", "--force-with-lease", "origin", f"HEAD:refs/heads/{job['branch']}", cwd=wt, env=env)
        if code:
            raise RuntimeError(f"Push ging nicht: {out[-500:]}")
        code, stat = await sh("git", "diff", "--shortstat", f"origin/{base}...HEAD", cwd=wt)
        code, log_ = await sh("git", "log", "--format=%h %s", f"origin/{base}..HEAD", cwd=wt)
        repo = project["repo"]
        pr = await self.bot.gh.find_pr(repo, job["branch"])
        body = f"{answer[:60000]}\n\n---\nForge-Auftrag #{job['id']}: {job['prompt'][:2000]}"
        if pr is None:
            title = ui.first_line(log_.splitlines()[-1].split(" ", 1)[1] if ahead == 1 and log_.strip() else job["prompt"], 120)
            pr = await self.bot.gh.open_pr(repo, job["branch"], base, title, body)
        else:
            pr = await self.bot.gh.update_pr(repo, pr["number"], body=body)
        job.update(status="done", pr=pr["number"], pr_url=pr["html_url"], pr_title=pr["title"])
        e = discord.Embed(color=ui.PURPLE, title=f"Pull Request #{pr['number']}: {ui.first_line(pr['title'], 200)}", url=pr["html_url"])
        e.description = ui.lines_capped([f"`{line[:7]}` {line[8:]}" for line in log_.strip().splitlines()], 1500)
        e.add_field(name="Änderungen", value=stat.strip() or "–", inline=False)
        e.set_footer(text="Mergen übernimmt die Änderung in den Hauptzweig. Weiterschreiben im Thread = weiter daran arbeiten.")
        await self.post_answer(job, answer, run, extra=e, view=WorkView(job["id"], pr_url=pr["html_url"],
                                                                         deploy=bool(project.get("deploy"))))

    # ------------------------------------------------------------ Buttons
    async def merge(self, job: dict) -> str:
        project = self.bot.by_key[job["project"]]
        res = await self.bot.gh.merge_pr(project["repo"], job["pr"], f"{job.get('pr_title') or job['prompt'][:70]} (#{job['pr']})")
        await self.bot.gh.delete_branch(project["repo"], job["branch"])
        job["status"] = "merged"
        await self.cleanup(job)
        return res.get("sha", "")

    async def drop(self, job: dict):
        project = self.bot.by_key[job["project"]]
        if job.get("pr"):
            await self.bot.gh.update_pr(project["repo"], job["pr"], state="closed")
        if job.get("branch"):
            await self.bot.gh.delete_branch(project["repo"], job["branch"])
        job["status"] = "dropped"
        await self.cleanup(job)

    async def cleanup(self, job: dict):
        base = os.path.join(WORK, "repos", job["project"])
        wt = os.path.join(WORK, "jobs", job["id"])
        if os.path.isdir(wt):
            await sh("git", "worktree", "remove", "--force", wt, cwd=base)
        if job.get("branch"):
            await sh("git", "branch", "-D", job["branch"], cwd=base)
        self.bot.state.save()


class WorkView(discord.ui.View):
    """Buttons unter Live-Nachricht und Ergebnis. custom_ids enthalten die Auftragsnummer: klappen auch nach Neustart."""

    def __init__(self, jid: str, running: bool = False, pr_url: Optional[str] = None, deploy: bool = False):
        super().__init__(timeout=None)
        if running:
            self.add_item(discord.ui.Button(label="Stoppen", emoji="⏹️", style=discord.ButtonStyle.secondary, custom_id=f"forge:stop:{jid}"))
        if pr_url:
            self.add_item(discord.ui.Button(label="Mergen", emoji="✅", style=discord.ButtonStyle.success, custom_id=f"forge:merge:{jid}"))
            self.add_item(discord.ui.Button(label="Verwerfen", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id=f"forge:drop:{jid}"))
            self.add_item(discord.ui.Button(label="PR ansehen", url=pr_url))
