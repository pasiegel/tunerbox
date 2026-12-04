"""A recording's commercials: found and removed when asked (Setup › DVR › Commercials…), never on their own.

Finding: the channel's logo (the "bug" in a corner) is on the show and gone during the ads. Every keyframe is
read small and grey, the corners' edges are added up, and the pixels that are an edge in most of them are the
logo. A run of keyframes without it, a minute or more, is a break. The logo comes back a few seconds late or
leaves a few seconds early (keyframes are a second or two apart, a network promo carries the logo too), so each
edge is moved to the nearest black frame that's also silent (what a cut to an ad looks like), or else the nearest
black frame or silence; a run with no such edge at either end is the show, kept. A channel with no logo gets no
breaks found: the cuts can still be typed in.

Removing: the parts kept are joined into a new MP4, re-encoded so the cuts are exact to the frame (copying
would cut at keyframes, a second or two off). NVIDIA or Intel encoding is used when this ffmpeg has it and it
works, otherwise libx264, at about the recording's own bitrate. The recording then plays the new file; the old
one is deleted, or kept next to it when asked.

One find or removal runs at a time (they're heavy); others wait their turn. Nothing here runs unless asked.
Its ffmpeg runs at a lower priority (below normal on Windows, nice 10 elsewhere) with half the CPU's threads at
most, so live TV and recordings come first, and a removal only starts with room for the new copy plus the
margin recordings keep.
"""
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import numpy as np

from . import db, media
from .streaming import NO_WINDOW, ffmpeg_bin, kill

log = logging.getLogger("tunerbox.adbreaks")

W, H = 480, 270             # keyframes are read this small
CORNER = 0.25               # where a logo can be: a quarter of the width and height in from each corner
EDGE = 40                   # a grey step at least this big between neighbouring pixels is an edge
LOGO_PIX = 0.5              # a pixel that's an edge in at least half the keyframes belongs to the logo
LOGO_MIN = 30               # fewer logo pixels than this: no logo to go by
LOGO_ON = 0.5               # a keyframe with at least half the logo's edges shows it
MERGE_GAP = 10              # logo seen for less than this inside a break: still the break
MIN_BREAK = 60              # shorter runs without the logo are the show (a dark scene, the titles)
SNAP_STRONG = 30            # how far an edge may move to a black frame that's also silent
SNAP_WEAK = 15              # ... to a black frame or a silence
MIN_CUT = 1.0               # cuts shorter than this are left out
FREE_MARGIN = 2_000_000_000  # left free besides the new copy (as recordings keep: dvr.MIN_FREE_START)
SILENCE = "silencedetect=n=-45dB:d=0.3"
LOW = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
BLACK = "blackdetect=d=0.1:pix_th=0.10"

_jobs = {}                  # recording id -> {"kind", "state", "step", "progress", "error", "note"}
_procs = {}                 # recording id -> the ffmpeg it's running, so it can be stopped
_stop = {}                  # recording id -> threading.Event
_lock = threading.Lock()
_turn = threading.Lock()    # one heavy job at a time


class Stopped(Exception):
    pass


# ------------------------------------------------------------------ ffmpeg, behind live TV
def threads():
    """How many threads an ffmpeg here may use: half the CPU's, at least 2."""
    return max(2, (os.cpu_count() or 2) // 2)


def _popen(cmd, **kw):
    """ffmpeg started at a lower priority than live TV's: below normal on Windows, nice 10 elsewhere."""
    if os.name != "nt" and shutil.which("nice"):
        cmd = ["nice", "-n", "10", *cmd]            # nice execs ffmpeg: the same process, so kill() still reaches it
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW | LOW, **kw)


# ------------------------------------------------------------------ finding
def _run(cmd, rid=None, **kw):
    """Run ffmpeg, stoppable through rid; -> (returncode, stderr text)."""
    p = _popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **kw)
    if rid is not None:
        _procs[rid] = p
    try:
        err = p.stderr.read().decode("utf-8", "replace")
        p.wait()
    finally:
        _procs.pop(rid, None)
    _check(rid)
    return p.returncode, err


def _check(rid):
    ev = _stop.get(rid)
    if ev is not None and ev.is_set():
        raise Stopped()


def logo_track(path, duration=0.0, rid=None, progress=lambda f: None):
    """(keyframe times, logo shown at each, logo pixels found). Shown is None with no logo to go by."""
    bh, bw = int(H * CORNER), int(W * CORNER)
    size = W * H
    with tempfile.TemporaryFile() as errf:
        p = _popen([ffmpeg_bin(), "-hide_banner", "-nostats", "-nostdin", "-threads", str(threads()), "-skip_frame", "nokey",
                    "-i", str(path), "-an", "-sn", "-dn", "-vf", f"scale={W}:{H},format=gray,showinfo", "-fps_mode", "passthrough",
                    "-f", "rawvideo", "-"], stdout=subprocess.PIPE, stderr=errf)
        if rid is not None:
            _procs[rid] = p
        packed, counts, n = [], None, 0
        try:
            while True:
                buf = p.stdout.read(size * 64)
                k = len(buf) // size
                if k:
                    fr = np.frombuffer(buf[:k * size], np.uint8).reshape(k, H, W)
                    c = np.stack([fr[:, :bh, :bw], fr[:, :bh, -bw:], fr[:, -bh:, :bw], fr[:, -bh:, -bw:]], axis=1).astype(np.int16)
                    ex = np.abs(np.diff(c, axis=3))[:, :, :-1, :]
                    ey = np.abs(np.diff(c, axis=2))[:, :, :, :-1]
                    e = (np.maximum(ex, ey) > EDGE).reshape(k, -1)
                    counts = e.sum(axis=0, dtype=np.int32) if counts is None else counts + e.sum(axis=0, dtype=np.int32)
                    packed.append(np.packbits(e, axis=1))
                    n += k
                    if duration and n % 256 < k:
                        errf.seek(0, os.SEEK_END)
                        errf.seek(max(0, errf.tell() - 4096))
                        last = re.findall(rb"pts_time:\s*([\d.]+)", errf.read())
                        if last:
                            progress(min(1.0, float(last[-1]) / duration))
                _check(rid)
                if len(buf) < size * 64:
                    break
            p.wait()
        finally:
            kill(p)
            _procs.pop(rid, None)
        _check(rid)
        errf.seek(0)
        times = np.array([float(x) for x in re.findall(rb"pts_time:\s*([\d.]+)", errf.read())])
    n = min(n, len(times))
    if not n:
        return times[:0], None, 0
    mask = counts >= LOGO_PIX * n
    pixels = int(mask.sum())
    if pixels < LOGO_MIN:
        return times[:n], None, pixels
    # scored a chunk at a time: unpacked all at once it'd be ~30 KB a keyframe (100 MB+ an hour)
    shown = np.concatenate([np.unpackbits(c, axis=1, count=counts.size)[:, mask].mean(axis=1) >= LOGO_ON
                            for c in packed])[:n]
    return times[:n], shown, pixels


def logo_breaks(times, shown, duration):
    """[[start, end]] of runs without the logo, MIN_BREAK or longer (gaps under MERGE_GAP joined)."""
    spans, start = [], None
    for i, on in enumerate(shown):
        if not on and start is None:
            start = i
        elif on and start is not None:
            spans.append([float(times[start]), float(times[i])])
            start = None
    if start is not None:
        spans.append([float(times[start]), float(max(duration, times[-1]))])
    merged = []
    for s in spans:
        if merged and s[0] - merged[-1][1] < MERGE_GAP:
            merged[-1][1] = s[1]
        else:
            merged.append(s)
    return [s for s in merged if s[1] - s[0] >= MIN_BREAK]


def silences(path, rid=None):
    """[(start, end)] of the recording's silences."""
    _, err = _run([ffmpeg_bin(), "-hide_banner", "-nostats", "-nostdin", "-threads", str(threads()), "-i", str(path), "-vn", "-sn", "-dn",
                   "-af", SILENCE, "-f", "null", "-"], rid)
    out, start = [], None
    for m in re.finditer(r"silence_(start|end): (-?[\d.]+)", err):
        if m.group(1) == "start":
            start = float(m.group(2))
        elif start is not None:
            out.append((start, float(m.group(2))))
            start = None
    return out


def blacks(path, at, length, rid=None):
    """[(start, end)] of black frames between at and at + length."""
    at = max(0.0, at)
    _, err = _run([ffmpeg_bin(), "-hide_banner", "-nostats", "-nostdin", "-threads", str(threads()), "-ss", f"{at:.3f}", "-t", f"{length:.3f}",
                   "-i", str(path), "-an", "-sn", "-dn", "-vf", f"scale=320:-2,{BLACK}", "-f", "null", "-"], rid)
    return [(at + float(a), at + float(b))
            for a, b in re.findall(r"black_start:(-?[\d.]+) black_end:(-?[\d.]+)", err)]


def snap(t, black, silent, end):
    """The edge at t moved to the nearest black frame that's also silent (SNAP_STRONG), else the nearest black
    frame or silence (SNAP_WEAK); a break's start goes to where that begins, its end to where it ends.
    None when there's neither near it: a cut to an ad always has one, so that's the show (a bright scene
    where a white logo can't be told from the wall behind it)."""
    def quiet(b):
        return any(s0 - 0.5 <= b[1] and s1 + 0.5 >= b[0] for s0, s1 in silent)
    edge = (lambda iv: iv[1]) if end else (lambda iv: iv[0])
    for cands, win in (([edge(b) for b in black if quiet(b)], SNAP_STRONG), ([edge(b) for b in black], SNAP_WEAK),
                       ([edge(s) for s in silent], SNAP_WEAK)):
        near = [c for c in cands if abs(c - t) <= win]
        if near:
            return min(near, key=lambda c: abs(c - t))
    return None


def find(path, rid=None, progress=lambda f, step: None):
    """{"cuts": [[start, end]], "logo": bool, "duration"} for a recording's file."""
    duration = media.probe(str(path))[0]
    progress(0.0, "Looking for the channel's logo")
    times, shown, _ = logo_track(path, duration, rid, lambda f: progress(f * 0.75, "Looking for the channel's logo"))
    if shown is None:
        return {"cuts": [], "logo": False, "duration": duration}
    spans = logo_breaks(times, shown, duration)
    progress(0.75, "Listening for the quiet between ads")
    silent = silences(path, rid)
    cuts = []
    for i, (s, e) in enumerate(spans):
        progress(0.85 + 0.15 * i / max(1, len(spans)), "Finding the exact edges")
        bs = blacks(path, s - SNAP_STRONG - 1, 2 * SNAP_STRONG + 2, rid)
        be = blacks(path, e - SNAP_STRONG - 1, 2 * SNAP_STRONG + 2, rid) if e < duration - 1 else []
        start = snap(s, bs, silent, end=False)
        stop = snap(e, be, silent, end=True) if e < duration - 1 else duration
        if start is None or stop is None:
            continue
        if stop - start >= MIN_CUT:
            cuts.append([round(start, 2), round(min(stop, duration or stop), 2)])
    return {"cuts": tidy(cuts, duration), "logo": True, "duration": duration}


def tidy(cuts, duration=0.0):
    """Cuts sorted, inside the recording, overlapping ones joined, tiny ones left out."""
    out = []
    for s, e in sorted((max(0.0, float(s)), float(e)) for s, e in cuts):
        if duration:
            e = min(e, duration)
        if e - s < MIN_CUT:
            continue
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def keep_parts(cuts, duration):
    """The [start, end] parts left once the cuts are taken out."""
    parts, at = [], 0.0
    for s, e in tidy(cuts, duration):
        if s - at >= 0.5:
            parts.append([at, s])
        at = e
    if duration - at >= 0.5:
        parts.append([at, duration])
    return parts


# ------------------------------------------------------------------ removing
_encoder = {}


def encoder(rate):
    """ffmpeg video options for re-encoding at about `rate` bits/s: NVIDIA or Intel when it works here, else libx264."""
    exe = ffmpeg_bin()
    if exe not in _encoder:
        _encoder[exe] = "libx264"
        for name in ("h264_nvenc", "h264_qsv"):
            try:
                ok = subprocess.run([exe, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                                     "color=c=black:s=1280x720:r=30", "-frames:v", "10", "-c:v", name, "-f", "null", "-"],
                                    capture_output=True, timeout=30, creationflags=NO_WINDOW).returncode == 0
            except (OSError, subprocess.SubprocessError):
                ok = False
            if ok:
                _encoder[exe] = name
                break
        log.info("Commercials: re-encoding with %s", _encoder[exe])
    name = _encoder[exe]
    r = max(1_500_000, min(int(rate), 20_000_000))
    if name == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-b:v", str(r), "-maxrate", str(r * 3 // 2),
                "-bufsize", str(r * 2)]
    if name == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "medium", "-b:v", str(r), "-maxrate", str(r * 3 // 2), "-bufsize", str(r * 2)]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-maxrate", str(r * 3 // 2), "-bufsize", str(r * 2)]


def cut_cmd(src, out, parts, rate):
    """The ffmpeg command that joins the kept parts of src into out (an MP4)."""
    fc, joins = [], []
    for i, (s, e) in enumerate(parts):
        fc.append(f"[0:v:0]trim={s:.3f}:{e:.3f},setpts=PTS-STARTPTS[v{i}];"
                  f"[0:a:0]atrim={s:.3f}:{e:.3f},asetpts=PTS-STARTPTS[a{i}]")
        joins.append(f"[v{i}][a{i}]")
    graph = ";".join(fc) + ";" + "".join(joins) + f"concat=n={len(parts)}:v=1:a=1[v][a]"
    n = str(threads())
    return [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-threads", n, "-i", str(src),
            "-filter_complex", graph, "-filter_complex_threads", n, "-map", "[v]", "-map", "[a]", *encoder(rate), "-threads", n,
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", "-f", "mp4", str(out)]


def cut(src, out, cuts, rid=None, progress=lambda f: None):
    """Write src without the cuts to out. -> the new length in seconds."""
    src, out = Path(src), Path(out)
    duration = media.probe(str(src))[0]
    if duration < 1:
        raise RuntimeError("ffmpeg couldn't read the recording")
    parts = keep_parts(cuts, duration)
    if not parts:
        raise RuntimeError("That would cut the whole recording")
    total = sum(e - s for s, e in parts)
    rate = src.stat().st_size * 8 / duration * 0.95       # the video's share, about
    part = out.with_name(out.name + ".part")
    p = _popen(cut_cmd(src, part, parts, rate), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if rid is not None:
        _procs[rid] = p
    errs = []
    reader = threading.Thread(target=lambda: errs.append(p.stderr.read().decode("utf-8", "replace")), daemon=True)
    reader.start()
    try:
        for line in p.stdout:
            m = re.match(rb"out_time_us=(\d+)", line)
            if m:
                progress(min(1.0, int(m.group(1)) / 1e6 / total))
        p.wait()
    finally:
        kill(p)
        _procs.pop(rid, None)
        reader.join(timeout=5)
    try:
        _check(rid)
        if p.returncode != 0 or not part.exists():
            raise RuntimeError(("".join(errs).strip().splitlines() or ["ffmpeg failed"])[-1][:300])
        os.replace(part, out)
    finally:
        part.unlink(missing_ok=True)
    return total


def space_needed(src, cuts, duration):
    """Bytes a removal needs free: about the kept share of the recording, plus FREE_MARGIN."""
    size = Path(src).stat().st_size
    kept = sum(e - s for s, e in keep_parts(cuts, duration)) / duration if duration else 1.0
    return int(size * kept) + FREE_MARGIN


def check_space(src, cuts, duration):
    """ValueError when the recording's folder hasn't room for the new copy and the margin."""
    need, free = space_needed(src, cuts, duration), shutil.disk_usage(Path(src).parent).free
    if free < need:
        raise ValueError(f"Not enough disk space: removing these needs about {need / 1e9:.1f} GB free, "
                         f"and there's {free / 1e9:.1f} GB")


def new_name(path):
    """Where the copy without commercials goes: next to the recording, " (no commercials)" added. Never the
    recording itself or a file that's there already: done again on a copy (a break was missed), the copy would
    be written over the file it's made from and then deleted as the original. That one is "(no commercials 2)"."""
    p = Path(path)
    stem = p.name[:-len(p.suffix)] if p.suffix.lower() in (".mp4", ".ts") else p.name
    stem = re.sub(r" \(no commercials(?: \d+)?\)$", "", stem)
    out, n = p.with_name(stem + " (no commercials).mp4"), 2
    while out == p or out.exists():
        out, n = p.with_name(f"{stem} (no commercials {n}).mp4"), n + 1
    return out


# ------------------------------------------------------------------ jobs (one recording at a time)
def _rec(rid):
    return db.one("SELECT * FROM recordings WHERE id=?", (rid,))


def stored(rec):
    try:
        return json.loads(rec.get("ad_breaks") or "") or None
    except ValueError:
        return None


def status(rid):
    """What Setup shows: the running job (if any), the breaks found last time, and whether they're out."""
    rec = _rec(rid)
    if not rec:
        return None
    with _lock:
        job = dict(_jobs.get(rid) or {})
    return {"job": job or None, "found": stored(rec), "removed": bool(rec.get("ads_removed")),
            "duration": rec.get("duration") or 0, "file": Path(rec["file"]).name if rec.get("file") else ""}


def busy(rid):
    with _lock:
        j = _jobs.get(rid)
        return bool(j and j["state"] in ("waiting", "running"))


def _usable(rec):
    if not rec:
        raise LookupError("No such recording")
    if rec["status"] not in ("done", "cancelled") or not rec["file"] or not Path(rec["file"]).exists():
        raise ValueError("Only a finished recording with its file can have its commercials found or removed")


def start_find(rid):
    rec = _rec(rid)
    _usable(rec)
    return _start(rid, "find", lambda prog: _do_find(rid, rec, prog))


def start_remove(rid, cuts, keep_original=False):
    rec = _rec(rid)
    _usable(rec)
    cuts = tidy(cuts, rec.get("duration") or 0)
    if not cuts:
        raise ValueError("No commercials to remove")
    check_space(rec["file"], cuts, rec.get("duration") or 0)
    return _start(rid, "remove", lambda prog: _do_remove(rid, rec, cuts, keep_original, prog))


def _start(rid, kind, work):
    with _lock:
        if rid in _jobs and _jobs[rid]["state"] in ("waiting", "running"):
            raise ValueError("Already working on this recording")
        _jobs[rid] = {"kind": kind, "state": "waiting", "step": "Waiting for another recording to finish",
                      "progress": 0.0, "error": "", "note": ""}
        _stop[rid] = threading.Event()
    threading.Thread(target=_worker, args=(rid, work), name=f"ads-{kind}-{rid}", daemon=True).start()
    return status(rid)


def _set(rid, **kw):
    with _lock:
        if rid in _jobs:
            _jobs[rid].update(kw)


def _worker(rid, work):
    with _turn:
        if _stop[rid].is_set():
            _set(rid, state="stopped", step="Stopped")
            return
        _set(rid, state="running", step="Starting")
        t0 = time.monotonic()
        try:
            note = work(lambda f, step=None: _set(rid, progress=round(f, 3), **({"step": step} if step else {})))
            _set(rid, state="done", progress=1.0, step="Done", note=note or "")
            log.info("Commercials: %s for recording %s done in %.0fs", _jobs[rid]["kind"], rid, time.monotonic() - t0)
        except Stopped:
            _set(rid, state="stopped", step="Stopped")
        except Exception as e:  # noqa: BLE001 - shown in Setup
            log.exception("Commercials: recording %s", rid)
            _set(rid, state="error", step="", error=str(e) or e.__class__.__name__)


def stop(rid):
    ev = _stop.get(rid)
    if ev:
        ev.set()
    p = _procs.get(rid)
    if p:
        kill(p)
    return status(rid)


def _do_find(rid, rec, prog):
    res = find(rec["file"], rid, prog)
    res["found"] = int(time.time())
    db.run("UPDATE recordings SET ad_breaks=? WHERE id=?", (json.dumps(res), rid))
    n = len(res["cuts"])
    if not res["logo"]:
        return "No channel logo to go by, so no breaks were found. Add the cuts yourself."
    return f"{n} break{'s' if n != 1 else ''} found" if n else "No breaks found"


def _do_remove(rid, rec, cuts, keep_original, prog):
    src = Path(rec["file"])
    out = new_name(src)
    check_space(src, cuts, media.probe(str(src))[0])       # again: it may have waited its turn behind another
    prog(0.0, "Removing the commercials")
    cut(src, out, cuts, rid, lambda f: prog(f, "Removing the commercials"))
    length = media.probe(str(out))[0]
    db.run("UPDATE recordings SET file=?, duration=?, position=0, ad_breaks='', ads_removed=1 WHERE id=?",
           (str(out), int(round(length)), rid))
    gone = sum(e - s for s, e in cuts)
    note = f"Removed {round(gone / 60)} min; the recording is now {round(length / 60)} min"
    if keep_original:
        return note + f". The original is kept as {src.name}"
    try:
        src.unlink()
    except OSError as e:
        log.warning("Commercials: couldn't delete the original %s: %s", src, e)
        return note + f". The original couldn't be deleted (is it playing?): {src}"
    return note


def jobs():
    """{recording id: {"kind", "state", "progress"}} for what's waiting or running (Setup's recordings list)."""
    with _lock:
        return {rid: {k: j[k] for k in ("kind", "state", "progress")}
                for rid, j in _jobs.items() if j["state"] in ("waiting", "running")}


def frame(path, t, width=240):
    """One frame of a recording at t seconds, as a small JPEG (the pictures either side of a cut); None if
    ffmpeg can't get it."""
    width = max(80, min(int(width), 640)) // 2 * 2
    try:
        r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-nostdin", "-ss", f"{max(0.0, t):.3f}",
                            "-i", str(path), "-frames:v", "1", "-an", "-vf", f"scale={width}:-2", "-q:v", "5",
                            "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"], capture_output=True, timeout=30,
                           creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 and r.stdout[:2] == b"\xff\xd8" else None
