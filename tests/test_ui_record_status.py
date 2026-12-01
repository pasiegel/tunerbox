"""Record on a show that's on now, in a real browser: when the server can't start it (no stream mapped, disk
full) the TV says why instead of "Recording scheduled"; and on a server without /api/recordings/for-program
(pasiegel's older TunerBox) the Record dialog still knows a show from /api/now (which has no `rec`) is
recording, from /api/recordings. The server is mocked.

Needs Playwright (see test_ui_gamestats.py); skipped when it isn't installed."""
import json
import time

import pytest

from test_ui_multiview import BASE, FAKE_MPEGTS, WEB, browser  # noqa: F401  (browser: the shared fixture)
from tunerbox import bundle

sync_api = pytest.importorskip("playwright.sync_api")

CHANNELS = [{"number": 8, "name": "WOOD", "label": "WOOD", "mapped": True, "alts": 0, "epg": "gn:8", "logo": ""}]
T0 = int(time.time()) - 20 * 60
PROG = {"title": "The News", "subtitle": "Tonight", "start": T0, "stop": T0 + 3600}      # as /api/now sends it: no `rec`


def row(status, error=""):
    return {"id": 11, "number": 8, "title": "The News", "start": T0, "stop": T0 + 3600, "status": status, "error": error,
            "file": "", "rule_id": None, "conflict": ""}


def _bundle():
    js = bundle.tv_js()
    end = js.rindex("})();")
    return js[:end] + "window.__t = { S, tune, recordDialog };\n" + js[end:]


def open_tv(browser, recs, for_program):  # noqa: F811
    """`recs`: what /api/recordings lists (after the POST). `for_program`: False for an older server (a 404),
    or what /api/recordings/for-program answers."""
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
            if not for_program:
                return route.fulfill(status=404, body='{"detail": "Not Found"}', content_type="application/json")
            info = for_program if isinstance(for_program, dict) else {"recording": None, "rule": None}
            return route.fulfill(body=json.dumps(info), content_type="application/json")
        if path == "/api/recordings" and route.request.method == "POST":
            return route.fulfill(body=json.dumps({**row("scheduled"), "conflicts": []}), content_type="application/json")
        if path == "/api/recordings":
            return route.fulfill(body=json.dumps(recs), content_type="application/json")
        if path.startswith("/api/"):
            return route.fulfill(body="{}", content_type="application/json")
        return route.fulfill(status=404, body="")

    pg = browser.new_page(viewport={"width": 1280, "height": 720})
    pg.route("**/*", handle)
    pg.goto(BASE + "/")
    pg.wait_for_function("window.__t")
    pg.evaluate(f"""async () => {{
        const t = window.__t;
        document.querySelectorAll('#home,#dvr,#guide,#od,.screen,#welcome').forEach((e) => e.classList.add('hidden'));
        t.S.layer = [];
        t.S.channels = {json.dumps(CHANNELS)};
        t.S.byNum = new Map(t.S.channels.map((c, i) => [c.number, i]));
        t.tune(0, 0, true);
        await new Promise((r) => setTimeout(r, 100));
        await t.recordDialog(t.S.channels[0], {json.dumps(PROG)});
    }}""")
    return pg


def labels(pg):
    return pg.evaluate("[...document.querySelectorAll('#dlg-list li')].map((li) => li.textContent)")


def record(pg):
    pg.click("#dlg-list li:has-text('Record this episode')")
    pg.wait_for_function("!document.getElementById('toast').classList.contains('hidden')")
    return pg.text_content("#toast")


def test_a_recording_that_fails_at_once_says_why(browser):  # noqa: F811
    pg = open_tv(browser, [row("failed", "No stream mapped")], for_program=True)
    assert record(pg) == "Couldn't record The News: No stream mapped"
    pg.close()


def test_a_recording_that_starts_says_scheduled(browser):  # noqa: F811
    pg = open_tv(browser, [row("recording")], for_program=True)
    assert record(pg) == "Recording scheduled: The News"
    pg.close()


def test_an_older_server_still_shows_a_show_from_now_is_recording(browser):  # noqa: F811
    pg = open_tv(browser, [row("recording")], for_program=False)
    got = labels(pg)
    assert "Cancel this recording" in got and "Record this episode" not in got
    pg.close()


def test_an_older_server_offers_record_when_nothing_is_recording(browser):  # noqa: F811
    pg = open_tv(browser, [row("done")], for_program=False)
    assert "Record this episode" in labels(pg)
    pg.close()


def test_a_stopped_recording_of_a_show_still_on_offers_to_resume(browser):  # noqa: F811
    stopped = {**row("cancelled"), "file": "/rec/The News.mp4", "size": 5_000_000, "position": 0, "watched": 0,
               "rec_start": T0 - 60, "rec_stop": T0 + 3600 + 180, "playlist": ""}
    pg = open_tv(browser, [row("recording")], for_program={"recording": stopped, "rule": None})
    got = labels(pg)
    assert "⏺ Resume recording (adds to what's recorded)" in got and "Record this episode" not in got
    pg.click("#dlg-list li:has-text('Resume recording')")
    pg.wait_for_function("!document.getElementById('toast').classList.contains('hidden')")
    assert pg.text_content("#toast") == "Recording resumed: The News"
    pg.close()
