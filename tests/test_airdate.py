"""Original air dates: from an XMLTV guide's <previously-shown>, or Gracenote's show details when a listing is looked at."""
import io
from datetime import datetime, timezone

from tunerbox import db, epg

LO = int(datetime(2026, 11, 9, tzinfo=timezone.utc).timestamp())
HI = LO + 3 * 86400

XMLTV = b"""<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="a.us"><display-name>A</display-name></channel>
  <programme start="20261109200000 +0000" stop="20261109210000 +0000" channel="a.us">
    <title>Rerun</title><previously-shown start="20151022000000 +0000"/>
  </programme>
  <programme start="20261109210000 +0000" stop="20261109220000 +0000" channel="a.us">
    <title>Dated</title><date>20240305</date>
  </programme>
  <programme start="20261109220000 +0000" stop="20261109230000 +0000" channel="a.us">
    <title>Year only</title><date>1999</date><previously-shown/>
  </programme>
</tv>"""


def test_xmltv_air_dates_are_kept():
    out = epg._parse_open(io.BytesIO(XMLTV), {"a.us"}, set(), set(), LO, HI)
    epg._store([r for rows in out.values() for r in rows], [(LO, None)])
    rows = out["a.us"]
    assert [epg.airdate("x:a.us", r[1]) for r in rows] == ["2015-10-22", "2024-03-05", ""]
    # programs itself is as before (12 columns), so an older TunerBox can still use this database
    assert len(db.one("SELECT * FROM programs LIMIT 1")) == 12


def _gn_store(t0, tms="ep051233000054", series="SH05123300", length=1800):
    row = ("gn:2", t0, t0 + length, "Show", "Ep", "", "S03E08", "", "", "", 0, 0, "", (tms.upper(), series, ""))
    epg._store([row], [(t0, None)])


class _Resp:
    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self.body


def _fake_overview(monkeypatch, body, calls, sent=None, gate=None):
    """Gracenote's show details: `calls` gets each series id asked about, `sent` (if given) the form sent.
    With `gate`, each request waits for it to be set (to have two asking at once)."""
    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, data=None, headers=None):
            calls.append(data["programSeriesID"])
            if sent is not None:
                sent.append(data)
            if gate is not None:
                gate.wait(5)
            if isinstance(body, Exception):
                raise body
            return _Resp(body)

    monkeypatch.setattr(epg, "_client", lambda timeout=90: Client())


def test_gracenote_air_date_is_asked_for_once_per_show(monkeypatch):
    t0 = int(epg.time.time()) // 1800 * 1800
    _gn_store(t0)
    _gn_store(t0 + 3600, tms="EP051233000099")
    calls = []
    _fake_overview(monkeypatch, {"upcomingEpisodeTab": [
        {"tmsID": "ep051233000054", "originalAirDate": "2025-10-22T00:00Z"},     # lower case, as Gracenote sends some
        {"tmsID": "EP051233000055", "originalAirDate": "bad"}]}, calls)
    assert epg.airdate("gn:2", t0) == "2025-10-22"          # the calendar day as given, not moved to local time
    assert epg.airdate("gn:2", t0) == "2025-10-22"          # then from the cache
    assert epg.airdate("gn:2", t0 + 3600) == ""             # not listed: not asked again for a while
    assert calls == ["SH05123300"]
    assert db.one("SELECT aired FROM airdates WHERE tms_id='EP051233000055'") is None


def test_gracenote_failure_and_non_episodes(monkeypatch):
    t0 = int(epg.time.time()) // 1800 * 1800
    calls = []
    _fake_overview(monkeypatch, TimeoutError("timed out"), calls)
    _gn_store(t0)
    assert epg.airdate("gn:2", t0) == ""
    _gn_store(t0 + 3600, tms="MV001122330000")               # a movie: never asked about
    assert epg.airdate("gn:2", t0 + 3600) == ""
    assert epg.airdate("gn:2", t0 + 7200) == ""              # no such listing
    assert calls == ["SH05123300"]


def test_meta_goes_with_its_listing():
    t0 = int(epg.time.time()) // 1800 * 1800
    _gn_store(t0)
    epg._store([], [(t0, None)], channels=["gn:2"])
    assert db.rows("SELECT * FROM program_meta") == []


def test_airdate_endpoint(monkeypatch):
    from fastapi.testclient import TestClient
    from tunerbox import api, guide
    monkeypatch.setattr(guide, "channel", lambda n: {"number": n, "epg": "gn:2"} if n == 2 else None)
    timeouts = []

    def fake(key, start, timeout=epg.AIRDATE_TIMEOUT):
        timeouts.append(timeout)
        return "2025-10-22" if (key, start) == ("gn:2", 100) else ""
    monkeypatch.setattr(epg, "airdate", fake)
    c = TestClient(api.app)
    assert c.get("/api/airdate/2/100").json() == {"aired": "2025-10-22"}
    assert c.get("/api/airdate/9/100").json() == {"aired": ""}
    assert timeouts == [5]                                   # a screen is waiting: a short timeout


def test_a_screen_waits_less_than_the_background_fill(monkeypatch):
    t0 = int(epg.time.time()) // 1800 * 1800
    _gn_store(t0)
    got = []
    monkeypatch.setattr(epg, "_client", lambda timeout=90: got.append(timeout) or (_ for _ in ()).throw(TimeoutError()))
    epg.airdate("gn:2", t0, timeout=5)
    assert got == [5]


def test_ended_listing_is_not_asked_about(monkeypatch):
    """Gracenote lists only upcoming airings: a catch-up listing that has ended uses only what's known."""
    t0 = int(epg.time.time()) // 1800 * 1800 - 7200
    _gn_store(t0)
    calls = []
    _fake_overview(monkeypatch, {"upcomingEpisodeTab": []}, calls)
    assert epg.airdate("gn:2", t0) == ""
    with db.conn() as c:
        c.execute("INSERT INTO airdates VALUES ('EP051233000054', '2025-10-22', ?)", (t0,))
    assert epg.airdate("gn:2", t0) == "2025-10-22"
    assert calls == []


def test_meta_kept_as_long_as_catch_up_keeps_the_listing(monkeypatch):
    from tunerbox import catchup
    old = int(epg.time.time()) // 1800 * 1800 - 2 * 86400
    rows = [("gn:2", old, old + 1800, "Archived", "", "", "", "", "", "", 0, 0, "", ("EP000000070001", "SH07", "")),
            ("gn:3", old, old + 1800, "Gone", "", "", "", "", "", "", 0, 0, "", ("EP000000080001", "SH08", ""))]
    monkeypatch.setattr(catchup, "prune", lambda c: None)
    epg._store(rows, [(old, None)])
    # catch-up keeps gn:2's listing, gn:3's is pruned
    with db.conn() as c:
        c.execute("DELETE FROM programs WHERE channel='gn:3'")
    epg._store([], [(old + 86400 * 3, None)], channels=[])
    assert [r["channel"] for r in db.rows("SELECT channel FROM program_meta")] == ["gn:2"]


def test_background_fill_asks_about_upcoming_reruns_only(monkeypatch):
    """Gracenote lists only upcoming airings, so dates are fetched before the shows start."""
    now = int(epg.time.time()) // 1800 * 1800 + 600
    meta = lambda tms, series: ("", (tms, series, ""))      # noqa: E731
    rows = [
        ("gn:2", now - 600, now + 1200, "On now", "", "", "", "", "", "", 0, 0, *meta("EP000000010001", "SH01")),
        ("gn:2", now + 3600, now + 5400, "Later", "", "", "", "", "", "", 0, 0, *meta("EP000000020001", "SH02")),
        ("gn:2", now + 7200, now + 9000, "Later too", "", "", "", "", "", "", 0, 0, *meta("EP000000020002", "SH02")),
        ("gn:2", now + 9000, now + 10800, "Premiere", "", "", "", "", "", "", 1, 0, *meta("EP000000030001", "SH03")),
        ("gn:2", now + 10800, now + 12600, "Film", "", "", "", "", "", "", 0, 0, *meta("MV000000040000", "")),
        ("gn:2", now + 12600, now + 14400, "Known", "", "", "", "", "", "", 0, 0, *meta("EP000000050001", "SH05")),
        ("gn:2", now + 2 * 86400, now + 2 * 86400 + 1800, "Too far", "", "", "", "", "", "", 0, 0, *meta("EP000000060001", "SH06")),
    ]
    epg._store(rows, [(now - 3600, None)])
    with db.conn() as c:
        c.execute("INSERT INTO airdates VALUES ('EP000000050001', '2001-01-01', ?)", (now,))
    assert epg.airdate_series_due(now) == ["SH01", "SH02"]      # soonest first, each show once

    calls = []
    _fake_overview(monkeypatch, {"upcomingEpisodeTab": [
        {"tmsID": "EP000000020001", "originalAirDate": "2019-04-01T00:00Z"}]}, calls)
    monkeypatch.setattr(epg.time, "sleep", lambda s: None)
    epg.fill_airdates()
    assert calls == ["SH01", "SH02"]
    assert epg.airdate("gn:2", now + 3600) == "2019-04-01"     # from the cache: no request
    assert calls == ["SH01", "SH02"]
    assert epg.airdate_series_due(now) == []                 # asked recently: not again for a while


def test_background_fill_gives_up_when_gracenote_is_down(monkeypatch):
    now = int(epg.time.time()) // 1800 * 1800 + 600
    rows = [("gn:2", now + i * 1800, now + (i + 1) * 1800, "S", "", "", "", "", "", "", 0, 0, "",
             (f"EP0000000{i}0001", f"SH0{i}", "")) for i in range(1, 6)]
    epg._store(rows, [(now, None)])
    calls = []
    _fake_overview(monkeypatch, TimeoutError("down"), calls)
    monkeypatch.setattr(epg.time, "sleep", lambda s: None)
    epg.fill_airdates()
    assert len(calls) == 3


def test_show_details_are_asked_for_the_picked_lineup(monkeypatch):
    """Without the lineup Gracenote lists a default one's airings (none of a cable channel's reruns)."""
    from tunerbox import config
    config.update({"gracenote": {"enabled": True, "lineup_id": "USA-X-DEFAULT", "headend_id": "X", "postal_code": "10001"}})
    t0 = int(epg.time.time()) // 1800 * 1800
    _gn_store(t0)
    sent = []
    _fake_overview(monkeypatch, {"upcomingEpisodeTab": []}, [], sent)
    epg.airdate("gn:2", t0)
    assert sent[-1]["lineupId"] == "USA-X-DEFAULT" and sent[-1]["headendId"] == "X"
    assert sent[-1]["programSeriesID"] == "SH05123300"


def test_a_failed_request_is_tried_again_soon(monkeypatch):
    """Gracenote lists only upcoming airings: after a timeout, waiting the full AIRDATE_RETRY could miss them."""
    t0 = int(epg.time.time()) // 1800 * 1800
    # still on after the clock moves on below, whenever in the half-hour this runs (only listings not over
    # yet are asked about): a half-hour one has ended by then in the last 16 minutes of each half-hour
    _gn_store(t0, length=3600)
    calls = []
    _fake_overview(monkeypatch, TimeoutError("timed out"), calls)
    assert epg.airdate("gn:2", t0) == ""
    assert epg.airdate("gn:2", t0) == ""                    # not asked again at once
    assert calls == ["SH05123300"]
    later = epg.time.time() + epg.AIRDATE_FAIL_RETRY + 60
    monkeypatch.setattr(epg.time, "time", lambda: later)
    _fake_overview(monkeypatch, {"upcomingEpisodeTab": [
        {"tmsID": "EP051233000054", "originalAirDate": "2025-10-22"}]}, calls)
    assert epg.airdate("gn:2", t0) == "2025-10-22"
    assert calls == ["SH05123300", "SH05123300"]


def test_same_show_asked_once_other_shows_not_held_up(monkeypatch):
    import threading
    t0 = int(epg.time.time()) // 1800 * 1800
    _gn_store(t0)
    _gn_store(t0 + 3600, tms="EP099999000001", series="SH09999900")
    gate, calls = threading.Event(), []
    _fake_overview(monkeypatch, {"upcomingEpisodeTab": [
        {"tmsID": "EP051233000054", "originalAirDate": "2025-10-22"}]}, calls, gate=gate)
    got = []
    ts = [threading.Thread(target=lambda: got.append(epg.airdate("gn:2", t0))) for _ in range(2)]
    for t in ts:
        t.start()
    for _ in range(200):                                     # the first is in its request...
        if calls:
            break
        epg.time.sleep(0.01)
    other = threading.Thread(target=epg.airdate, args=("gn:2", t0 + 3600))
    other.start()
    for _ in range(200):                                     # ...and another show is asked meanwhile
        if len(calls) == 2:
            break
        epg.time.sleep(0.01)
    assert sorted(calls) == ["SH05123300", "SH09999900"]
    gate.set()
    for t in [*ts, other]:
        t.join(5)
    assert got == ["2025-10-22", "2025-10-22"]               # the second waited for the first's answer
    assert epg._inflight == {}


def test_gracenote_turned_off_uses_only_known_dates(monkeypatch):
    from tunerbox import config
    t0 = int(epg.time.time()) // 1800 * 1800
    _gn_store(t0)
    _gn_store(t0 + 3600, tms="EP051233000099")
    with db.conn() as c:
        c.execute("INSERT INTO airdates VALUES ('EP051233000099', '2010-01-01', ?)", (t0,))
    config.update({"gracenote": {**config.get("gracenote"), "enabled": False}})
    calls = []
    _fake_overview(monkeypatch, {"upcomingEpisodeTab": []}, calls)
    assert epg.airdate("gn:2", t0) == ""
    assert epg.airdate("gn:2", t0 + 3600) == "2010-01-01"
    assert calls == []
