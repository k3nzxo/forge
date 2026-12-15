"""Tidy channels: every night Forge writes yesterday's messages of the busy channels into one log file per channel,
posts the files in 🗂・archive (and keeps them on the server in data/logs), then clears the channels.

Kept in the channels: the info card, pinned messages, messages that are still live (open incident, newest deploy
with its Roll back / Restore buttons, errors seen in the last 24 hours, the running deploy)."""
import io
import logging
import os
import re
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

import discord

from . import ui

log = logging.getLogger("forge")
TZ = ZoneInfo("Europe/Berlin")
BULK_AGE = 13 * 86400          # Discord deletes messages in bulk only up to 14 days
KEEP_DAYS = 180                # log files on the server
JOB_ARCHIVE_H = 24             # finished job threads: archived after this long without a message
JOB_DELETE_DAYS = 30           # ... and deleted (log file kept) after this long
FINISHED = ("merged", "dropped", "answered", "failed", "stopped")


def strip_md(s: str) -> str:
    s = re.sub(r"<t:(\d+)(:[a-zA-Z])?>", lambda m: datetime.fromtimestamp(int(m.group(1)), TZ).strftime("%d.%m. %H:%M"), s or "")
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", s)
    return s.replace("```", "").strip()


def render(m) -> str:
    """One message as plain text lines."""
    when = m.created_at.astimezone(TZ).strftime("%H:%M")
    who = getattr(m.author, "display_name", None) or str(m.author)
    body: List[str] = []
    text = getattr(m, "clean_content", None) or m.content or ""
    if text.strip():
        body.append(strip_md(text))
    for e in m.embeds:
        if e.title:
            body.append(f"## {strip_md(e.title)}" + (f" ({e.url})" if e.url else ""))
        if e.author and e.author.name:
            body.append(f"by {e.author.name}")
        if e.description:
            body.append(strip_md(e.description))
        for f in e.fields:
            body.append(f"{strip_md(f.name)}: {strip_md(f.value)}")
        if e.footer and e.footer.text:
            body.append(f"({strip_md(e.footer.text)})")
    for a in m.attachments:
        body.append(f"[file: {a.filename}]")
    if getattr(m, "components", None) and not body:
        body.append("[panel]")
    lines = "\n".join(body).splitlines() or ["(empty)"]
    return f"[{when}] {who}: {lines[0]}" + "".join(f"\n        {x}" for x in lines[1:])


def build_log(channel_name: str, msgs: list) -> str:
    out, day = [f"# #{channel_name}", ""], None
    for m in msgs:
        d = m.created_at.astimezone(TZ).strftime("%A, %d.%m.%Y")
        if d != day:
            day = d
            out += ["", f"## {d}", ""]
        out.append(render(m))
    return "\n".join(out).strip() + "\n"


class Tidy:
    def tidy_channels(self) -> List[Tuple[str, str, Optional[dict]]]:
        """(category key, channel key, project) of the channels that fill up with event messages."""
        out = [("hq", "feed", None), ("hq", "alerts", None), ("hq", "deploys", None),
               ("system", "audit", None), ("system", "commands", None)]
        for p in self.projects:
            if p.get("repo"):
                out += [(p["key"], "commits", p), (p["key"], "github", p)]
        return out

    def keep_ids(self) -> Set[int]:
        """Messages that are still live: Forge edits them or they carry buttons that still matter."""
        keep: Set[int] = set()
        for k, v in self.state.data.items():
            if k.startswith("info:") and isinstance(v, int):
                keep.add(v)
        now = time.time()
        for p in self.projects:
            st = self.state.project(p["key"])
            if (inc := st.get("incident")) and inc.get("msg"):
                keep.add(inc["msg"])
            if (pend := st.get("pending")) and pend.get("msg_id"):
                keep.add(pend["msg_id"])
            hist = st.get("deploys") or []
            if hist and hist[0].get("msg_id"):
                keep.add(hist[0]["msg_id"])
        for e in self.state.data.get("errors", {}).values():
            if e.get("msg") and not e.get("muted") and e.get("last", 0) > now - 86400:
                keep.add(e["msg"])
        return {k for k in keep if k}

    async def tidy(self, cutoff: Optional[float] = None, by=None) -> Dict[str, int]:
        """Archive and delete everything before cutoff (default: today 00:00) in the busy channels."""
        if cutoff is None:
            cutoff = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        before = datetime.fromtimestamp(cutoff, TZ)
        keep = self.keep_ids()
        day = (before - timedelta(seconds=1)).strftime("%Y-%m-%d")
        root = os.path.join(os.path.dirname(self.state.path) or ".", "logs")
        folder = os.path.join(root, day)
        files, counts, first = [], {}, None
        for ck, key, p in self.tidy_channels():
            ch = self.chan_key(ck, key)
            if ch is None:
                continue
            msgs = []
            try:
                async for m in ch.history(limit=None, before=before, oldest_first=True):
                    if m.id in keep or m.pinned:
                        continue
                    msgs.append(m)
            except discord.HTTPException as e:
                log.warning("tidy: reading #%s: %s", ch.name, e)
                continue
            if not msgs:
                continue
            name = ch.name.split("・")[-1]
            label = f"{p['key']}-{name}" if p else name
            text = build_log(ch.name + (f" · {self.title(p)}" if p else ""), msgs)
            first = min(first or cutoff, msgs[0].created_at.timestamp())
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, f"{label}.md")
            mode = "a" if os.path.exists(path) else "w"
            with open(path, mode, encoding="utf-8") as f:
                f.write(text)
            files.append((label, text))
            counts[f"#{ch.name}" + (f" ({self.title(p)})" if p else "")] = len(msgs)
            await self.delete_all(ch, msgs)
        if files:
            await self.post_archive(day, first, files, counts, by)
        self.prune_logs(root)
        return counts

    async def job_thread(self, job: dict):
        """The thread of a job without opening it again (werkstatt.thread() unarchives)."""
        ch = self.get_channel(job["thread"])
        if ch is None:
            try:
                ch = await self.fetch_channel(job["thread"])
            except discord.NotFound:
                return False                   # gone (deleted by hand)
            except discord.HTTPException:
                return None
        return ch if isinstance(ch, discord.Thread) else None

    async def tidy_jobs(self, now: Optional[float] = None) -> Dict[str, int]:
        """Finished jobs: archive the thread after a day without messages, delete it after 30 days. Before deleting,
        the whole thread goes as a log file into #archive and data/logs/jobs. Open pull requests are never touched."""
        now = now or time.time()
        res = {"archived": 0, "deleted": 0}
        root = os.path.join(os.path.dirname(self.state.path) or ".", "logs", "jobs")
        for job in sorted(self.werkstatt.jobs.values(), key=lambda j: int(j["id"])):
            if job.get("status") not in FINISHED or job.get("thread_gone") or not job.get("thread"):
                continue
            th = await self.job_thread(job)
            if th is False:
                job["thread_gone"] = True
                continue
            if th is None:
                continue
            last = discord.utils.snowflake_time(th.last_message_id or th.id).timestamp()
            idle = now - last
            try:
                if idle > JOB_DELETE_DAYS * 86400:
                    msgs = [m async for m in th.history(limit=None, oldest_first=True)]
                    p = self.by_key.get(job["project"]) or {"key": job["project"], "name": job["project"]}
                    text = build_log(f"job #{job['id']} · {th.name} · {self.title(p)}", msgs)
                    os.makedirs(root, exist_ok=True)
                    with open(os.path.join(root, f"job-{job['id']}.md"), "w", encoding="utf-8") as f:
                        f.write(text)
                    arch = self.chan_key("system", "archive")
                    if arch is not None:
                        e = discord.Embed(title=f"🗂️ Job #{job['id']} · {ui.first_line(job.get('prompt'), 80)}", color=ui.GREY,
                                          description=f"{self.title(p)} · {job['status']} · {ui.plural(len(msgs), 'message')}"
                                                      + (f" · [PR #{job['pr']}]({job['pr_url']})" if job.get("pr_url") else ""))
                        e.set_footer(text=f"thread deleted after {JOB_DELETE_DAYS} days without messages · also in data/logs/jobs")
                        await arch.send(embed=e, file=discord.File(io.BytesIO(text.encode("utf-8")), f"job-{job['id']}.md"))
                    await th.delete()
                    starter = self.chan_key("workshop", "jobs")
                    if starter is not None and job.get("starter"):
                        try:
                            await (await starter.fetch_message(job["starter"])).delete()
                        except discord.HTTPException:
                            pass
                    job["thread_gone"] = True
                    res["deleted"] += 1
                    if job.get("project") == "general":       # the chat's own folder goes with it
                        await self.werkstatt.cleanup(job)
                elif idle > JOB_ARCHIVE_H * 3600 and not th.archived:
                    await th.edit(archived=True)
                    res["archived"] += 1
            except discord.HTTPException as ex:
                log.warning("tidy: job #%s thread: %s", job["id"], ex)
        if any(res.values()):
            self.state.save()
        return res

    @staticmethod
    def prune_logs(root: str):
        if not os.path.isdir(root):
            return
        limit = (datetime.now(TZ) - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
        for d in os.listdir(root):
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) and d < limit:
                for f in os.listdir(os.path.join(root, d)):
                    os.remove(os.path.join(root, d, f))
                os.rmdir(os.path.join(root, d))

    async def delete_all(self, ch, msgs: list):
        now = time.time()
        recent = [m for m in msgs if now - m.created_at.timestamp() < BULK_AGE]
        old = [m for m in msgs if now - m.created_at.timestamp() >= BULK_AGE]
        for n in range(0, len(recent), 100):
            chunk = recent[n:n + 100]
            try:
                if len(chunk) == 1:
                    await chunk[0].delete()
                else:
                    await ch.delete_messages(chunk)
            except discord.HTTPException as e:
                log.warning("tidy: deleting in #%s: %s", ch.name, e)
        for m in old:
            try:
                await m.delete()
            except discord.HTTPException:
                pass

    async def post_archive(self, day: str, first: Optional[float], files: List[Tuple[str, str]], counts: Dict[str, int], by=None):
        ch = self.chan_key("system", "archive")
        if ch is None:
            return
        end = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=TZ)
        start = datetime.fromtimestamp(first, TZ) if first else end
        when = end.strftime("%A, %d.%m.%Y") if start.date() >= end.date() else f"{start:%d.%m.} – {end:%d.%m.%Y}"
        total = sum(counts.values())
        e = discord.Embed(title=f"🗂️ {when}", color=ui.GREY,
                          description="\n".join(f"{name} · {ui.plural(n, 'message')}" for name, n in counts.items()))
        e.set_footer(text=f"{ui.plural(total, 'message')} archived" + (f" by {by.display_name}" if by else " at night")
                          + " · also kept on the server in data/logs")
        for n in range(0, len(files), 10):
            batch = [discord.File(io.BytesIO(text.encode("utf-8")), f"{day}-{label}.md") for label, text in files[n:n + 10]]
            try:
                await ch.send(embed=e if n == 0 else None, files=batch)
            except discord.HTTPException as ex:
                log.warning("tidy: posting the archive: %s", ex)
