"""Record, Stop, then Record again on a show that's still on (dvr.record_program): the stopped recording is
picked up again, adding the rest to what it has, instead of the second Record doing nothing (each show has
one recording: UNIQUE number, start)."""
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tunerbox import api, config, db, dvr, guide


@pytest.fixture
def show(monkeypatch, tmp_path):
    """Channel 8 with a show on now; recordings go to tmp_path and never really start ffmpeg."""
    config.update({"recordings_dir": str(tmp_path)})
    monkeypatch.setattr(dvr, "_record", lambda *a, **k: None)
    monkeypatch.setattr(dvr, "_free_bytes", lambda: 10**12)
    sid = db.run("INSERT INTO sources(name, type, url) VALUES ('p', 'm3u', 'http://x')")
    db.run("INSERT INTO streams(key, source_id, name, url) VALUES ('k8', ?, 'WOOD', 'http://s/8')", (sid,))
    db.run("INSERT INTO lineup(number, name) VALUES (8, 'WOOD')")
    db.run("INSERT INTO mappings(number, stream_key, mode) VALUES (8, 'k8', 'manual')")
    now = int(time.time())
    db.run("INSERT INTO programs(channel, start, stop, title, subtitle) VALUES ('gn:8', ?, ?, 'Show', 'Pilot')",
           (now - 600, now + 1200))
    guide.invalidate()
    yield {"start": now - 600, "stop": now + 1200, "dir": tmp_path}
    settle()
    dvr._busy.clear()


def settle(secs=5):
    """Wait for capture and resume threads (the request no longer waits for them)."""
    end = time.time() + secs
    while time.time() < end and (dvr._busy or any(t.name == "dvr-resume" for t in threading.enumerate())):
        time.sleep(0.05)


def stopped(show, status="cancelled", file=True):
    """The show's recording, stopped partway with an MP4 of what it got."""
    rec = dvr.schedule_program(8, show["start"])
    mp4 = Path(str(dvr._base(rec)) + ".mp4")
    if file:
        mp4.parent.mkdir(parents=True, exist_ok=True)
        mp4.write_bytes(b"m" * 1000)
    db.run("UPDATE recordings SET status=?, file=?, error='x' WHERE id=?", (status, str(mp4) if file else "", rec["id"]))
    return rec["id"], mp4


def fake_ffmpeg(monkeypatch, ok=True):
    """ffmpeg turning the MP4 back into the capture file (the last argument)."""
    calls = []

    class Done:
        returncode = 0 if ok else 1

    def run(cmd, **kw):
        calls.append(cmd)
        if ok:
            Path(cmd[-1]).write_bytes(b"t" * 1000)
        return Done()
    monkeypatch.setattr(dvr.subprocess, "run", run)
    return calls


def test_record_again_after_stop_resumes_it(show, monkeypatch):
    rid, mp4 = stopped(show)
    calls = fake_ffmpeg(monkeypatch)
    c = TestClient(api.app)
    assert c.post("/api/recordings", json={"number": 8, "start": show["start"]}).status_code == 200
    settle()
    row = db.one("SELECT status, error FROM recordings WHERE id=?", (rid,))
    assert (row["status"], row["error"]) == ("recording", "")
    # what it had went back into the capture file, which the recording now adds to
    assert calls and calls[0][-1].endswith(".ts") and "mpegts" in calls[0]
    assert not mp4.exists() and Path(str(mp4)[:-4] + ".ts").exists()
    # the TV's Record dialog and the guide see it recording again
    d = c.get(f"/api/recordings/for-program/8/{show['start']}", params={"stop": show["stop"], "title": "Show"}).json()
    assert d["recording"]["status"] == "recording"
    g = c.get("/api/guide", params={"start": show["start"] - 60, "stop": show["stop"]}).json()
    assert [p["rec"] for p in g["8"]] == ["recording"]


def test_a_failed_recording_can_be_recorded_again(show, monkeypatch):
    rid, _ = stopped(show, status="failed", file=False)
    fake_ffmpeg(monkeypatch)
    TestClient(api.app).post("/api/recordings", json={"number": 8, "start": show["start"]})
    assert db.one("SELECT status FROM recordings WHERE id=?", (rid,))["status"] == "recording"


def test_what_was_recorded_is_kept_if_it_cant_be_added_to(show, monkeypatch):
    # ffmpeg can't read the stopped part back: it stays a recording of its own (its file, in the list, deletable),
    # and the rest of the show is recorded as another one
    rid, mp4 = stopped(show)
    fake_ffmpeg(monkeypatch, ok=False)
    TestClient(api.app).post("/api/recordings", json={"number": 8, "start": show["start"]})
    settle()
    part1 = db.one("SELECT status, file FROM recordings WHERE id=?", (rid,))
    assert part1 == {"status": "cancelled", "file": str(mp4)} and mp4.exists()
    rest = db.rows("SELECT * FROM recordings WHERE id!=?", (rid,))
    assert len(rest) == 1 and rest[0]["status"] == "recording" and rest[0]["subtitle"] == "Pilot (continued)"
    assert rest[0]["stop"] == show["stop"] and rest[0]["start"] > show["start"]
    # the Record dialog shows the part that's recording, and Record again doesn't start a second one
    assert dvr.for_program(8, show["start"], show["stop"], "Show")["recording"]["id"] == rest[0]["id"]
    assert dvr.record_program(8, show["start"])["status"] == "cancelled"


def test_a_stopped_part_still_being_finished_is_left_alone(show, monkeypatch):
    rid, mp4 = stopped(show)
    calls = fake_ffmpeg(monkeypatch)
    dvr._busy.add(rid)
    monkeypatch.setattr(dvr, "RESUME_WAIT", 0.3)               # the wait runs out
    t0 = time.time()
    rec = dvr.record_program(8, show["start"])
    assert time.time() - t0 < 0.2                               # the request doesn't wait for it
    settle()
    assert rec["status"] == "cancelled" and not calls and mp4.exists()
    assert db.one("SELECT status FROM recordings WHERE id=?", (rid,))["status"] == "cancelled"


def test_it_resumes_once_the_stopped_part_is_finished(show, monkeypatch):
    rid, mp4 = stopped(show)
    calls = fake_ffmpeg(monkeypatch)
    dvr._busy.add(rid)
    c = TestClient(api.app)
    t0 = time.time()
    assert c.post("/api/recordings", json={"number": 8, "start": show["start"]}).status_code == 200
    assert time.time() - t0 < 1                                 # returns straight away
    assert db.one("SELECT status FROM recordings WHERE id=?", (rid,))["status"] == "cancelled"
    dvr._busy.discard(rid)                                      # the stopped part's MP4 is made
    settle()
    assert db.one("SELECT status FROM recordings WHERE id=?", (rid,))["status"] == "recording"
    assert calls and not mp4.exists()


def test_stopped_again_while_it_is_being_put_back_makes_the_mp4(show, monkeypatch):
    rid, mp4 = stopped(show)
    finished = []
    monkeypatch.setattr(dvr, "_finish_file", lambda i, base, cancelled=False, **k: finished.append((i, cancelled)))

    class Done:
        returncode = 0

    def run(cmd, **kw):                                         # Stop pressed while ffmpeg runs
        Path(cmd[-1]).write_bytes(b"t" * 1000)
        dvr.cancel(rid)
        return Done()
    monkeypatch.setattr(dvr.subprocess, "run", run)
    monkeypatch.setattr(dvr, "_record", lambda *a, **k: pytest.fail("recorded after being stopped"))
    dvr.record_program(8, show["start"])
    dvr.tick()
    settle()
    assert finished == [(rid, True)]


def test_a_show_that_has_ended_is_not_resumed(show, monkeypatch):
    rid, mp4 = stopped(show)
    calls = fake_ffmpeg(monkeypatch)
    monkeypatch.setattr(dvr.time, "time", lambda: show["stop"] + 3600)
    assert dvr.record_program(8, show["start"])["status"] == "cancelled"
    assert not calls and mp4.exists()


def test_a_show_in_its_after_padding_is_not_resumed(show, monkeypatch):
    # past its end time but inside dvr_pad_after: tick() would mark a resumed one "Missed"
    rid, mp4 = stopped(show)
    calls = fake_ffmpeg(monkeypatch)
    monkeypatch.setattr(dvr.time, "time", lambda: show["stop"] + 60)
    assert dvr.record_program(8, show["start"])["status"] == "cancelled"
    assert not calls and mp4.exists()


def test_series_rules_leave_a_stopped_episode_stopped(show):
    rid, _ = stopped(show)
    dvr.add_rule("Show", 8)
    assert db.one("SELECT status FROM recordings WHERE id=?", (rid,))["status"] == "cancelled"


def test_a_resume_that_cant_even_start_ffmpeg_is_not_left_recording(show, monkeypatch):
    # ffmpeg missing (or the MP4 open on Windows) raises in the capture thread: the recording goes back to
    # stopped, keeping what it had, rather than showing "recording" with nothing capturing
    rid, mp4 = stopped(show)

    def boom(cmd, **kw):
        raise OSError("ffmpeg not found")
    monkeypatch.setattr(dvr.subprocess, "run", boom)
    assert TestClient(api.app).post("/api/recordings", json={"number": 8, "start": show["start"]}).status_code == 200
    settle()
    row = db.one("SELECT status, file, error FROM recordings WHERE id=?", (rid,))
    assert row["status"] == "cancelled" and row["file"] == str(mp4) and "ffmpeg not found" in row["error"]
    assert mp4.exists() and rid not in dvr._busy
