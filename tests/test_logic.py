import os

from forge import checks, events, gitref


def c(sha):
    return {"sha": sha, "commit": {"message": f"msg {sha}\n\nbody", "author": {"name": "k"}}}


def test_new_commits():
    cs = [c("d"), c("c"), c("b"), c("a")]
    assert events.new_commits(cs, None) == ([], False)          # erster Lauf: nur merken
    assert events.new_commits(cs, "d") == ([], False)
    new, rw = events.new_commits(cs, "b")
    assert [x["sha"] for x in new] == ["c", "d"] and not rw
    new, rw = events.new_commits(cs, "zzz")                     # Force-Push
    assert rw and [x["sha"] for x in new] == ["a", "b", "c", "d"]


def test_item_changes():
    pr = lambda n, st, merged=False, up="1": {"number": n, "state": st, "merged_at": "x" if merged else None, "updated_at": up, "title": "t"}
    ch, s = events.item_changes(None, [pr(1, "open")], events.pr_state)
    assert ch == [] and s == {"1": "open"}
    ch, s = events.item_changes(s, [pr(1, "closed", True, "2"), pr(2, "open", up="3"), pr(3, "closed", up="4")], events.pr_state)
    assert [(k, i["number"]) for k, i in ch] == [("merged", 1), ("opened", 2), ("closed", 3)]
    ch, s = events.item_changes(s, [pr(3, "open", up="5")], events.pr_state)
    assert [(k, i["number"]) for k, i in ch] == [("reopened", 3)]
    ch, _ = events.item_changes(s, [pr(3, "open", up="6")], events.pr_state)
    assert ch == []


def test_health_needs_three_fails():
    h = events.Health()
    assert h.update(False, 0, "HTTP 502") is None
    assert h.update(True, 60) is None                           # Deploy-Lücke: nichts melden
    assert [h.update(False, t, "x") for t in (100, 160, 220, 280)] == [None, None, "down", None]
    assert h.down_since == 100
    assert h.update(True, 400) == "up" and h.last_outage == 300
    assert h.update(True, 460) is None


def test_head_sha(tmp_path):
    g = tmp_path / ".git"
    (g / "refs" / "heads").mkdir(parents=True)
    (g / "HEAD").write_text("ref: refs/heads/main\n")
    assert gitref.head_sha(str(g)) is None
    (g / "packed-refs").write_text("# pack-refs\nabc123 refs/heads/main\n")
    assert gitref.head_sha(str(g)) == "abc123"
    (g / "refs" / "heads" / "main").write_text("def456\n")
    assert gitref.head_sha(str(g)) == "def456"
    (g / "HEAD").write_text("0123abcd\n")                        # losgelöster Stand
    assert gitref.head_sha(str(g)) == "0123abcd"
    assert gitref.head_sha(str(tmp_path / "nichts")) is None


def test_newest_backup(tmp_path):
    assert checks.newest_backup(str(tmp_path)) is None
    for n, t in (("a.dump", 1000), ("b.dump", 3000), (".hidden", 9000)):
        p = tmp_path / n
        p.write_text("x")
        os.utime(p, (t, t))
    assert checks.newest_backup(str(tmp_path)) == ("b.dump", 3000)
    assert checks.backup_age_h(str(tmp_path), now=3000 + 7200) == 2
    assert checks.disk(str(tmp_path))[1] > 0 and checks.disk(str(tmp_path / "x")) is None
