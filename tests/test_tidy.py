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

    async def send(self, embed=None, files=None):
        self.sent.append((embed, [f.filename for f in files or []]))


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
