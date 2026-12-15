"""Workshop with real git (local repo as "GitHub") and a fake Claude/Discord."""
import asyncio
import os
import subprocess
import sys

from forge import werkstatt as ws
from forge.state import State

PROJ = {"key": "juiced", "name": "JUICED", "repo": "k3nzxo/juiced", "branch": "main", "rules": "Rule X", "deploy": {"dir": "~", "cmd": "true"}}


class Msg:
    n = 0

    def __init__(self, ch, kw):
        Msg.n += 1
        self.id, self.ch, self.kw, self.edits = Msg.n, ch, kw, []

    async def edit(self, **kw):
        self.edits.append(kw)

    async def create_thread(self, name, auto_archive_duration):
        t = Thread(name)
        self.ch.bot.channels[t.id] = t
        return t


class Chan:
    def __init__(self, bot):
        self.bot, self.sent = bot, []

    async def send(self, **kw):
        m = Msg(self, kw)
        self.sent.append(m)
        return m


class Thread:
    n = 5000

    def __init__(self, name):
        Thread.n += 1
        self.id, self.name, self.sent, self.users = Thread.n, name, [], []

    async def send(self, **kw):
        m = Msg(self, kw)
        self.sent.append(m)
        return m

    async def fetch_message(self, mid):
        return next(m for m in self.sent if m.id == mid)

    async def add_user(self, u):
        self.users.append(u)


class GH:
    def __init__(self):
        self.opened, self.merged, self.deleted, self.closed = [], [], [], []

    async def find_pr(self, repo, head):
        return next((p for p in self.opened if p["head"] == head), None)

    async def open_pr(self, repo, head, base, title, body):
        pr = {"number": 7, "html_url": "https://github.com/k3nzxo/juiced/pull/7", "title": title, "head": head, "body": body}
        self.opened.append(pr)
        return pr

    async def update_pr(self, repo, number, **f):
        if f.get("state") == "closed":
            self.closed.append(number)
        pr = self.opened[0]
        pr.update(f)
        return pr

    async def merge_pr(self, repo, number, title):
        self.merged.append((number, title))
        return {"sha": "abc1234def"}

    async def delete_branch(self, repo, branch):
        self.deleted.append(branch)


class User:
    id, display_name = 42, "kenzxo"


class Bot:
    def __init__(self, tmp):
        self.state = State(str(tmp / "s.json"))
        self.by_key = {"juiced": PROJ}
        self.gh = GH()
        self.channels = {}
        self.work = Chan(self)

    icon_url = None

    def chan_key(self, cat, name):
        return self.work

    def get_channel(self, cid):
        return self.channels.get(cid)


def git(*a, cwd=None):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout


def setup(tmp_path, monkeypatch):
    origin = tmp_path / "origin" / "k3nzxo" / "juiced.git"
    origin.mkdir(parents=True)
    git("init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    git("clone", "-q", str(origin), str(seed))
    (seed / "README.md").write_text("hi\n")
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=seed)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "start", cwd=seed)
    git("push", "-q", "origin", "HEAD:main", cwd=seed)
    monkeypatch.setattr(ws, "WORK", str(tmp_path / "work"))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "x")
    bot = Bot(tmp_path)
    w = ws.Werkstatt(bot)
    w.claude_cmd = [sys.executable, os.path.join(os.path.dirname(__file__), "fake_claude.py")]
    w.git_base = (tmp_path / "origin").as_uri()
    return bot, w, origin


def test_job_end_to_end(tmp_path, monkeypatch):
    bot, w, origin = setup(tmp_path, monkeypatch)

    async def go():
        job = await w.submit("job", PROJ, "Create hello file", User())
        await w.execute(job)
        return job
    job = asyncio.run(go())
    assert job["status"] == "done" and job["pr"] == 7 and job["session"] == "sess-1" and job["cost"] == 0.12
    branch = job["branch"]
    assert branch.startswith("forge/1-create-hello-file")
    msg = git("log", "-1", "--format=%B", branch, cwd=origin)
    assert "Create hello file" in msg and "Co-Authored" not in msg and "Claude" not in msg
    assert bot.gh.opened[0]["title"] == "Create hello file"
    thread = bot.channels[job["thread"]]
    live = thread.sent[0]
    assert live.edits[-1]["embed"].title == "✅ #1 finished"
    assert "✅ Create file" in live.edits[-1]["embed"].description and "📝 hallo.txt" in live.edits[-1]["embed"].description
    titles = [m.kw.get("embed").title for m in thread.sent if m.kw.get("embed")]
    assert "Result" in titles and any(t.startswith("Pull request #7") for t in titles)
    view = thread.sent[-1].kw["view"]
    assert {c.custom_id for c in view.children if c.custom_id} == {"forge:merge:1", "forge:drop:1"}

    # im Thread weiterschreiben: gleicher Zweig, gleiche Sitzung, PR wird aktualisiert
    async def more():
        await w.follow(job, "One more line", thread)
        await w.execute(job)
    asyncio.run(more())
    assert job["status"] == "done" and len(bot.gh.opened) == 1 and job["runs"] == 2
    assert git("rev-list", "--count", f"main..{branch}", cwd=origin).strip() == "2"

    asyncio.run(w.merge(job))
    assert job["status"] == "merged" and bot.gh.merged[0][0] == 7 and bot.gh.deleted == [branch]
    assert not os.path.isdir(os.path.join(ws.WORK, "jobs", "1"))


def test_question_changes_nothing(tmp_path, monkeypatch):
    bot, w, origin = setup(tmp_path, monkeypatch)

    async def go():
        job = await w.submit("ask", PROJ, "Question: what does README do?", User())
        await w.execute(job)
        return job
    job = asyncio.run(go())
    assert job["status"] == "answered" and not bot.gh.opened
    thread = bot.channels[job["thread"]]
    assert any("42" in (m.kw.get("embed").description or "") for m in thread.sent if m.kw.get("embed"))
    cmd = w.command(job, PROJ)
    assert "--disallowedTools" in cmd and "--resume" in cmd and "Rule X" in cmd[cmd.index("--append-system-prompt") + 1]


def test_not_configured(tmp_path, monkeypatch):
    bot, w, _ = setup(tmp_path, monkeypatch)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert "No Claude access" in w.problem()


def test_steps():
    r = ws.Run()
    r.feed({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/w/1/api/x.py"}},
                                                         {"type": "tool_use", "name": "Bash", "input": {"command": "cd api &&\n pytest -q"}}]}}, "/w/1")
    assert r.steps == ["✏️ api/x.py", "▶️ `cd api && pytest -q`"]
    assert ws.slug("Add Dark-Mode!!") == "add-dark-mode"


def test_general_question_without_repository(tmp_path, monkeypatch):
    bot, w, _ = setup(tmp_path, monkeypatch)
    bot.by_key[ws.GENERAL["key"]] = ws.GENERAL

    async def go():
        job = await w.submit("ask", ws.GENERAL, "Question: what is a good backup rotation?", User())
        await w.execute(job)
        return job
    job = asyncio.run(go())
    assert job["status"] == "answered" and not bot.gh.opened
    assert not os.path.isdir(os.path.join(ws.WORK, "repos", "general"))      # nothing cloned
    cmd = w.command(job, ws.GENERAL)
    rules = cmd[cmd.index("--append-system-prompt") + 1]
    assert rules == ws.GENERAL_RULES and "--disallowedTools" not in cmd       # may make files in its own folder
    folder = os.path.join(ws.WORK, "jobs", job["id"])
    with open(os.path.join(folder, "plan.md"), "w") as f:
        f.write("# plan")
    os.makedirs(os.path.join(folder, "tmp"))
    open(os.path.join(folder, "tmp", "scratch.txt"), "w").close()
    sent = []

    class T:
        async def send(self, content=None, files=None, **kw):
            sent.append([f.filename for f in files or []])

    async def thread(j):
        return T()
    w.thread = thread
    asyncio.run(w.post_files(job))
    asyncio.run(w.post_files(job))                                            # unchanged: not sent twice
    assert sent == [["plan.md"]]
    asyncio.run(w.cleanup(job))
    assert not os.path.isdir(os.path.join(ws.WORK, "jobs", job["id"]))


def test_failure_text_skips_config_notes_and_spots_expired_token():
    notes = ['Claude configuration file not found at: /home/forge/.claude.json',
             'A backup file exists at: /home/forge/.claude/backups/.claude.json.backup.1',
             'You can manually restore it by running: cp -f "a" "b"']
    assert all(ws.NOISE.search(x) for x in notes)
    assert ws.AUTH_FAIL.search("Failed to authenticate. API Error: 401 Invalid bearer token")
    assert not ws.AUTH_FAIL.search("npm test failed with 2 errors")
