"""Workshop: Claude workers that take jobs from Discord.

Every job gets a thread. Claude Code works in its own git worktree on its own branch while the thread shows live
what is happening. At the end: push the branch, open a pull request, buttons to merge or discard. When the owner
keeps writing in the thread, the same worker continues with the same conversation.
Only one worker at a time: the server has 2 cores and juiced runs on it too."""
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

import aiohttp
import discord

from . import ui

log = logging.getLogger("forge.workshop")

WORK = os.environ.get("WORK_DIR", "/work")
MAX_RUNTIME = int(os.environ.get("WORKER_MAX_MIN", "60")) * 60
KINDS = {"job": ("🛠️", "Job"), "ask": ("💬", "Question"), "review": ("🔍", "Review")}
LEGACY_KINDS = {"auftrag": "job", "frage": "ask"}
SECRET_ENV = ("DISCORD_TOKEN", "GITHUB_TOKEN", "DEPLOY_SECRET")
BASE_RULES = """You are a Forge worker running on a server, unattended: nobody can answer questions while you work.
Make sensible decisions yourself and state your assumptions at the end. Reply in English, short and clear.
Only work inside this repository (current directory). Do not git push and do not open pull requests: Forge does that afterwards.
Never mention AI, Claude or Co-Authored-By in commit messages or code.
Finish with a short summary: what you changed and how you verified it (or what is still open)."""
KIND_RULES = {
    "job": "Implement the job. Verify your change (tests, build) where possible. Commit everything at the end with a fitting message.",
    "ask": "Answer the question based on the code. Do not change or commit anything.",
    "review": "Review the changes of this pull request (git diff origin/{base}...HEAD) for bugs, security problems and unclear code. "
              "Do not change anything. List findings by severity, each with file:line and one sentence on why it is a problem.",
}
# projects with a local dev setup (projects.json "dev"): the worker has a browser and must use it
LOOK_RULES = """You have a real browser: the `look` command (run `look --help` once). `look up` starts this project locally inside your
container, with its own database full of demo data (nothing live is touched); `look shot <path>` opens a page in Chromium, can
click/hover/type/scroll first, saves a PNG and prints JavaScript errors and failed requests. Open the PNG with the Read tool to see it.
For anything a user can see (layout, styling, dropdowns, buttons, texts, flows, errors in the browser):
1. Reproduce it first: `look up`, then screenshot the exact place (with the clicks needed to open it) and look at the image.
   Save the screenshot that shows the problem as before-<what>. If you cannot reproduce it, say so and say what you tried.
2. Fix it, then check again with the same steps on desktop AND with --mobile. Save the final proof as after-<what>
   (after-<what>-mobile for the phone). Iterate until the image shows it is right, not until the code looks right.
3. Check that nothing else broke on that page (errors list empty, neighbouring elements fine).
Forge posts before-*/after-* screenshots in the thread, so keep them few and meaningful (at most 8). Run `look down` when done.
If the owner attached screenshots, compare yours with theirs."""
# questions that belong to no project: no repository, the worker may look things up on the web
GENERAL = {"key": "general", "name": "general", "title": "General", "emoji": "💡", "general": True}
GENERAL_RULES = """You are the Forge assistant on a server, unattended: nobody can answer questions while you work.
Help the owner with whatever they ask that is not tied to one of their code projects: answer, research (use web search when facts
may be recent), write texts, make scripts, small tools, images, spreadsheets. Reply in English, short and clear, unless the owner writes
in another language. You work in an empty folder of your own (current directory) inside a sandbox without access to the owner's
servers or projects. Files you create in this folder are attached to the thread for the owner (keep them few, under 20 MB each;
put scratch work in a subfolder named tmp, which is not attached). A headless Chromium is available through Python Playwright
(`from playwright.sync_api import sync_playwright`) if you need to look at a website; save screenshots you want to show as PNG here.
State your assumptions at the end if you had to decide something."""
# Claude Code start-up notes that are not the reason a run failed
NOISE = re.compile(r"configuration file not found|backup file exists|restore it by running|\.claude\.json", re.I)
AUTH_FAIL = re.compile(r"Failed to authenticate|Invalid bearer token|\b401\b.*(auth|token)|OAuth token has expired", re.I)
STATUS_ICON = {"waiting": "⏸️", "queued": "⏳", "running": "🔄", "done": "🟣", "answered": "✅", "merged": "✅", "dropped": "🗑️",
               "failed": "❌", "stopped": "⏹️"}


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:32].strip("-") or "job"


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
        return f"🗒️ Plan: {sum(t.get('status') == 'completed' for t in todos)}/{len(todos)} done"
    if name in ("WebFetch", "WebSearch"):
        return f"🌐 {str(inp.get('url') or inp.get('query') or '')[:60]}"
    if name in ("Task", "Agent"):
        return f"🤖 {str(inp.get('description', 'sub-agent'))[:60]}"
    return f"⚙️ {name}"


class Run:
    """What a running worker is doing right now (for the live message)."""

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


def files_note(files: Optional[List[str]]) -> str:
    if not files:
        return ""
    return ("\n\nAttached files from the owner (look at them with the Read tool, images included):\n"
            + "\n".join(f"- {f}" for f in files))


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
        return 124, "timed out"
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
        self.on_change = None          # callback: something changed (dashboard, board)
        self.on_delivered = None       # callback(job): a pull request is ready (preview)
        self.runner_url = os.environ.get("RUNNER_URL", "")      # worker container; empty = run claude here (tests)
        self.runner_ok = False
        self.session = None            # aiohttp session for the runner (set by the bot)
        self.exit: Tuple[Optional[int], List[str]] = (None, [])

    # ------------------------------------------------------------ state
    @property
    def jobs(self) -> Dict[str, dict]:
        jobs = self.bot.state.data.setdefault("jobs", {})
        for j in jobs.values():
            j["kind"] = LEGACY_KINDS.get(j.get("kind"), j.get("kind"))
        return jobs

    def problem(self) -> Optional[str]:
        if self.runner_url:
            return None if self.runner_ok else "The worker container is not reachable or has no Claude access."
        if not shutil.which(self.claude_cmd[0]):
            return "Claude Code is not installed in the container."
        if not (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY")):
            return "No Claude access configured (CLAUDE_CODE_OAUTH_TOKEN in .env)."
        return None

    def by_thread(self, thread_id: int) -> Optional[dict]:
        return next((j for j in self.jobs.values() if j.get("thread") == thread_id), None)

    def counts(self) -> Tuple[int, int]:
        jobs = self.jobs.values()
        return sum(j["status"] == "running" for j in jobs), sum(j["status"] == "queued" for j in jobs)

    def recent(self, n: int = 5) -> List[dict]:
        return sorted(self.jobs.values(), key=lambda j: int(j["id"]), reverse=True)[:n]

    def start(self):
        self.ensure_settings()
        for j in self.jobs.values():          # after a restart: running counts as aborted, queued comes back
            if j["status"] == "running":
                j["status"], j["error"] = "failed", "Forge was restarted"
        for jid in sorted((k for k, j in self.jobs.items() if j["status"] == "queued"), key=int):
            self.queue.put_nowait(jid)
        self.task = asyncio.create_task(self.worker())

    @staticmethod
    def ensure_settings():
        """Claude Code: no Co-Authored-By lines, no telemetry, no auto updates."""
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
            log.warning("Claude settings: %s", e)

    async def changed(self):
        if self.on_change:
            try:
                await self.on_change()
            except Exception as e:
                log.warning("update after job change: %s", e)

    # ------------------------------------------------------------ taking jobs
    async def submit(self, kind: str, project: dict, prompt: str, user, pr: Optional[int] = None, task: Optional[int] = None,
                     after: Optional[str] = None, files: Optional[List[str]] = None, origin=None) -> dict:
        jid = str(int(self.bot.state.get("job_seq", 0)) + 1)
        self.bot.state.set("job_seq", int(jid))
        emoji, label = KINDS[kind]
        head = f"Review PR #{pr}" if kind == "review" else prompt
        title = f"{emoji} #{jid} · {ui.first_line(head, 80)}"
        if origin is not None:                 # #chat: the thread hangs on the owner's own message
            title = f"💡 #{jid} · {ui.first_line(prompt, 80)}"
            starter = origin
        else:
            ch = self.bot.chan_key("workshop", "jobs")
            e = discord.Embed(title=title, color=ui.ORANGE, description=prompt[:3000])
            e.set_author(name=f"{label} for {project['name'].title()}", icon_url=self.bot.icon_url)
            e.set_footer(text=f"by {user.display_name}")
            starter = await ch.send(embed=e)
        thread = await starter.create_thread(name=title[:95], auto_archive_duration=10080)
        job = {"id": jid, "kind": kind, "project": project["key"], "prompt": prompt, "thread": thread.id, "starter": starter.id,
               "status": "queued", "by": user.id, "created": time.time(), "runs": 0, "cost": 0.0, "pr": None, "review_of": pr,
               "next": prompt + files_note(files), "task": task}
        if after and after in self.jobs and self.jobs[after]["status"] not in ("merged", "dropped", "failed", "stopped", "answered"):
            job.update(status="waiting", after=after)
        self.jobs[jid] = job
        self.bot.state.save()
        try:
            await thread.add_user(user)
        except discord.HTTPException:
            pass
        if job["status"] == "waiting":
            prev = self.jobs[after]
            msg = await thread.send(embed=discord.Embed(color=ui.GREY, title=f"⏸️ Waits for job #{after}",
                                                        description=f"Starts as soon as the pull request of <#{prev['thread']}> is merged, "
                                                                    "on top of it. If that job is discarded, this one is stopped."))
            job["live"] = msg.id
        else:
            await self.post_waiting(job, thread)
            self.queue.put_nowait(jid)
        await self.changed()
        return job

    async def release(self, job: dict):
        """A waiting job may start now (the job it waited for was merged)."""
        if job["status"] != "waiting":
            return
        job["status"] = "queued"
        thread = await self.thread(job)
        if thread:
            await self.post_waiting(job, thread)
        self.queue.put_nowait(job["id"])
        await self.changed()

    async def follow(self, job: dict, text: str, thread, files: Optional[List[str]] = None):
        text += files_note(files)
        if job["status"] in ("queued", "running", "waiting"):
            job.setdefault("later", []).append(text)
            await thread.send("📥 Noted. I'll pick this up as soon as the current run is finished.")
            return
        if job["status"] in ("merged", "dropped"):
            job["followup"] = {"text": text, "files": files or []}
            self.bot.state.save()
            v = discord.ui.View(timeout=None)
            v.add_item(discord.ui.Button(label="Start a follow-up job with this", emoji="🛠️", style=discord.ButtonStyle.primary,
                                         custom_id=f"forge:followup:{job['id']}"))
            await thread.send(f"This job is {'merged' if job['status'] == 'merged' else 'discarded'}, so the worker is done here. "
                              "The thread closes by itself after a day without messages.", view=v)
            return
        job["next"], job["status"] = text, "queued"
        self.bot.state.save()
        await self.post_waiting(job, thread)
        self.queue.put_nowait(job["id"])
        await self.changed()

    async def post_waiting(self, job: dict, thread):
        ahead = self.queue.qsize() + (1 if self.current else 0)
        msg = await thread.send(embed=discord.Embed(color=ui.GREY, title="⏳ Queued",
                                                    description="Starting in a moment." if not ahead else f"{ui.plural(ahead, 'job')} ahead of this one."))
        job["live"] = msg.id

    async def stop(self, job: dict) -> bool:
        if job["status"] in ("queued", "waiting"):
            job["status"] = "stopped"
            await self.changed()
            return True
        if job["status"] == "running" and self.current == job["id"]:
            job["stop"] = True
            await self.kill(job)
            return True
        return False

    async def kill(self, job: dict):
        if self.runner_url:
            try:
                async with self.session.post(f"{self.runner_url}/stop/{job['id']}", headers=self.runner_headers()) as r:
                    await r.read()
            except Exception as e:
                log.warning("stop via runner: %s", e)
        elif self.proc:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except (ProcessLookupError, AttributeError, PermissionError):
                self.proc.terminate()

    def runner_headers(self) -> dict:
        return {"X-Forge-Secret": os.environ.get("RUNNER_SECRET", "")}

    async def check_runner(self):
        if not self.runner_url or self.session is None:
            return
        try:
            async with self.session.get(f"{self.runner_url}/health", timeout=aiohttp.ClientTimeout(total=5)) as r:
                self.runner_ok = r.status == 200 and bool((await r.json()).get("claude"))
        except Exception:
            self.runner_ok = False

    async def lines(self, job: dict, cmd: List[str], wt: str):
        """Output lines of claude, here or in the worker container. Afterwards self.exit = (code, stderr tail)."""
        self.exit = (None, [])
        if self.runner_url:
            async with self.session.post(f"{self.runner_url}/run", headers=self.runner_headers(),
                                         json={"args": cmd, "cwd": wt, "job": job["id"], "project": job.get("project", "")},
                                         timeout=aiohttp.ClientTimeout(total=None, sock_read=MAX_RUNTIME)) as r:
                if r.status != 200:
                    self.exit = (1, [f"runner: {r.status} {await r.text()}"])
                    return
                async for line in r.content:
                    if line.startswith(b'{"type": "__exit__"'):
                        ev = json.loads(line)
                        self.exit = (ev.get("code"), ev.get("stderr") or [])
                        continue
                    yield line
            return
        env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
        env["CI"] = "1"
        env["FORGE_JOB"], env["FORGE_PROJECT"] = job["id"], job.get("project", "")
        self.proc = await asyncio.create_subprocess_exec(*cmd, cwd=wt, env=env, limit=32 * 1024 * 1024,
                                                         stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                         start_new_session=True)
        err: List[str] = []

        async def read_err():
            async for line in self.proc.stderr:
                err.append(line.decode("utf-8", "replace").rstrip())
                del err[:-20]
        et = asyncio.create_task(read_err())
        try:
            async for line in self.proc.stdout:
                yield line
            await self.proc.wait()
        finally:
            if self.proc.returncode is None:
                await self.kill(job)
                await self.proc.wait()
            await asyncio.wait([et], timeout=2)
            self.exit = (self.proc.returncode, err)

    # ------------------------------------------------------------ working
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
                log.exception("job %s", jid)
                job["status"], job["error"] = "failed", f"{type(e).__name__}: {e}"
                await self.say(job, embed=discord.Embed(color=ui.RED, title=f"❌ #{jid} aborted", description=job["error"][:1500]))
            finally:
                self.current, self.proc = None, None
                job.pop("stop", None)
                self.bot.state.save()
                await self.changed()
                if job.get("later") and job["status"] in ("done", "failed", "stopped", "answered"):
                    text = "\n\n".join(job.pop("later"))
                    thread = await self.thread(job)
                    if thread:
                        await self.follow(job, text, thread)

    async def thread(self, job: dict):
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
        if ping and not getattr(self.bot, "quiet_now", lambda: False)():
            kw["content"] = f"<@{job['by']}> " + (content or "")
            kw["allowed_mentions"] = discord.AllowedMentions(users=True)
        return await t.send(**kw)

    async def prepare(self, job: dict, project: dict) -> str:
        if project.get("general"):                 # no repository: an empty folder to work in
            wt = os.path.join(WORK, "jobs", job["id"])
            os.makedirs(wt, exist_ok=True)
            return wt
        env = git_env(self.token)
        base = os.path.join(WORK, "repos", project["key"])
        os.makedirs(os.path.dirname(base), exist_ok=True)
        if not os.path.isdir(os.path.join(base, ".git")):
            code, out = await sh("git", "clone", "--quiet", f"{self.git_base}/{project['repo']}.git", base, env=env, timeout=900)
            if code:
                raise RuntimeError(f"clone failed: {out[-400:]}")
        await sh("git", "config", "user.name", os.environ.get("GIT_NAME", "k3nzxo"), cwd=base)
        await sh("git", "config", "user.email", os.environ.get("GIT_EMAIL", "k3nzxo@users.noreply.github.com"), cwd=base)
        code, out = await sh("git", "fetch", "--quiet", "--prune", "origin", cwd=base, env=env)
        if code:
            raise RuntimeError(f"git fetch failed: {out[-400:]}")
        wt = os.path.join(WORK, "jobs", job["id"])
        if os.path.isdir(wt):
            return wt
        if job["kind"] == "review":
            code, out = await sh("git", "fetch", "--quiet", "origin", f"pull/{job['review_of']}/head", cwd=base, env=env)
            if code:
                raise RuntimeError(f"PR #{job['review_of']} not found: {out[-300:]}")
            code, out = await sh("git", "worktree", "add", "--detach", wt, "FETCH_HEAD", cwd=base)
        else:
            job["branch"] = f"forge/{job['id']}-{slug(job['prompt'])}"
            code, out = await sh("git", "worktree", "add", "-b", job["branch"], wt, f"origin/{project.get('branch', 'main')}", cwd=base)
        if code:
            raise RuntimeError(f"worktree failed: {out[-400:]}")
        return wt

    def command(self, job: dict, project: dict) -> List[str]:
        memory = getattr(self.bot, "memory_prompt", lambda key: "")(project["key"])
        rules = GENERAL_RULES if project.get("general") else "\n\n".join(
            x for x in (BASE_RULES, project.get("rules", ""), LOOK_RULES if project.get("dev") else "", memory,
                        KIND_RULES[job["kind"]].format(base=project.get("branch", "main"))) if x)
        cmd = [*self.claude_cmd, "-p", job["next"], "--output-format", "stream-json", "--verbose",
               "--permission-mode", "bypassPermissions", "--append-system-prompt", rules]
        if job["kind"] != "job":
            if not project.get("general"):         # general chats may make files in their own folder
                cmd += ["--disallowedTools", "Edit", "Write", "NotebookEdit"]
        if job.get("session"):
            cmd += ["--resume", job["session"]]
        if os.environ.get("CLAUDE_MODEL"):
            cmd += ["--model", os.environ["CLAUDE_MODEL"]]
        return cmd

    def live_embed(self, job: dict, run: Run, project: dict, final: Optional[str] = None) -> discord.Embed:
        emoji = KINDS[job["kind"]][0]
        e = discord.Embed(color=ui.BLUE if not final else (ui.GREEN if final == "ok" else ui.RED))
        e.title = {None: f"{emoji} #{job['id']} working …", "ok": f"✅ #{job['id']} finished", "stop": f"⏹️ #{job['id']} stopped",
                   "fail": f"❌ #{job['id']} failed"}[final]
        parts = []
        if run.todos:
            marks = {"completed": "✅", "in_progress": "🔄", "pending": "⬜"}
            parts.append("\n".join(f"{marks.get(t.get('status'), '⬜')} {ui.first_line(t.get('content') or t.get('activeForm'), 70)}"
                                   for t in run.todos[:10]))
        if run.text and not final:
            parts.append(f"> {ui.first_line(run.text, 300)}")
        if run.steps:
            parts.append("\n".join(run.steps[-8:]))
        e.description = "\n\n".join(parts)[:4000] or "Starting …"
        e.set_footer(text=f"{project['name'].title()} · {ui.dur(time.time() - run.started)} · {ui.plural(len(run.steps), 'step')}")
        return e

    async def execute(self, job: dict):
        project = self.bot.by_key[job["project"]]
        if (p := self.problem()):
            job["status"], job["error"] = "failed", p
            await self.say(job, embed=discord.Embed(color=ui.RED, title="❌ Workshop is not set up", description=p))
            return
        job["status"], job["runs"] = "running", job.get("runs", 0) + 1
        await self.changed()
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
        last_edit = 0.0
        try:
            async with asyncio.timeout(MAX_RUNTIME):
                async for line in self.lines(job, self.command(job, project), wt):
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
        except TimeoutError:
            job["stop"] = True
            await self.kill(job)
            self.exit = (self.exit[0], self.exit[1] + [f"stopped after {MAX_RUNTIME // 60} minutes"])
        code, err_tail = self.exit
        res = run.result or {}
        job["cost"] = round(job.get("cost", 0) + float(res.get("total_cost_usd") or 0), 4)
        use = res.get("usage") or {}             # new tokens of this run (cache reads are cheap re-reads, not counted)
        job["tokens"] = job.get("tokens", 0) + sum(int(use.get(k) or 0) for k in
                                                   ("input_tokens", "output_tokens", "cache_creation_input_tokens"))
        job["turns"] = job.get("turns", 0) + int(res.get("num_turns") or 0)
        stopped = bool(job.get("stop"))
        failed = not stopped and (code != 0 or res.get("is_error") or not res)
        if live:
            await live.edit(embed=self.live_embed(job, run, project, "stop" if stopped else ("fail" if failed else "ok")), view=None)
        if stopped or failed:
            job["status"] = "stopped" if stopped else "failed"
            tail = [x for x in err_tail if not NOISE.search(x)]
            result = str(res.get("result") or "")
            detail = "\n".join(x for x in (result[:800] if res.get("is_error") else "", "\n".join(tail[-8:])) if x) or result[:800]
            e = discord.Embed(color=ui.RED, title="⏹️ Stopped" if stopped else "❌ Failed",
                              description=ui.code(detail.splitlines(), 1800) if detail else None)
            if not stopped and AUTH_FAIL.search(detail):
                e.title = "🔑 Claude access is not valid"
                e.add_field(name="Fix", inline=False, value=(
                    "The Claude token of the worker expired or was revoked. On your PC run `claude setup-token`, then on the "
                    "server put the new token into `~/forge/.env` as `CLAUDE_CODE_OAUTH_TOKEN` and restart the worker "
                    "(`docker compose up -d worker`). Then write in this thread to try again."))
            e.set_footer(text="Write in this thread to try again")
            await self.say(job, embed=e, ping=not stopped)
            return
        answer = str(res.get("result") or run.text or "").strip()
        if job["kind"] == "job":
            await self.deliver(job, project, wt, answer, run)
        else:
            job["status"] = "answered"
            await self.post_answer(job, answer, run)

    async def post_answer(self, job: dict, answer: str, run: Run, extra: Optional[discord.Embed] = None, view=None):
        chunks = [answer[i:i + 3900] for i in range(0, len(answer), 3900)][:4] or ["(no answer)"]
        for n, chunk in enumerate(chunks):
            e = discord.Embed(color=ui.GREEN, description=chunk)
            if n == 0:
                e.title = "Result"
            last = n == len(chunks) - 1
            if last:
                e.set_footer(text=f"{ui.dur(time.time() - run.started)} · {ui.plural(len(run.steps), 'step')} · {ui.tok(job.get('tokens', 0))} tokens so far")
            await self.say(job, embed=e, view=view if last and not extra else None, ping=n == 0)
        await self.post_shots(job)
        if job["project"] == GENERAL["key"]:
            await self.post_files(job)
        if extra:
            await self.say(job, embed=extra, view=view)

    async def post_files(self, job: dict):
        """Files a general chat made in its folder: attach new or changed ones (not tmp/, not hidden)."""
        d = os.path.join(WORK, "jobs", job["id"])
        seen = job.setdefault("files_sent", {})
        new = []
        for dirpath, dirs, names in os.walk(d):
            dirs[:] = [x for x in dirs if not x.startswith(".") and x not in ("tmp", "node_modules", "__pycache__", ".venv", "venv")]
            for n in names:
                p = os.path.join(dirpath, n)
                rel = os.path.relpath(p, d).replace(os.sep, "/")
                if n.startswith(".") or rel.startswith("attachments/"):
                    continue
                st = os.stat(p)
                if seen.get(rel) == st.st_mtime or st.st_size > 24 * 1024 * 1024:
                    continue
                new.append((rel, p, st.st_mtime))
        if not new:
            return
        new.sort(key=lambda x: x[2])
        t = await self.thread(job)
        if t is None:
            return
        batch = new[-10:]
        try:
            await t.send(f"📎 {ui.plural(len(batch), 'file')}" + (f" (newest 10 of {len(new)})" if len(new) > 10 else ""),
                         files=[discord.File(p, rel.replace("/", "_")) for rel, p, _ in batch])
            for rel, _, mt in new:
                seen[rel] = mt
        except discord.HTTPException as e:
            log.warning("posting files: %s", e)

    async def post_shots(self, job: dict):
        """Screenshots the worker saved as before-*/after-* (look shot --out ...): post them once, then move them aside."""
        d = os.path.join(WORK, "jobs", f"{job['id']}-shots")
        try:
            names = sorted(f for f in os.listdir(d) if f.endswith(".png") and f.startswith(("before-", "after-")))
        except OSError:
            return
        if not names:
            return
        names = sorted(names, key=lambda f: (not f.startswith("before-"), f))[:10]
        t = await self.thread(job)
        if t is not None:
            try:
                await t.send(f"📸 What the worker saw in the browser ({len(names)})",
                             files=[discord.File(os.path.join(d, f), f) for f in names])
            except discord.HTTPException as e:
                log.warning("posting screenshots: %s", e)
        posted = os.path.join(d, "posted", str(int(time.time())))
        os.makedirs(posted, exist_ok=True)
        for f in names:
            shutil.move(os.path.join(d, f), os.path.join(posted, f))

    async def deliver(self, job: dict, project: dict, wt: str, answer: str, run: Run):
        env, base = git_env(self.token), project.get("branch", "main")
        code, out = await sh("git", "status", "--porcelain", cwd=wt)
        if out.strip():                        # not committed? Forge does it
            await sh("git", "add", "-A", cwd=wt)
            await sh("git", "commit", "-q", "-m", ui.first_line(job["prompt"], 70), cwd=wt)
        code, out = await sh("git", "rev-list", "--count", f"origin/{base}..HEAD", cwd=wt)
        ahead = int(out.strip() or 0) if code == 0 else 0
        if not ahead:
            job["status"] = "answered"
            await self.post_answer(job, answer, run)
            return
        # strip AI hints from commit messages (in case some slipped in)
        code, msgs = await sh("git", "log", "--format=%B", f"origin/{base}..HEAD", cwd=wt)
        if re.search(r"co-authored-by:.*(claude|anthropic)|generated with \[?claude", msgs, re.I):
            await sh("git", "filter-branch", "-f", "--msg-filter",
                     r"sed -E '/[Cc]o-[Aa]uthored-[Bb]y:.*([Cc]laude|[Aa]nthropic)/d; /[Gg]enerated with \[?[Cc]laude/d'",
                     f"origin/{base}..HEAD", cwd=wt, env={**env, "FILTER_BRANCH_SQUELCH_WARNING": "1"})
        code, out = await sh("git", "push", "--quiet", "--force-with-lease", "origin", f"HEAD:refs/heads/{job['branch']}", cwd=wt, env=env)
        if code:
            raise RuntimeError(f"push failed: {out[-500:]}")
        code, stat = await sh("git", "diff", "--shortstat", f"origin/{base}...HEAD", cwd=wt)
        code, log_ = await sh("git", "log", "--format=%h %s", f"origin/{base}..HEAD", cwd=wt)
        repo = project["repo"]
        pr = await self.bot.gh.find_pr(repo, job["branch"])
        body = f"{answer[:60000]}\n\n---\nForge job #{job['id']}: {job['prompt'][:2000]}"
        if pr is None:
            title = ui.first_line(log_.splitlines()[-1].split(" ", 1)[1] if ahead == 1 and log_.strip() else job["prompt"], 120)
            pr = await self.bot.gh.open_pr(repo, job["branch"], base, title, body)
        else:
            pr = await self.bot.gh.update_pr(repo, pr["number"], body=body)
        job.update(status="done", pr=pr["number"], pr_url=pr["html_url"], pr_title=pr["title"])
        e = discord.Embed(color=ui.PURPLE, title=f"Pull request #{pr['number']}: {ui.first_line(pr['title'], 200)}", url=pr["html_url"])
        e.description = ui.lines_capped([f"`{line[:7]}` {line[8:]}" for line in log_.strip().splitlines()], 1500)
        e.add_field(name="Changes", value=stat.strip() or "–", inline=False)
        e.set_footer(text="Merge brings it into main · keep writing here to continue working on it")
        await self.post_answer(job, answer, run, extra=e, view=WorkView(job["id"], pr_url=pr["html_url"],
                                                                        preview=bool(project.get("preview"))))
        if self.on_delivered:
            try:
                await self.on_delivered(job)
            except Exception as ex:
                log.warning("after delivery: %s", ex)

    # ------------------------------------------------------------ rollback
    async def rollback(self, project: dict, target: str, live: str) -> str:
        """New commit on the main branch whose files are exactly those of `target`. Keeps history, works across
        merges. Refuses when the branch has moved past the live version. Returns the new commit."""
        env, branch = git_env(self.token), project.get("branch", "main")
        base = os.path.join(WORK, "repos", project["key"])
        if not os.path.isdir(os.path.join(base, ".git")):
            code, out = await sh("git", "clone", "--quiet", f"{self.git_base}/{project['repo']}.git", base, env=env, timeout=900)
            if code:
                raise RuntimeError(f"clone failed: {out[-300:]}")
        await sh("git", "config", "user.name", os.environ.get("GIT_NAME", "k3nzxo"), cwd=base)
        await sh("git", "config", "user.email", os.environ.get("GIT_EMAIL", "k3nzxo@users.noreply.github.com"), cwd=base)
        code, out = await sh("git", "fetch", "--quiet", "--prune", "origin", cwd=base, env=env)
        if code:
            raise RuntimeError(f"git fetch failed: {out[-300:]}")
        code, tip = await sh("git", "rev-parse", f"origin/{branch}", cwd=base)
        if tip.strip() != live:
            raise RuntimeError(f"`{branch}` has new commits since this deploy ({tip.strip()[:7]}), roll back by hand.")
        wt = os.path.join(WORK, "jobs", f"rollback-{target[:7]}")
        await sh("git", "worktree", "remove", "--force", wt, cwd=base)
        code, out = await sh("git", "worktree", "add", "--detach", wt, f"origin/{branch}", cwd=base)
        if code:
            raise RuntimeError(f"worktree failed: {out[-300:]}")
        try:
            for cmd in (("git", "read-tree", "-u", "--reset", target),
                        ("git", "commit", "-q", "--allow-empty", "-m",
                         (project.get("rollback_msg") or "Roll back to {sha} (via Forge)").format(sha=target[:7]))):
                code, out = await sh(*cmd, cwd=wt)
                if code:
                    raise RuntimeError(f"{cmd[1]} failed: {out[-300:]}")
            code, out = await sh("git", "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}", cwd=wt, env=env)
            if code:
                raise RuntimeError(f"push failed: {out[-300:]}")
            code, sha = await sh("git", "rev-parse", "HEAD", cwd=wt)
            return sha.strip()
        finally:
            await sh("git", "worktree", "remove", "--force", wt, cwd=base)

    # ------------------------------------------------------------ buttons
    async def merge(self, job: dict) -> str:
        project = self.bot.by_key[job["project"]]
        res = await self.bot.gh.merge_pr(project["repo"], job["pr"], f"{job.get('pr_title') or job['prompt'][:70]} (#{job['pr']})")
        await self.bot.gh.delete_branch(project["repo"], job["branch"])
        job["status"] = "merged"
        await self.cleanup(job)
        await self.changed()
        return res.get("sha", "")

    async def drop(self, job: dict):
        project = self.bot.by_key[job["project"]]
        if job.get("pr"):
            await self.bot.gh.update_pr(project["repo"], job["pr"], state="closed")
        if job.get("branch"):
            await self.bot.gh.delete_branch(project["repo"], job["branch"])
        job["status"] = "dropped"
        await self.cleanup(job)
        await self.changed()

    async def cleanup(self, job: dict):
        for extra in ("dev", "shots"):                 # local dev database and screenshots of the job
            shutil.rmtree(os.path.join(WORK, "jobs", f"{job['id']}-{extra}"), ignore_errors=True)
        if job["project"] == GENERAL["key"]:
            shutil.rmtree(os.path.join(WORK, "jobs", job["id"]), ignore_errors=True)
            return
        base = os.path.join(WORK, "repos", job["project"])
        wt = os.path.join(WORK, "jobs", job["id"])
        if os.path.isdir(wt):
            await sh("git", "worktree", "remove", "--force", wt, cwd=base)
        if job.get("branch"):
            await sh("git", "branch", "-D", job["branch"], cwd=base)
        self.bot.state.save()


class WorkView(discord.ui.View):
    """Buttons under the live message and the result. custom_ids carry the job number, so they work after restarts."""

    def __init__(self, jid: str, running: bool = False, pr_url: Optional[str] = None, preview: bool = False):
        super().__init__(timeout=None)
        if running:
            self.add_item(discord.ui.Button(label="Stop", emoji="⏹️", style=discord.ButtonStyle.secondary, custom_id=f"forge:stop:{jid}"))
        if pr_url:
            self.add_item(discord.ui.Button(label="Merge", emoji="✅", style=discord.ButtonStyle.success, custom_id=f"forge:merge:{jid}"))
            self.add_item(discord.ui.Button(label="Discard", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id=f"forge:drop:{jid}"))
            if preview:
                self.add_item(discord.ui.Button(label="Preview", emoji="👀", style=discord.ButtonStyle.primary,
                                                custom_id=f"forge:preview:{jid}"))
            self.add_item(discord.ui.Button(label="Open PR", url=pr_url))
