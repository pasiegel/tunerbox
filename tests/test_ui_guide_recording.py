"""Recordings in the TV guide, in a real browser: a show the DVR is recording right now gets a red REC badge
(and RECORDING in the guide's info line), one only set to record keeps the plain red dot. The guide keeps its
data a few minutes, so a show set to record that's on now counts as recording. The server is mocked.

Needs Playwright (see test_ui_gamestats.py); skipped when it isn't installed."""
import json
import time

import pytest

from test_ui_multiview import BASE, FAKE_MPEGTS, WEB, browser  # noqa: F401  (browser: the shared fixture)
from tunerbox import bundle

sync_api = pytest.importorskip("playwright.sync_api")

CHANNELS = [{"number": n, "name": f"CH{n}", "label": f"CH{n}", "mapped": True, "alts": 0, "epg": f"x:{n}", "logo": ""}
            for n in (8, 9, 10)]
T0 = int(time.time()) - 10 * 60                     # the shows on now started 10 minutes ago


def prog(title, start, rec=""):
    return {"title": title, "subtitle": "", "start": start, "stop": start + 3600, "category": "", "rec": rec,
            "remind": False, "series": False, "genre": "", "matchup": ""}


GUIDE = {
    "8": [prog("Recording Now", T0, "recording"), prog("Later On", T0 + 3600, "scheduled")],
    "9": [prog("Just Started", T0, "scheduled")],          # set to record, on now: the guide's data is a bit old
    "10": [prog("Not Recorded", T0)],
}


def _bundle():
    js = bundle.tv_js()
    end = js.rindex("})();")
    return js[:end] + "window.__t = { S, tune, G, flags, recNow };\n" + js[end:]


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
    if path == "/api/guide":
        return route.fulfill(body=json.dumps(GUIDE), content_type="application/json")
    if path.startswith("/api/"):
        return route.fulfill(body="{}", content_type="application/json")
    return route.fulfill(status=404, body="")


@pytest.fixture
def guide(browser):  # noqa: F811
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
        t.G.open();
    }}""")
    pg.wait_for_function("[...document.querySelectorAll('#guide .g-p .t')].some((e) => e.textContent.includes('Recording Now'))")
    yield pg
    pg.close()


def cell(pg, title):
    """What marks the guide cell of `title`: 'rec-now', 'dot' or ''."""
    return pg.evaluate(f"""(() => {{
        const c = [...document.querySelectorAll('#guide .g-p')].find((e) => e.querySelector('.t').textContent.includes({json.dumps(title)}));
        return c.querySelector('.rec-now') ? 'rec-now' : c.querySelector('.dot') ? 'dot' : '';
    }})()""")


def test_a_show_recording_now_gets_a_rec_badge(guide):
    assert cell(guide, "Recording Now") == "rec-now"
    assert guide.text_content("#guide .rec-now").strip() == "● REC"


def test_a_show_set_to_record_keeps_the_dot(guide):
    assert cell(guide, "Later On") == "dot"
    assert cell(guide, "Not Recorded") == ""


def test_set_to_record_and_on_now_counts_as_recording(guide):
    assert cell(guide, "Just Started") == "rec-now"


def test_info_line_says_recording(guide):
    got = guide.evaluate(f"""[window.__t.flags({json.dumps(GUIDE['8'][0])}), window.__t.flags({json.dumps(GUIDE['8'][1])})]""")
    assert "RECORDING" in got[0] and "REC" in got[1] and "RECORDING" not in got[1]


def test_a_recording_that_has_ended_is_not_recording_now(guide):
    done = prog("Over", int(time.time()) - 7200, "recording")      # the guide's data from before it ended
    assert guide.evaluate(f"window.__t.recNow({json.dumps(done)})") is False
