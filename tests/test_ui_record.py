"""The Record dialog (a show's recording settings), in a real browser: pressing Record on a show the DVR is already recording says so, with
how far it's got (size, where from, when it stops, the series rule) and Stop instead of Record; a show set to
record says when, with any conflict; a recorded one can be played; a server without
/api/recordings/for-program falls back to the guide's own `rec` flag. It has only recording things (no Watch
now, no On Demand); the show's own dialog has those and "Recording settings ›" into it. The server is mocked.

Needs Playwright (see test_ui_gamestats.py); skipped when it isn't installed."""
import json
import time

import pytest

from test_ui_multiview import BASE, FAKE_MPEGTS, WEB, browser  # noqa: F401  (browser: the shared fixture)
from tunerbox import bundle

sync_api = pytest.importorskip("playwright.sync_api")

CHANNELS = [{"number": 8, "name": "WOOD", "label": "WOOD", "mapped": True, "alts": 0, "epg": "gn:8", "logo": ""}]
T0 = int(time.time()) - 20 * 60
PROG = {"title": "The News", "subtitle": "Tonight", "start": T0, "stop": T0 + 3600}
OD_MATCH = {"id": "1:e1", "kind": "episode", "title_id": "1:s1", "title": "The News", "sub": "S1 E1", "duration": 3600, "position": 0}
RULE = {"id": 4, "title": "The News", "number": 8, "new_only": 1, "keep_last": 5, "watched_days": 0}


def recording(status, **kw):
    return {"id": 11, "number": 8, "title": "The News", "subtitle": "Tonight", "start": T0, "stop": T0 + 3600,
            "status": status, "file": "/rec/The News.mp4", "rule_id": 4, "error": "", "position": 0, "watched": 0,
            "rec_start": T0 - 60, "rec_stop": T0 + 3600 + 180, "size": 0, "playlist": "", "conflict": "", **kw}


def _bundle():
    js = bundle.tv_js()
    end = js.rindex("})();")
    return js[:end] + "window.__t = { S, tune, programDialog, recordDialog, handleKey };\n" + js[end:]


def server(info, calls):
    def handle(route):
        path = route.request.url[len(BASE):].split("?")[0]
        if path in ("/", "/index.html"):
            return route.fulfill(path=str(WEB / "index.html"), content_type="text/html")
        if path == "/static/tv.js":
            return route.fulfill(body=_bundle(), content_type="text/javascript")
        if path == "/static/vendor/mpegts.js":
            return route.fulfill(body=FAKE_MPEGTS, content_type="text/javascript")
        if path.startswith("/static/"):
            f = WEB / path[len("/static/"):]
            if f.is_file():
                return route.fulfill(path=str(f))
        if path == "/api/channels":
            return route.fulfill(body=json.dumps(CHANNELS), content_type="application/json")
        if path.startswith("/api/recordings/for-program/"):
            if info is None:                                    # an older TunerBox
                return route.fulfill(status=404, body='{"detail": "Not Found"}', content_type="application/json")
            return route.fulfill(body=json.dumps(info), content_type="application/json")
        if path.startswith("/api/vod/for-program/"):
            return route.fulfill(body=json.dumps({"match": OD_MATCH, "slot": {"start": T0, "stop": T0 + 3600}}),
                                 content_type="application/json")
        if path.startswith("/api/recordings/") and route.request.method == "DELETE":
            calls.append(path)
            return route.fulfill(body='{"ok": true}', content_type="application/json")
        if path.startswith("/api/"):
            return route.fulfill(body="{}", content_type="application/json")
        return route.fulfill(status=404, body="")
    return handle


def open_dialog(browser, info, prog=PROG, fn="recordDialog"):  # noqa: F811
    calls = []
    pg = browser.new_page(viewport={"width": 1280, "height": 720})
    pg.route("**/*", server(info, calls))
    pg.goto(BASE + "/")
    pg.wait_for_function("window.__t")
    pg.evaluate(f"""async () => {{
        const t = window.__t;
        document.querySelectorAll('#home,#dvr,#guide,#od,.screen,#welcome').forEach((e) => e.classList.add('hidden'));
        t.S.layer = [];
        t.S.channels = {json.dumps(CHANNELS)};
        t.S.byNum = new Map(t.S.channels.map((c, i) => [c.number, i]));
        t.tune(0, 0, true);                                     // the TV is on (off, any key turns it on)
        await new Promise((r) => setTimeout(r, 100));
        await t.{fn}(t.S.channels[0], {json.dumps(prog)});
    }}""")
    return pg, calls


def labels(pg):
    return pg.evaluate("[...document.querySelectorAll('#dlg-list li')].map((li) => li.textContent)")


def test_recording_now_says_so_with_its_details_and_offers_stop(browser):  # noqa: F811
    pg, calls = open_dialog(browser, {"recording": recording("recording", size=1_400_000_000, playlist="Provider"), "rule": RULE})
    sub = pg.text_content("#dlg-sub")
    assert "● RECORDING NOW · until" in sub and "min left" in sub
    assert "1.4 GB so far · from Provider" in sub
    assert "Series recording · channel 8 · new episodes only · keeps the newest 5" in sub
    got = labels(pg)
    assert "■ Stop recording (keep what's recorded)" in got
    assert "Record this episode" not in got and not any(x.startswith("Record series") for x in got)
    assert "Stop recording new episodes of The News" in got and "Series settings…" in got
    pg.click("#dlg-list li:has-text('Stop recording (keep')")
    pg.wait_for_function("document.querySelector('#dialog').classList.contains('hidden')")
    assert calls == ["/api/recordings/11"]                       # stopped, not deleted
    pg.close()


def test_waiting_for_a_connection_says_why(browser):  # noqa: F811
    err = "No connection free: Provider allows 1 connection at a time"
    pg, _ = open_dialog(browser, {"recording": recording("recording", error=err), "rule": None})
    sub = pg.text_content("#dlg-sub")
    assert "● RECORDING NOW (waiting for a connection)" in sub and f"⚠ {err}" in sub
    assert any(x.startswith("Record series") for x in labels(pg))   # no rule yet: can still make it a series
    pg.close()


def test_set_to_record_says_when_and_the_conflict(browser):  # noqa: F811
    later = {**PROG, "start": T0 + 7200, "stop": T0 + 9000}
    rec = recording("scheduled", start=later["start"], stop=later["stop"], rec_start=later["start"] - 60,
                    rec_stop=later["stop"] + 180, conflict="Overlaps Movie: Provider allows 1 connection at a time")
    pg, _ = open_dialog(browser, {"recording": rec, "rule": None}, later)
    sub = pg.text_content("#dlg-sub")
    assert "⏺ Set to record ·" in sub and "(1 min early, 3 min late)" in sub
    assert "⚠ CONFLICT: Overlaps Movie" in sub
    assert "Cancel this recording" in labels(pg)
    pg.close()


def test_a_recorded_show_can_be_played(browser):  # noqa: F811
    ended = {**PROG, "start": T0 - 7200, "stop": T0 - 3600}
    rec = recording("done", start=ended["start"], stop=ended["stop"], size=900_000_000, position=600)
    pg, _ = open_dialog(browser, {"recording": rec, "rule": None}, ended)
    assert "✓ Recorded · 900 MB · stopped at 10:00" in pg.text_content("#dlg-sub")
    assert labels(pg)[0] == "▶ Resume the recording from 10:00"
    pg.close()


def test_an_older_server_falls_back_to_the_guide_flag(browser):  # noqa: F811
    pg, _ = open_dialog(browser, None, {**PROG, "rec": "recording"})
    assert "RECORDING" not in pg.text_content("#dlg-sub")
    got = labels(pg)
    assert "Cancel this recording" in got and "Record this episode" not in got
    pg.close()
    pg, _ = open_dialog(browser, None)
    assert "Record this episode" in labels(pg)
    pg.close()


def test_record_dialog_has_no_watch_or_on_demand_entries(browser):  # noqa: F811
    pg, _ = open_dialog(browser, {"recording": None, "rule": None})
    pg.wait_for_timeout(300)                                    # On Demand's lookup would have answered by now
    got = labels(pg)
    assert pg.text_content("#dlg-title") == "⏺ The News"
    assert got == ["Record this episode", "Record series (this channel)", "Record series (new episodes, any channel)", "Close"]
    pg.close()


def test_a_movie_is_recorded_as_a_movie_not_a_series(browser):  # noqa: F811
    movie = {**PROG, "title": "Big Film", "subtitle": "", "category": "Movie", "genre": "movies"}
    pg, _ = open_dialog(browser, {"recording": None, "rule": None}, prog=movie)
    assert labels(pg) == ["Record this movie", "Close"]
    pg.close()


def test_a_movie_from_live_tv_without_a_genre_is_still_a_movie(browser):  # noqa: F811
    """Record while watching: the show comes from /api/now, which has the guide category but no `genre`."""
    movie = {**PROG, "title": "Big Film", "subtitle": "2006", "category": "Movie"}
    pg, _ = open_dialog(browser, {"recording": None, "rule": None}, prog=movie)
    assert labels(pg) == ["Record this movie", "Close"]
    pg.close()


def test_the_shows_dialog_has_recording_settings_to_click_into(browser):  # noqa: F811
    pg, _ = open_dialog(browser, {"recording": recording("recording", size=2_000_000_000), "rule": RULE}, fn="programDialog")
    pg.wait_for_function("[...document.querySelectorAll('#dlg-list li')].some((li) => li.textContent.includes('On Demand'))")
    got = labels(pg)
    assert got[0] == "Watch now" and any("On Demand" in x for x in got)
    assert "⏺ Recording settings ›● Recording now" in got                 # the label, then its status on the right
    assert not any(x.startswith(("■ Stop", "Record ", "Series settings")) for x in got)
    assert "RECORDING NOW" not in pg.text_content("#dlg-sub")             # the details are one click in
    pg.click("#dlg-list li:has-text('Recording settings')")
    pg.wait_for_function("document.querySelector('#dlg-title').textContent.startsWith('⏺')")
    assert "2.0 GB so far" in pg.text_content("#dlg-sub")
    got = labels(pg)
    assert got[-1] == "Back" and "■ Stop recording (keep what's recorded)" in got
    assert not any(x == "Watch now" or "On Demand" in x for x in got)
    pg.evaluate("window.__t.handleKey('Back')")                       # Back: the show's dialog again
    pg.wait_for_function("document.querySelector('#dlg-title').textContent === 'The News'")
    assert not pg.evaluate("document.querySelector('#dialog').classList.contains('hidden')")
    pg.close()


def test_an_ended_show_with_nothing_recorded_has_no_recording_settings(browser):  # noqa: F811
    ended = {**PROG, "start": T0 - 7200, "stop": T0 - 3600}
    pg, _ = open_dialog(browser, {"recording": None, "rule": None}, ended, fn="programDialog")
    assert not any("Recording settings" in x for x in labels(pg))
    pg.close()


def test_series_settings_ask_before_deleting_recordings(browser):  # noqa: F811
    pg, _ = open_dialog(browser, {"recording": None, "rule": RULE})
    posts = []

    def rules(route):
        if route.request.method == "POST":
            posts.append(json.loads(route.request.post_data))
            return route.fulfill(body=json.dumps({**RULE, "deleted": 2}), content_type="application/json")
        if "/retention" in route.request.url:
            return route.fulfill(body='{"deleted": 2}', content_type="application/json")
        return route.fulfill(body=json.dumps([RULE]), content_type="application/json")
    pg.route("**/api/rules**", rules)
    pg.click('#dlg-list li:has-text("Series settings")')
    pg.click('#dlg-list li:has-text("Keep the newest 5 ›")')
    pg.click('#dlg-list li:text-is("Keep the newest 1")')
    pg.wait_for_function("document.querySelector('#dlg-title').textContent === 'Delete 2 recordings?'")
    assert posts == [] and "can't be got back" in pg.text_content("#dlg-sub")
    pg.click('#dlg-list li:has-text("Delete 2 recordings")')
    pg.wait_for_function("document.querySelector('#toast').textContent.includes('2 old recordings deleted')")
    assert posts == [{"keep_last": 1}]
    pg.close()
