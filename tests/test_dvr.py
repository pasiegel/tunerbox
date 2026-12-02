import time
from pathlib import Path

import pytest

from tunerbox import db, dvr, guide


@pytest.fixture(autouse=True)
def _no_length_probe(monkeypatch):
    """Finishing a recording measures its file with ffmpeg; tests that fake subprocess.run (shared with media)
    would feed that a fake result. The tests about lengths set their own."""
    monkeypatch.setattr(dvr.media, "probe", lambda p: (0.0, False, False))
    monkeypatch.setattr(dvr, "_unreadable", {})


def test_file_names_keep_dots_in_titles():
    base = Path("rec/Mr. Robot - S01E02 (2026-11-09 2000)")
    assert dvr._ext(base, ".ts").name == "Mr. Robot - S01E02 (2026-11-09 2000).ts"


def _channel_with_guide(airings):
    """Channel 8 with a working feed and the given (offset hours, subtitle, is_new) airings."""
    sid = db.run("INSERT INTO sources(name, type, url) VALUES ('p', 'm3u', 'http://x')")
    db.run("INSERT INTO streams(key, source_id, name, url) VALUES ('k8', ?, 'WOOD', 'http://s/8')", (sid,))
    db.run("INSERT INTO lineup(number, name) VALUES (8, 'WOOD')")
    db.run("INSERT INTO mappings(number, stream_key, mode) VALUES (8, 'k8', 'manual')")
    now = int(time.time())
    for h, sub, new in airings:
        db.run("INSERT INTO programs(channel, start, stop, title, subtitle, is_new) VALUES ('gn:8', ?, ?, 'Show', ?, ?)",
               (now + h * 3600, now + h * 3600 + 1800, sub, new))
    guide.invalidate()


def test_series_rule_records_each_episode_once():
    _channel_with_guide([(1, "Pilot", 1), (3, "Pilot", 0), (5, "Second", 1), (-5, "Old", 1)])
    dvr.add_rule("show", 8)
    recs = db.rows("SELECT subtitle FROM recordings ORDER BY start")
    assert [r["subtitle"] for r in recs] == ["Pilot", "Second"]   # repeat and past airing skipped
    assert dvr.apply_rules() == 0                                  # running again adds nothing


def test_new_only_rule():
    _channel_with_guide([(1, "Rerun", 0), (2, "Fresh", 1)])
    dvr.add_rule("Show", None, new_only=True)
    assert [r["subtitle"] for r in db.rows("SELECT subtitle FROM recordings")] == ["Fresh"]


_starts = iter(range(1000, 10**6, 10))


def _rec(status="recording", file=""):
    start = next(_starts)
    return db.run("INSERT INTO recordings(number, title, start, stop, status, file) VALUES (8, 'Show', ?, ?, ?, ?)",
                  (start, start + 5, status, file))


def test_cancelled_before_any_data_is_cancelled_not_failed(tmp_path):
    rid = _rec("cancelled")
    dvr._finish_file(rid, tmp_path / "Show", cancelled=True)
    assert db.one("SELECT status, error FROM recordings WHERE id=?", (rid,)) == {"status": "cancelled", "error": ""}


def test_no_data_is_failed(tmp_path):
    rid = _rec()
    (tmp_path / "Show.ts").write_bytes(b"x" * 100)
    dvr._finish_file(rid, tmp_path / "Show", err="403 Forbidden")
    assert db.one("SELECT status, error FROM recordings WHERE id=?", (rid,)) == {"status": "failed", "error": "403 Forbidden"}
    assert not (tmp_path / "Show.ts").exists()


def test_capture_is_kept_when_mp4_conversion_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(dvr, "ffmpeg_bin", lambda: "definitely-not-ffmpeg-xyz")
    monkeypatch.setattr(dvr.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 1})())
    rid = _rec()
    ts = tmp_path / "Mr. Robot.ts"
    ts.write_bytes(b"x" * (dvr.MIN_KEEP + 1))
    dvr._finish_file(rid, tmp_path / "Mr. Robot", note="Stopped early: disk almost full")
    r = db.one("SELECT status, file, error FROM recordings WHERE id=?", (rid,))
    assert r == {"status": "done", "file": str(ts), "error": "Stopped early: disk almost full"}


def test_recover_salvages_interrupted_recordings(tmp_path, monkeypatch):
    monkeypatch.setattr(dvr.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 1})())
    started = []
    monkeypatch.setattr(dvr.threading, "Thread", lambda target, daemon: type("T", (), {"start": lambda s: started.append(target())})())
    base = tmp_path / "Show (2026-11-09 2000)"
    dvr._ext(base, ".ts").write_bytes(b"x" * (dvr.MIN_KEEP + 1))
    kept = _rec(file=str(dvr._ext(base, ".mp4")))
    lost = _rec(file="")
    dvr.recover()
    assert db.one("SELECT status, error FROM recordings WHERE id=?", (kept,)) == {
        "status": "done", "error": "Partial: TunerBox stopped while recording"}
    assert db.one("SELECT status FROM recordings WHERE id=?", (lost,))["status"] == "failed"


def test_finished_recording_stores_its_real_length(tmp_path, monkeypatch):
    """Stopped after 7 minutes of a 30-minute slot: the length is what the file plays, not the slot."""
    monkeypatch.setattr(dvr.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 1})())   # remux fails: keeps the .ts
    probed = []
    monkeypatch.setattr(dvr.media, "probe", lambda p: probed.append(p) or (421.6, True, True))
    base = tmp_path / "Show"
    dvr._ext(base, ".ts").write_bytes(b"x" * (dvr.MIN_KEEP + 1))
    rid = _rec()
    dvr._finish_file(rid, base, cancelled=True)
    assert probed == [str(dvr._ext(base, ".ts"))]
    assert db.one("SELECT status, duration FROM recordings WHERE id=?", (rid,)) == {"status": "cancelled", "duration": 422}


def test_older_recordings_are_measured_once(tmp_path, monkeypatch):
    lengths = {"a.mp4": 420.0, "b.mp4": 0.0}                       # b: ffmpeg can't read it
    probed = []
    monkeypatch.setattr(dvr.media, "probe", lambda p: probed.append(Path(p).name) or (lengths[Path(p).name], True, True))
    for f in lengths:
        (tmp_path / f).write_bytes(b"x")
    a, b = _rec("done", str(tmp_path / "a.mp4")), _rec("done", str(tmp_path / "b.mp4"))
    gone = _rec("done", str(tmp_path / "missing.mp4"))
    played = _rec("done", str(tmp_path / "a.mp4"))
    db.run("UPDATE recordings SET duration=1800 WHERE id=?", (played,))   # already known: left alone
    _rec("scheduled")
    dvr.measure_missing()
    assert sorted(probed) == ["a.mp4", "b.mp4"]
    got = {r["id"]: r["duration"] for r in db.rows("SELECT id, duration FROM recordings")}
    assert (got[a], got[b], got[gone], got[played]) == (420, 0, 0, 1800)
    probed.clear()
    dvr.measure_missing()
    assert probed == []                                            # b isn't tried again every hour
    (tmp_path / "b.mp4").write_bytes(b"xy")                        # ...until its file changes
    lengths["b.mp4"] = 300.0
    dvr.measure_missing()
    assert probed == ["b.mp4"]
    assert db.one("SELECT duration FROM recordings WHERE id=?", (b,))["duration"] == 300


def test_progress_without_a_length_keeps_the_measured_one():
    rid = _rec("done", "/rec/x.mp4")
    db.run("UPDATE recordings SET duration=420 WHERE id=?", (rid,))
    dvr.progress(rid, 100, 0)
    assert db.one("SELECT position, duration, watched FROM recordings WHERE id=?", (rid,)) == {"position": 100, "duration": 420, "watched": 0}
    dvr.progress(rid, 400, 0)                                     # near the end of the real length: watched
    assert db.one("SELECT watched FROM recordings WHERE id=?", (rid,))["watched"] == 1


def test_not_started_when_disk_is_full(monkeypatch):
    _channel_with_guide([])
    monkeypatch.setattr(dvr, "_free_bytes", lambda: 100_000_000)
    rid = _rec("scheduled")
    dvr._start(db.one("SELECT * FROM recordings WHERE id=?", (rid,)))
    r = db.one("SELECT status, error FROM recordings WHERE id=?", (rid,))
    assert r["status"] == "failed" and "disk space" in r["error"]


# ---------------------------------------------------------------- connection limits
def _limited(limit=1):
    """Channels 8 and 9 on an Xtream account allowing `limit` connections; 10 on a playlist with no limit."""
    a = db.run("INSERT INTO sources(name, type, url) VALUES ('Prov', 'xtream', 'http://prov')")
    db.set_meta(f"xtream_max_{a}", limit)
    b = db.run("INSERT INTO sources(name, type, url) VALUES ('Free', 'm3u', 'http://free')")
    for n, sid in ((8, a), (9, a), (10, b)):
        db.run("INSERT INTO streams(key, source_id, name, url) VALUES (?, ?, ?, ?)", (f"k{n}", sid, f"C{n}", f"http://s/{n}"))
        db.run("INSERT INTO lineup(number, name) VALUES (?, ?)", (n, f"C{n}"))
        db.run("INSERT INTO mappings(number, stream_key, mode) VALUES (?, ?, 'manual')", (n, f"k{n}"))
    guide.invalidate()
    return a, b


def _sched(number, title, start_h, hours=1):
    now = int(time.time()) + 3600
    return dvr.schedule(number, now + start_h * 3600, now + (start_h + hours) * 3600, title)["id"]


def test_overlapping_recordings_on_a_one_connection_account_conflict():
    _limited(1)
    first = _sched(8, "News", 0)
    second = _sched(9, "Movie", 0.5)
    later = _sched(9, "Late Show", 3)
    clash = dvr.conflicts()
    assert list(clash) == [second]                  # the earlier one gets the connection
    assert "News" in clash[second] and "Prov allows 1 connection" in clash[second]
    assert first not in clash and later not in clash


def test_same_channel_and_other_playlists_dont_conflict():
    _limited(1)
    _sched(8, "News", 0)
    _sched(8, "More News", 0.5)                       # same channel: one shared tuner
    _sched(10, "Free Show", 0)                        # a playlist with no limit
    assert dvr.conflicts() == {}


def test_backup_feed_on_another_playlist_avoids_the_conflict():
    _limited(1)
    db.run("UPDATE mappings SET alt_keys='[\"k10\"]' WHERE number=9")      # 9's backup feed is on Free
    guide.invalidate()
    _sched(8, "News", 0)
    _sched(9, "Movie", 0)
    assert dvr.conflicts() == {}


def test_back_to_back_recordings_fit_two_connections():
    _limited(2)
    _sched(8, "Long", 0, hours=3)
    _sched(9, "First", 0)
    _sched(9, "Second", 2)            # never more than two at once, though three overlap "Long"
    assert dvr.conflicts() == {}


def test_recordings_api_reports_conflicts():
    from fastapi.testclient import TestClient

    from tunerbox import api
    _limited(1)
    _sched(8, "News", 0)
    second = _sched(9, "Movie", 0)
    rows = {r["id"]: r for r in TestClient(api.app).get("/api/recordings").json()}
    assert rows[second]["conflict"] and not [r for i, r in rows.items() if i != second and r["conflict"]]


def test_recordings_api_reports_file_sizes(tmp_path):
    from fastapi.testclient import TestClient

    from tunerbox import api
    done, live, gone, upcoming = (_sched(8 + i, f"Show {i}", -3 + i) for i in range(4))
    (tmp_path / "done.mp4").write_bytes(b"x" * 1234)
    (tmp_path / "live.ts").write_bytes(b"x" * 99)                  # still capturing: the .ts beside the .mp4 name
    db.run("UPDATE recordings SET status='done', file=? WHERE id=?", (str(tmp_path / "done.mp4"), done))
    db.run("UPDATE recordings SET status='recording', file=? WHERE id=?", (str(tmp_path / "live.mp4"), live))
    db.run("UPDATE recordings SET status='done', file=? WHERE id=?", (str(tmp_path / "missing.mp4"), gone))
    rows = {r["id"]: r for r in TestClient(api.app).get("/api/recordings").json()}
    assert [rows[i]["size"] for i in (done, live, gone, upcoming)] == [1234, 99, 0, 0]


def test_recording_waits_for_a_connection_then_gives_up_when_cancelled(monkeypatch, tmp_path):
    from tunerbox import connections, tuner
    a, _ = _limited(1)
    rid = _sched(8, "News", -1.5, hours=1)
    rec = db.one("SELECT * FROM recordings WHERE id=?", (rid,))
    db.run("UPDATE recordings SET status='recording' WHERE id=?", (rid,))
    src = db.one("SELECT * FROM sources WHERE id=?", (a,))

    def full(*a_, **k):
        raise connections.Full(src, 1, 1)
    monkeypatch.setattr(tuner, "join", full)
    waits = []

    def wait(rec_id, secs):
        waits.append(db.one("SELECT error FROM recordings WHERE id=?", (rec_id,))["error"])
        db.run("UPDATE recordings SET status='cancelled' WHERE id=?", (rec_id,))
        return False
    monkeypatch.setattr(dvr, "_wait_while_recording", wait)
    dvr._record(rec, guide.stream_rows(["k8"]), tmp_path / "News")
    assert waits and waits[0].startswith("No connection free: Prov allows 1 connection")
    assert db.one("SELECT status FROM recordings WHERE id=?", (rid,))["status"] == "cancelled"


def test_recording_uses_a_free_backup_feed_before_stopping_live_tv(monkeypatch, tmp_path):
    from tunerbox import connections, tuner
    a, _ = _limited(1)
    rid = _sched(8, "News", -1.5, hours=1)
    rec = db.one("SELECT * FROM recordings WHERE id=?", (rid,))
    db.run("UPDATE recordings SET status='recording' WHERE id=?", (rid,))
    src = db.one("SELECT * FROM sources WHERE id=?", (a,))
    calls = []

    class Sub:
        tuner = type("T", (), {"error": lambda self: ""})()

        def close(self, wait=True):
            pass

    def join(url, *a_, take=False, **k):
        calls.append((url, take))
        if url == "http://s/8":
            raise connections.Full(src, 1, 1)    # live TV holds Prov's one connection
        return Sub()
    monkeypatch.setattr(tuner, "join", join)
    monkeypatch.setattr(dvr, "_capture", lambda *a_: dvr._active.pop(rid, None))    # then cancelled
    monkeypatch.setattr(dvr, "_finish_file", lambda *a_, **k: None)
    dvr._record(rec, guide.stream_rows(["k8", "k10"]), tmp_path / "News")
    assert calls == [("http://s/8", False), ("http://s/10", False)]


def test_recording_takes_from_live_tv_only_when_every_feed_is_full(monkeypatch, tmp_path):
    from tunerbox import connections, tuner
    a, _ = _limited(1)
    rid = _sched(8, "News", -1.5, hours=1)
    rec = db.one("SELECT * FROM recordings WHERE id=?", (rid,))
    db.run("UPDATE recordings SET status='recording' WHERE id=?", (rid,))
    src = db.one("SELECT * FROM sources WHERE id=?", (a,))
    calls = []

    def join(url, *a_, take=False, **k):
        calls.append((url, take))
        if not take:
            raise connections.Full(src, 1, 1)
        db.run("UPDATE recordings SET status='cancelled' WHERE id=?", (rid,))
        raise connections.Full(src, 1, 1)        # nothing could be stopped
    monkeypatch.setattr(tuner, "join", join)
    monkeypatch.setattr(dvr, "_wait_while_recording", lambda *a_: False)
    dvr._record(rec, guide.stream_rows(["k8", "k9"]), tmp_path / "News")
    assert calls == [("http://s/8", False), ("http://s/9", False), ("http://s/8", True)]


def test_conflict_with_live_tv_when_recordings_dont_take_over(monkeypatch):
    from tunerbox import config, connections
    a, _ = _limited(1)
    soon = _sched(8, "News", -0.5)
    later = _sched(8, "Late News", 4)
    monkeypatch.setattr(connections, "live_used", lambda sid: 1 if sid == a else 0)
    assert dvr.conflicts() == {}                    # recordings take the connection (the default)
    config.update({"dvr_takes_connection": False})
    clash = dvr.conflicts()
    assert list(clash) == [soon] and "Live TV" in clash[soon]   # live TV isn't assumed on hours ahead
    assert later not in clash


def test_two_channels_on_the_same_stream_share_a_connection():
    _limited(1)
    db.run("INSERT INTO lineup(number, name) VALUES (108, 'C8 again')")
    db.run("INSERT INTO mappings(number, stream_key, mode) VALUES (108, 'k8', 'manual')")
    guide.invalidate()
    _sched(8, "News", 0)
    _sched(108, "News again", 0)
    assert dvr.conflicts() == {}


def test_home_coming_up_shows_conflicts():
    from tunerbox import home
    _limited(1)
    _sched(8, "News", 0)
    second = _sched(9, "Movie", 0)
    coming = {x["id"]: x for x in home.overview()["coming"]}
    assert coming[second]["conflict"] and not [x for i, x in coming.items() if i != second and x["conflict"]]


# ------------------------------------------------------------------ retention
def _series(tmp_path, n, keep_last=0, watched_days=0):
    """A series rule with `n` finished recordings (oldest first), each with a file. Returns (rule id, [ids])."""
    rid = db.run("INSERT INTO rules(title, number, keep_last, watched_days) VALUES ('Show', 8, ?, ?)", (keep_last, watched_days))
    ids = []
    for i in range(n):
        f = tmp_path / "Show" / f"Show {i}.mp4"
        f.parent.mkdir(exist_ok=True)
        f.write_bytes(b"x")
        start = next(_starts)
        ids.append(db.run("""INSERT INTO recordings(number, title, subtitle, start, stop, status, file, rule_id)
                             VALUES (8, 'Show', ?, ?, ?, 'done', ?, ?)""", (f"Ep {i}", start, start + 5, str(f), rid)))
    return rid, ids


def _left(rid):
    return [r["subtitle"] for r in db.rows("SELECT subtitle FROM recordings WHERE rule_id=? ORDER BY start", (rid,))]


def test_keep_last_deletes_the_oldest_and_their_files(tmp_path):
    rid, ids = _series(tmp_path, 5, keep_last=2)
    files = [db.one("SELECT file FROM recordings WHERE id=?", (i,))["file"] for i in ids]
    assert dvr.prune() == 3
    assert _left(rid) == ["Ep 3", "Ep 4"]
    assert [Path(f).exists() for f in files] == [False, False, False, True, True]
    assert dvr.prune() == 0


def test_no_retention_keeps_everything(tmp_path):
    rid, _ = _series(tmp_path, 4)
    assert dvr.prune() == 0
    assert len(_left(rid)) == 4


def test_scheduled_and_failed_recordings_are_not_counted_or_deleted(tmp_path):
    rid, _ = _series(tmp_path, 2, keep_last=1)
    db.run("INSERT INTO recordings(number, title, start, stop, status, rule_id) VALUES (8, 'Show', ?, ?, 'scheduled', ?)",
           (10**7, 10**7 + 5, rid))
    db.run("INSERT INTO recordings(number, title, start, stop, status, rule_id) VALUES (8, 'Show', ?, ?, 'failed', ?)",
           (10**7 + 10, 10**7 + 15, rid))
    assert dvr.prune() == 1
    left = db.rows("SELECT status, subtitle FROM recordings WHERE rule_id=? ORDER BY start", (rid,))
    assert [(r["status"], r["subtitle"]) for r in left] == [("done", "Ep 1"), ("scheduled", None), ("failed", None)]


def test_watched_recordings_go_after_the_days_set(tmp_path):
    rid, ids = _series(tmp_path, 3, watched_days=7)
    now = int(time.time())
    db.run("UPDATE recordings SET watched=1, watched_at=? WHERE id=?", (now - 8 * 86400, ids[0]))  # watched 8 days ago
    db.run("UPDATE recordings SET watched=1, watched_at=? WHERE id=?", (now - 2 * 86400, ids[1]))  # 2 days ago
    db.run("UPDATE recordings SET watched=0, watched_at=? WHERE id=?", (now - 30 * 86400, ids[2]))  # started, not finished
    assert dvr.prune() == 1
    assert _left(rid) == ["Ep 1", "Ep 2"]


def test_a_recording_being_played_is_left_alone(tmp_path):
    rid, ids = _series(tmp_path, 3, keep_last=1)
    db.run("UPDATE recordings SET position=60, watched_at=? WHERE id=?", (int(time.time()) - 30, ids[0]))
    assert dvr.prune() == 1
    assert _left(rid) == ["Ep 0", "Ep 2"]


def test_the_show_folder_goes_with_its_last_recording(tmp_path, monkeypatch):
    monkeypatch.setattr(dvr, "rec_dir", lambda: tmp_path)
    rid, _ = _series(tmp_path, 2, watched_days=1)
    db.run("UPDATE recordings SET watched=1, watched_at=1 WHERE rule_id=?", (rid,))
    assert dvr.prune() == 2
    assert not (tmp_path / "Show").exists() and tmp_path.exists()


def test_a_finished_series_recording_prunes_its_rule(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(dvr.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1))  # no ffmpeg: keeps the .ts
    rid, _ = _series(tmp_path, 2, keep_last=2)
    start = next(_starts) + 10**6
    new = db.run("INSERT INTO recordings(number, title, subtitle, start, stop, status, rule_id) VALUES (8, 'Show', 'Ep 2', ?, ?, 'recording', ?)",
                 (start, start + 5, rid))
    (tmp_path / "Show - Ep 2.ts").write_bytes(b"x" * (dvr.MIN_KEEP + 1))
    dvr._finish_file(new, tmp_path / "Show - Ep 2")
    assert _left(rid) == ["Ep 1", "Ep 2"]


def test_retention_api_saves_and_prunes(tmp_path):
    from fastapi.testclient import TestClient
    from tunerbox import api
    rid, _ = _series(tmp_path, 4)
    c = TestClient(api.app)
    r = c.post(f"/api/rules/{rid}", json={"keep_last": 3})
    assert r.status_code == 200 and r.json()["deleted"] == 1 and r.json()["keep_last"] == 3
    r = c.post(f"/api/rules/{rid}", json={"watched_days": 7})          # keep_last left as it was
    assert r.json()["keep_last"] == 3 and r.json()["watched_days"] == 7
    assert {"keep_last": 3, "watched_days": 7}.items() <= c.get("/api/rules").json()[0].items()
    assert c.post("/api/rules/9999", json={"keep_last": 1}).status_code == 404


def test_retention_preview_counts_without_deleting(tmp_path):
    from fastapi.testclient import TestClient
    from tunerbox import api
    rid, ids = _series(tmp_path, 4, keep_last=3)
    db.run("UPDATE recordings SET watched=1, watched_at=1 WHERE id=?", (ids[3],))     # the newest, watched long ago
    c = TestClient(api.app)
    assert c.get(f"/api/rules/{rid}/retention", params={"keep_last": 1}).json() == {"deleted": 3}
    assert c.get(f"/api/rules/{rid}/retention", params={"watched_days": 7}).json() == {"deleted": 2}  # + keep_last 3's one
    assert c.get(f"/api/rules/{rid}/retention").json() == {"deleted": 1}                # as it's set now
    assert len(_left(rid)) == 4                                                        # nothing deleted
    assert db.one("SELECT keep_last, watched_days FROM rules WHERE id=?", (rid,)) == {"keep_last": 3, "watched_days": 0}
    assert c.get("/api/rules/9999/retention").status_code == 404


# ------------------------------------------------------------------ what's recorded for a program (the TV's Record dialog)
def test_for_program_says_what_is_recording(tmp_path):
    from fastapi.testclient import TestClient
    from tunerbox import api
    sid = db.run("INSERT INTO sources(name, type, url) VALUES ('Provider', 'm3u', 'http://x')")
    rid = db.run("INSERT INTO rules(title, number, new_only, keep_last) VALUES ('Show', 8, 1, 5)")
    now = int(time.time())
    base = tmp_path / "Show - Pilot"
    (tmp_path / "Show - Pilot.ts").write_bytes(b"x" * 3000)
    rec = db.run("""INSERT INTO recordings(number, title, subtitle, start, stop, status, file, rule_id)
                    VALUES (8, 'Show', 'Pilot', ?, ?, 'recording', ?, ?)""", (now - 600, now + 1200, str(base) + ".mp4", rid))

    class Sub:
        class tuner:
            source_id = sid
    dvr._active[rec] = Sub()
    try:
        d = TestClient(api.app).get(f"/api/recordings/for-program/8/{now - 600}", params={"stop": now + 1200, "title": "Show"}).json()
    finally:
        dvr._active.pop(rec, None)
    r = d["recording"]
    assert (r["id"], r["status"], r["size"], r["playlist"]) == (rec, "recording", 3000, "Provider")
    assert r["rec_stop"] == now + 1200 + 180 and r["rec_start"] == now - 600 - 60
    assert (d["rule"]["id"], d["rule"]["keep_last"], d["rule"]["new_only"]) == (rid, 5, 1)


def test_for_program_finds_an_overlapping_manual_recording_and_a_rule_with_no_recording():
    now = int(time.time())
    rec = db.run("INSERT INTO recordings(number, title, start, stop, status) VALUES (8, '8 manual', ?, ?, 'scheduled')",
                 (now + 600, now + 4000))
    assert dvr.for_program(8, now, now + 3600, "News")["recording"]["id"] == rec      # starts partway through the show
    assert dvr.for_program(8, now, None, "News")["recording"] is None                 # no stop: only the exact start
    assert dvr.for_program(9, now, now + 3600, "News") == {"recording": None, "rule": None}
    rid = db.run("INSERT INTO rules(title, number) VALUES ('news', NULL)")
    assert dvr.for_program(9, now, now + 3600, "News")["rule"]["id"] == rid          # any-channel rule, any case


def test_for_program_leaves_out_failed_and_fileless_recordings():
    now = int(time.time())
    db.run("INSERT INTO recordings(number, title, start, stop, status, error) VALUES (8, 'Show', ?, ?, 'failed', 'No data')",
           (now, now + 1800))
    db.run("INSERT INTO recordings(number, title, start, stop, status) VALUES (8, 'Show', ?, ?, 'cancelled')",
           (now + 1, now + 1800))
    assert dvr.for_program(8, now, now + 1800, "Show")["recording"] is None


def _flaky_feed(monkeypatch, tmp_path, good_run, drops):
    """A recording on one feed that drops `drops` times, then is cancelled. Returns how many captures ran."""
    from tunerbox import tuner
    _limited(1)
    rid = _sched(10, "Game", -1.5, hours=3)
    rec = db.one("SELECT * FROM recordings WHERE id=?", (rid,))
    db.run("UPDATE recordings SET status='recording' WHERE id=?", (rid,))
    captures = []

    class Sub:
        tuner = type("T", (), {"error": lambda self: "dropped"})()

        def close(self, wait=True):
            pass

    def capture(*a_):
        captures.append(1)
        if len(captures) > drops:
            dvr._active.pop(rid, None)          # cancelled
    monkeypatch.setattr(tuner, "join", lambda *a_, **k: Sub())
    monkeypatch.setattr(dvr, "_capture", capture)
    monkeypatch.setattr(dvr, "_finish_file", lambda *a_, **k: None)
    monkeypatch.setattr(dvr.time, "sleep", lambda s: None)
    monkeypatch.setattr(dvr, "GOOD_RUN", good_run)
    dvr._record(rec, guide.stream_rows(["k10"]), tmp_path / "Game")
    return len(captures)


def test_a_feed_that_keeps_failing_at_once_still_runs_out_of_retries(monkeypatch, tmp_path):
    assert _flaky_feed(monkeypatch, tmp_path, good_run=10 ** 9, drops=10) == 3       # one feed: 3 tries


def test_a_long_recording_survives_dropouts_spread_through_it(monkeypatch, tmp_path):
    # every capture ran a while before dropping: each dropout gets a full set of retries again
    assert _flaky_feed(monkeypatch, tmp_path, good_run=0, drops=10) == 11
