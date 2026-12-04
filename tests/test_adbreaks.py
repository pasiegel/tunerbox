"""Commercials found and removed on request (adbreaks.py; Setup › DVR › Commercials…), and a recording's
Download button. The real-ffmpeg tests make a short recording: the show with a logo in its corner, an ad
without one, and a black, silent second either side of the ad."""
import json
import shutil
from pathlib import Path
import subprocess
import time
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from tunerbox import adbreaks, api, db, streaming

HAS_FFMPEG = bool(shutil.which(streaming.ffmpeg_bin()) or shutil.which("ffmpeg"))
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="needs ffmpeg")
SHOW, AD = 70, 65               # seconds: show, black, ad, black, show
AD_START, AD_END = SHOW, SHOW + 1 + AD + 1


# ------------------------------------------------------------------ the parts, without ffmpeg
def test_runs_without_the_logo_a_minute_or_more_are_breaks():
    times = list(range(0, 300, 2))
    shown = [not (100 <= t < 190 or 230 <= t < 250 or 260 <= t < 270) for t in times]
    # 100-190: a break; 230-250 and 260-270 are short, though 10 s apart they'd join (not under MERGE_GAP)
    assert adbreaks.logo_breaks(times, shown, 300) == [[100.0, 190.0]]
    shown = [not (100 <= t < 140 or 146 <= t < 190) for t in times]       # a 6 s glimpse of the logo: one break
    assert adbreaks.logo_breaks(times, shown, 300) == [[100.0, 190.0]]
    shown = [t < 200 for t in times]                                     # no logo to the end: the break runs to it
    assert adbreaks.logo_breaks(times, shown, 300) == [[200.0, 300.0]]


def test_edges_move_to_a_black_silent_frame_first():
    black = [(98.0, 99.0), (104.0, 104.2)]
    silent = [(97.9, 99.1)]
    assert adbreaks.snap(103, black, silent, end=False) == 98.0      # the quiet black frame, though another is nearer
    assert adbreaks.snap(103, black, silent, end=True) == 99.0       # a break's end is where the black ends
    assert adbreaks.snap(103, [(104.0, 104.2)], [], end=False) == 104.0   # else the nearest black frame
    assert adbreaks.snap(103, [], [(110.0, 111.0)], end=True) == 111.0    # or silence
    # nothing near it: the logo was just hard to see (a bright scene), so it isn't a break
    assert adbreaks.snap(103, [(150.0, 151.0)], [(10.0, 11.0)], end=False) is None


def test_cuts_are_tidied_and_the_rest_kept():
    assert adbreaks.tidy([[50, 80], [10, 20], [70, 90], [100, 100.5], [-5, 3]], 95) == [[0.0, 3.0], [10.0, 20.0], [50.0, 90.0]]
    assert adbreaks.keep_parts([[10, 20], [50, 95]], 95) == [[0.0, 10.0], [20.0, 50.0]]
    assert adbreaks.keep_parts([[0, 30]], 100) == [[30.0, 100.0]]
    assert adbreaks.keep_parts([[0, 100]], 100) == []


def test_the_new_copy_goes_next_to_the_recording():
    p = adbreaks.new_name("/rec/Mr. Robot/Mr. Robot - S01E02 (2026-11-09 2000).mp4")
    assert p.name == "Mr. Robot - S01E02 (2026-11-09 2000) (no commercials).mp4"
    # done again on that copy: a name of its own, never the file it's made from (nor "(no commercials)" twice)
    assert adbreaks.new_name(p).name == "Mr. Robot - S01E02 (2026-11-09 2000) (no commercials 2).mp4"
    two = p.with_name("Mr. Robot - S01E02 (2026-11-09 2000) (no commercials 2).mp4")
    assert adbreaks.new_name(two).name == p.name                          # (no file there: the plain name)
    assert adbreaks.new_name("/rec/Old.ts").name == "Old (no commercials).mp4"


def test_the_new_copy_never_writes_over_a_file(tmp_path):
    (tmp_path / "Show (no commercials).mp4").write_bytes(b"kept")       # e.g. an earlier copy, kept by hand
    assert adbreaks.new_name(tmp_path / "Show.mp4").name == "Show (no commercials 2).mp4"


def test_the_cut_command_joins_the_kept_parts(monkeypatch):
    monkeypatch.setattr(adbreaks, "_encoder", {streaming.ffmpeg_bin(): "libx264"})
    cmd = adbreaks.cut_cmd("in.mp4", "out.mp4", [[0, 10], [20, 30.5]], 5_000_000)
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "trim=0.000:10.000" in graph and "atrim=20.000:30.500" in graph and "concat=n=2:v=1:a=1[v][a]" in graph
    assert cmd[cmd.index("-c:v") + 1] == "libx264" and cmd[-1] == "out.mp4"


def test_ffmpeg_runs_behind_live_tv(monkeypatch):
    seen = {}

    class P:
        def __init__(self, cmd, **kw):
            seen.update(cmd=cmd, **kw)
    monkeypatch.setattr(adbreaks.subprocess, "Popen", P)
    monkeypatch.setattr(adbreaks, "_encoder", {streaming.ffmpeg_bin(): "libx264"})      # no encoder test run
    adbreaks._popen(["ffmpeg", "-i", "x"])
    if adbreaks.os.name == "nt":
        assert seen["creationflags"] & adbreaks.subprocess.BELOW_NORMAL_PRIORITY_CLASS
    elif shutil.which("nice"):
        assert seen["cmd"][:3] == ["nice", "-n", "10"]
    assert 2 <= adbreaks.threads() <= max(2, adbreaks.os.cpu_count() or 2)
    cmd = adbreaks.cut_cmd("in.mp4", "out.mp4", [[0, 10]], 5_000_000)
    assert cmd.count("-threads") == 2 and "-filter_complex_threads" in cmd


def test_a_removal_needs_room_for_the_new_copy(tmp_path, monkeypatch):
    f = tmp_path / "rec.mp4"
    f.write_bytes(b"x" * 1000)
    # a quarter cut out: three quarters of the file, plus the margin recordings keep
    assert adbreaks.space_needed(f, [[0, 25]], 100) == 750 + adbreaks.FREE_MARGIN
    usage = type("U", (), {"free": adbreaks.FREE_MARGIN + 700})
    monkeypatch.setattr(adbreaks.shutil, "disk_usage", lambda p: usage)
    with pytest.raises(ValueError, match="Not enough disk space"):
        adbreaks.check_space(f, [[0, 25]], 100)
    usage.free = adbreaks.FREE_MARGIN + 800
    adbreaks.check_space(f, [[0, 25]], 100)
    rid = _rec(tmp_path, name="full.mp4", duration=100)
    usage.free = 10
    r = TestClient(api.app).post(f"/api/recordings/{rid}/commercials/remove", json={"cuts": [[0, 25]]})
    assert r.status_code == 409 and "Not enough disk space" in r.json()["detail"]


# ------------------------------------------------------------------ the API, without ffmpeg
def _rec(tmp_path, status="done", name="Show (2026-12-04 1000).mp4", data=b"x" * 2000, **kw):
    f = tmp_path / name
    if data is not None:
        f.write_bytes(data)
    start = int(time.time()) - 7200 - 60 * db.one("SELECT COUNT(*) AS n FROM recordings")["n"]     # one per slot
    cols = {"number": 8, "title": "Show", "start": start, "stop": start + 3600,
            "status": status, "file": str(f), **kw}
    return db.run(f"INSERT INTO recordings({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", tuple(cols.values()))


def test_download_saves_the_file_under_its_own_name(tmp_path):
    rid = _rec(tmp_path)
    c = TestClient(api.app)
    r = c.get(f"/api/recordings/{rid}/file", params={"download": 1})
    assert r.status_code == 200 and len(r.content) == 2000
    cd = unquote(r.headers["content-disposition"])          # filename*=utf-8''Show%20(...): browsers decode it
    assert cd.startswith("attachment") and "Show (2026-12-04 1000).mp4" in cd
    assert "attachment" not in c.get(f"/api/recordings/{rid}/file").headers.get("content-disposition", "")


def test_commercials_only_for_a_finished_recording_with_its_file(tmp_path):
    c = TestClient(api.app)
    assert c.get("/api/recordings/999/commercials").status_code == 404
    assert c.post("/api/recordings/999/commercials/find").status_code == 404
    rid = _rec(tmp_path, status="scheduled")
    assert c.post(f"/api/recordings/{rid}/commercials/find").status_code == 409
    gone = _rec(tmp_path, name="gone.mp4", data=None)
    assert c.post(f"/api/recordings/{gone}/commercials/find").status_code == 409
    ok = _rec(tmp_path, name="ok.mp4")
    assert c.post(f"/api/recordings/{ok}/commercials/remove", json={"cuts": [[20, 10]]}).status_code == 400
    assert c.post(f"/api/recordings/{ok}/commercials/remove", json={"cuts": []}).status_code == 409


def test_the_breaks_found_last_time_are_kept(tmp_path):
    found = {"cuts": [[10.0, 70.0]], "logo": True, "duration": 300.0, "found": 1}
    rid = _rec(tmp_path, ad_breaks=json.dumps(found), duration=300)
    s = TestClient(api.app).get(f"/api/recordings/{rid}/commercials").json()
    assert s["found"] == found and s["job"] is None and s["removed"] is False and s["duration"] == 300
    assert TestClient(api.app).get("/api/recordings").json()[0]["ads_job"] is None


# ------------------------------------------------------------------ with real ffmpeg
@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    """A 3½-minute recording: show (logo in its corner), black and silent, ad (no logo), black and silent, show."""
    if not HAS_FFMPEG:
        pytest.skip("needs ffmpeg")
    out = tmp_path_factory.mktemp("rec") / "Test Show (2026-12-04 1000).mp4"
    size = "640x360"
    logo = "drawbox=x=560:y=300:w=56:h=36:color=white:t=4,drawbox=x=572:y=310:w=32:h=16:color=white:t=fill"
    v = [f"testsrc2=s={size}:r=30:d={SHOW},{logo}", f"color=c=black:s={size}:r=30:d=1",
         f"gradients=s={size}:r=30:d={AD}:speed=0.02", f"color=c=black:s={size}:r=30:d=1",
         f"testsrc2=s={size}:r=30:d={SHOW},{logo}"]
    a = [f"sine=f=440:r=48000:d={SHOW}", "aevalsrc=0:s=48000:d=1", f"sine=f=1000:r=48000:d={AD}",
         "aevalsrc=0:s=48000:d=1", f"sine=f=440:r=48000:d={SHOW}"]
    inputs, graph = [], []
    for i, (vs, as_) in enumerate(zip(v, a)):
        inputs += ["-f", "lavfi", "-i", vs, "-f", "lavfi", "-i", as_]
        graph.append(f"[{2 * i}:v][{2 * i + 1}:a]")
    r = subprocess.run([streaming.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", *inputs,
                        "-filter_complex", "".join(graph) + f"concat=n={len(v)}:v=1:a=1[v][a]",
                        "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "ultrafast", "-g", "30",
                        "-c:a", "aac", "-f", "mp4", str(out)], capture_output=True)
    if r.returncode:
        pytest.skip(f"this ffmpeg can't make the test recording: {r.stderr.decode()[-200:]}")
    return out


@needs_ffmpeg
def test_the_ad_is_found_to_the_black_frames(recording):
    res = adbreaks.find(recording)
    assert res["logo"] is True
    (s, e), = res["cuts"]
    assert abs(s - AD_START) < 0.3 and abs(e - AD_END) < 0.3, res


@needs_ffmpeg
def test_finding_and_removing_through_the_api(recording, tmp_path):
    src = tmp_path / recording.name
    shutil.copy(recording, src)
    rid = _rec(tmp_path, name=src.name, data=None, duration=2 * SHOW + AD + 2)
    c = TestClient(api.app)

    def wait():
        for _ in range(600):
            j = c.get(f"/api/recordings/{rid}/commercials").json()
            if j["job"]["state"] not in ("waiting", "running"):
                return j
            time.sleep(0.2)
        raise AssertionError("still working")

    assert c.post(f"/api/recordings/{rid}/commercials/find").status_code == 200
    s = wait()
    assert s["job"]["state"] == "done" and s["job"]["note"] == "1 break found"
    (cs, ce), = s["found"]["cuts"]
    assert abs(cs - AD_START) < 0.3 and abs(ce - AD_END) < 0.3
    pic = c.get(f"/api/recordings/{rid}/frame", params={"t": 10})
    assert pic.status_code == 200 and pic.content[:2] == b"\xff\xd8"

    assert c.post(f"/api/recordings/{rid}/commercials/remove", json={"cuts": [[cs, ce]]}).status_code == 200
    s = wait()
    assert s["job"]["state"] == "done", s
    row = db.one("SELECT * FROM recordings WHERE id=?", (rid,))
    assert row["file"].endswith("Test Show (2026-12-04 1000) (no commercials).mp4") and row["ads_removed"] == 1
    assert abs(row["duration"] - 2 * SHOW) <= 1 and row["ad_breaks"] == "" and row["position"] == 0
    assert not src.exists()                                             # the original is gone (not kept)
    assert c.get("/api/recordings").json()[0]["ads_removed"] == 1
    # what's left has the logo all the way through
    times, shown, _ = adbreaks.logo_track(row["file"])
    assert shown is not None and shown.mean() > 0.95


@needs_ffmpeg
def test_the_original_can_be_kept(recording, tmp_path):
    src = tmp_path / recording.name
    shutil.copy(recording, src)
    rid = _rec(tmp_path, name=src.name, data=None)
    adbreaks._do_remove(rid, db.one("SELECT * FROM recordings WHERE id=?", (rid,)), [[AD_START, AD_END]], True,
                        lambda f, step=None: None)
    kept = Path(db.one("SELECT file FROM recordings WHERE id=?", (rid,))["file"])
    assert src.exists() and kept.exists() and kept.name == "Test Show (2026-12-04 1000) (no commercials).mp4"


@needs_ffmpeg
def test_a_second_removal_keeps_the_recording(recording, tmp_path):
    """Commercials… again on a copy that had them removed (a break was missed): the newer copy gets a name of
    its own, so it isn't written over the file it's made from and then deleted as "the original"."""
    src = tmp_path / recording.name
    shutil.copy(recording, src)
    rid = _rec(tmp_path, name=src.name, data=None)
    noop = lambda f, step=None: None      # noqa: E731
    adbreaks._do_remove(rid, db.one("SELECT * FROM recordings WHERE id=?", (rid,)), [[AD_START, AD_END]], False, noop)
    first = Path(db.one("SELECT file FROM recordings WHERE id=?", (rid,))["file"])
    assert first.exists() and not src.exists()
    adbreaks._do_remove(rid, db.one("SELECT * FROM recordings WHERE id=?", (rid,)), [[10, 15]], False, noop)
    second = Path(db.one("SELECT file FROM recordings WHERE id=?", (rid,))["file"])
    assert second.exists() and second != first and not first.exists()
    assert second.name == "Test Show (2026-12-04 1000) (no commercials 2).mp4"
    assert abs(adbreaks.media.probe(str(second))[0] - (2 * SHOW - 5)) <= 1


@needs_ffmpeg
def test_a_search_can_be_stopped(recording, tmp_path):
    src = tmp_path / recording.name
    shutil.copy(recording, src)
    rid = _rec(tmp_path, name=src.name, data=None)
    c = TestClient(api.app)
    c.post(f"/api/recordings/{rid}/commercials/find")
    c.post(f"/api/recordings/{rid}/commercials/stop")
    for _ in range(300):
        j = c.get(f"/api/recordings/{rid}/commercials").json()["job"]
        if j["state"] not in ("waiting", "running"):
            break
        time.sleep(0.1)
    assert j["state"] in ("stopped", "done")       # done only if it finished before the stop got there


def test_the_bundled_font_is_served_as_a_font():
    r = TestClient(api.app).get("/static/vendor/inter/inter-latin.woff2")
    assert r.status_code == 200 and r.headers["content-type"] == "font/woff2" and r.content[:4] == b"wOF2"
