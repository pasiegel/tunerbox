"""Setup › DVR › Recorded: Download and Commercials…, in a real browser. The dialog shows the cuts found, each
with pictures either side, lets them be turned off, changed or added to, and sends what's left to be removed.
The server is mocked.

Needs Playwright (see test_ui_gamestats.py); skipped when it isn't installed."""
import json

import pytest
from test_ui_multiview import BASE, browser  # noqa: F401  (browser: the shared fixture)
from test_ui_setup_recordings import NOW, RULES, rec, server

sync_api = pytest.importorskip("playwright.sync_api")

RECS = [
    rec(4, "done", NOW - 86400, title="Chicago Fire", subtitle="The Wrong Guy", file="/rec/Chicago Fire.mp4",
        size=2_300_000_000, duration=3876),
    rec(5, "done", NOW - 2 * 86400, title="Cooking", file="/rec/Cooking (no commercials).mp4", size=900_000_000,
        ads_removed=1),
    rec(6, "done", NOW - 3 * 86400, title="News", file="/rec/News.mp4", size=500_000_000,
        ads_job={"kind": "remove", "state": "running", "progress": 0.42}),
]
FOUND = {"cuts": [[499.57, 696.0], [1091.32, 1305.06]], "logo": True, "duration": 3876.5, "found": NOW - 60}


def open_dvr(browser, posts, status=None):  # noqa: F811
    pg = browser.new_page(viewport={"width": 1280, "height": 900})
    pg.route("**/*", server(RECS, []))

    def ads(route):
        url = route.request.url[len(BASE):]
        if route.request.method == "POST":
            posts.append((url.split("?")[0], json.loads(route.request.post_data or "null")))
            return route.fulfill(body=json.dumps({"job": {"kind": "remove", "state": "running", "progress": 0,
                                                          "step": "Removing the commercials", "error": "", "note": ""}}),
                                 content_type="application/json")
        if "/frame" in url:
            return route.fulfill(status=404, body="")
        return route.fulfill(body=json.dumps(status or {"job": None, "found": FOUND, "removed": False, "duration": 3876,
                                                        "file": "Chicago Fire.mp4"}), content_type="application/json")
    pg.route("**/api/recordings/*/**", ads)
    pg.goto(BASE + "/setup#dvr")
    pg.wait_for_selector('#rec-body table[data-group="done"]')
    return pg


def test_recorded_rows_have_download_and_commercials(browser):  # noqa: F811
    pg = open_dvr(browser, [])
    link = pg.locator('tr[data-id="4"] a:has-text("Download")')
    assert link.get_attribute("href") == "/api/recordings/4/file?download=1" and link.get_attribute("download") is not None
    assert pg.locator('tr[data-id="4"] button:has-text("Commercials…")').count() == 1
    assert "No commercials" in pg.text_content('tr[data-id="5"]')
    assert "Removing commercials 42%" in pg.text_content('tr[data-id="6"]')
    pg.close()


def test_the_cuts_found_are_shown_changed_and_removed(browser):  # noqa: F811
    posts = []
    pg = open_dvr(browser, posts)
    pg.click('tr[data-id="4"] button:has-text("Commercials…")')
    pg.wait_for_selector("#ads-cuts .ads-cut")
    assert pg.text_content("#ads-dlg-title") == "Commercials: Chicago Fire · The Wrong Guy"
    assert pg.locator("#ads-cuts .ads-cut").count() == 2 and pg.locator("#ads-cuts .ads-cut img").count() == 8
    assert pg.input_value('.ads-cut[data-i="0"] input[data-f="s"]') == "8:19.6"
    assert pg.input_value('.ads-cut[data-i="0"] input[data-f="e"]') == "11:36.0"
    assert "Removes 2 cuts, 6 min 50 s" in pg.text_content("#ads-sum")

    pg.uncheck('.ads-cut[data-i="1"] input[data-f="on"]')            # not the second one
    pg.fill('.ads-cut[data-i="0"] input[data-f="e"]', "11:40")
    pg.press('.ads-cut[data-i="0"] input[data-f="e"]', "Tab")
    assert "Removes 1 cut, 3 min 20 s" in pg.text_content("#ads-sum")
    pg.click("#ads-add")                                                  # one more, by hand
    assert pg.locator("#ads-cuts .ads-cut").count() == 3

    asked = []
    pg.on("dialog", lambda d: (asked.append(d.message), d.accept()))
    pg.check("#ads-keep")
    pg.click("#ads-remove")
    for _ in range(100):
        if posts:
            break
        pg.wait_for_timeout(100)
    assert asked and "Remove 2 cuts" in asked[0] and "original file is kept" in asked[0]
    url, body = posts[-1]
    assert url == "/api/recordings/4/commercials/remove" and body["keep_original"] is True
    assert body["cuts"][0] == [499.57, 700]
    assert len(body["cuts"]) == 2 and [1091.32, 1305.06] not in body["cuts"]
    pg.close()


def test_a_running_search_shows_its_progress(browser):  # noqa: F811
    job = {"kind": "find", "state": "running", "progress": 0.3, "step": "Looking for the channel's logo", "error": "", "note": ""}
    pg = open_dvr(browser, [], {"job": job, "found": None, "removed": False, "duration": 3876, "file": "Chicago Fire.mp4"})
    pg.click('tr[data-id="4"] button:has-text("Commercials…")')
    pg.wait_for_function("document.querySelector('#ads-state').textContent.includes('30%')")
    assert pg.text_content("#ads-state") == "Looking for the channel's logo · 30%"
    assert pg.is_disabled("#ads-find") and pg.is_disabled("#ads-remove") and pg.is_visible("#ads-stop")
    pg.close()
