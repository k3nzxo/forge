import asyncio
import os
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from forge.state import State  # noqa: E402
from forge.tidy import Tidy, build_log  # noqa: E402


DELETED = []


def msg(mid, t, text="", embeds=(), pinned=False):
    async def delete():
        DELETED.append(mid)
    return NS(delete=delete, id=mid, created_at=datetime.fromtimestamp(t, timezone.utc), author=NS(display_name="Forge"), content=text,
              clean_content=text, embeds=list(embeds), attachments=[], components=[], pinned=pinned)


class Chan:
    def __init__(self, name, msgs):
        self.name, self.msgs, self.deleted, self.sent = name, msgs, [], []

    def history(self, limit=None, before=None, oldest_first=True):
        async def gen():
            for m in self.msgs:
                if m.created_at < before:
                    yield m
        return gen()

    async def delete_messages(self, ms):
        self.deleted += [m.id for m in ms]

    async def send(self, embed=None, files=None, file=None):
        self.sent.append((embed, [f.filename for f in (files or ([file] if file else []))]))


class Bot(Tidy):
    def __init__(self, tmp):
        self.state = State(os.path.join(tmp, "state.json"))
        self.projects = [{"key": "juiced", "repo": "x/y", "name": "juiced.team"}]
        now = time.time()
        old = now - 3 * 3600
        self.chans = {("hq", "feed"): Chan("📰・feed", [msg(1, old, "deploy done"), msg(2, old, "card"), msg(3, old, "pin", pinned=True),
                                                      msg(4, now + 60, "new")]),
                      ("hq", "alerts"): Chan("🚨・alerts", [msg(5, old, "", [NS(title="Site down", url=None, author=None, description="x",
                                                                                   fields=[], footer=None)]), msg(6, old, "incident")]),
                      ("system", "archive"): Chan("🗂・archive", [])}
        self.state.set("info:hq/feed", 2)
        self.state.project("juiced")["incident"] = {"msg": 6}

    def chan_key(self, ck, key):
        return self.chans.get((ck, key))

    def title(self, p):
        return p["name"]


def test_tidy_archives_and_keeps_live_messages(tmp_path):
    b = Bot(str(tmp_path))
    counts = asyncio.run(b.tidy(cutoff=time.time()))
    assert DELETED == [1, 5]                                       # info card, pinned and newer message stay
    assert sum(counts.values()) == 2
    embed, names = b.chans[("system", "archive")].sent[0]
    assert sorted(n.split("-", 3)[-1] for n in names) == ["alerts.md", "feed.md"]
    day = os.listdir(os.path.join(tmp_path, "logs"))[0]
    text = open(os.path.join(tmp_path, "logs", day, "alerts.md"), encoding="utf-8").read()
    assert "## Site down" in text and "deploy done" not in text


def test_build_log_groups_by_day():
    t = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc).timestamp()
    out = build_log("feed", [msg(1, t, "a <t:1797300000:R>"), msg(2, t + 86400, "b")])
    assert out.count("## ") == 2 and "<t:" not in out


def test_prune_logs(tmp_path):
    for d in ("2020-01-01", "2099-01-01"):
        os.makedirs(tmp_path / d)
        (tmp_path / d / "feed.md").write_text("x")
    Tidy.prune_logs(str(tmp_path))
    assert os.listdir(tmp_path) == ["2099-01-01"]


def test_job_threads_archived_then_deleted(tmp_path):
    import discord
    from forge import tidy as td
    now = time.time()

    def snow(t):                                   # Discord id for a point in time
        return int((t * 1000 - 1420070400000)) << 22

    class Th(discord.Thread):
        def __init__(self, tid, last, archived=False):
            self.id, self.last_message_id, self.archived, self.name = tid, snow(last), archived, f"t{tid}"
            self.deleted = False

        async def edit(self, archived=None):
            self.archived = archived

        async def delete(self):
            self.deleted = True

        def history(self, limit=None, oldest_first=True):
            async def gen():
                yield msg(1, now - 40 * 86400, "plan: fix footer")
            return gen()

    threads = {1: Th(1, now - 2 * 86400), 2: Th(2, now - 40 * 86400, archived=True), 3: Th(3, now - 5 * 86400), 4: Th(4, now - 3600)}
    b = Bot(str(tmp_path))
    b.werkstatt = NS(jobs={
        "1": {"id": "1", "status": "merged", "thread": 1, "project": "juiced", "prompt": "a"},
        "2": {"id": "2", "status": "answered", "thread": 2, "project": "juiced", "prompt": "b"},
        "3": {"id": "3", "status": "done", "thread": 3, "project": "juiced", "prompt": "open PR"},
        "4": {"id": "4", "status": "dropped", "thread": 4, "project": "juiced", "prompt": "d"}})
    b.get_channel = lambda tid: threads.get(tid)
    b.by_key = {"juiced": b.projects[0]}
    res = asyncio.run(b.tidy_jobs(now))
    assert res == {"archived": 1, "deleted": 1}
    assert threads[1].archived and not threads[1].deleted                      # finished a day ago: archived
    assert threads[2].deleted and b.werkstatt.jobs["2"]["thread_gone"]          # 40 days: deleted, log kept
    assert not threads[3].archived                                             # open pull request: untouched
    assert not threads[4].archived                                             # finished an hour ago: not yet
    assert os.path.exists(os.path.join(tmp_path, "logs", "jobs", "job-2.md"))
    assert b.chans[("system", "archive")].sent[-1][1] == ["job-2.md"]
    assert td.JOB_DELETE_DAYS == 30
