"""The Home screen's one request."""
import time

from fastapi.testclient import TestClient

from tunerbox import api, config, db, dvr, guide, home, sports


def _chan(n, epg=None):
    return {"number": n, "name": f"Ch {n}", "label": f"C{n}", "logo": "", "epg": epg, "mapped": True, "streams": []}


def _setup(monkeypatch):
    chans = {4: _chan(4, "gn:4"), 7: _chan(7, "gn:7"), 9: _chan(9)}
    monkeypatch.setattr(guide, "channel", chans.get)
    monkeypatch.setattr(sports, "overview", lambda tab: {"on_now": [
        {"title": "Lions at Bears", "ch": {"number": 7}, "start": 1, "stop": 2},
        {"title": "Nobody has it", "ch": None, "event": {"on": []}, "feeds": []}]})
    now = int(time.time())
    db.run("INSERT INTO programs(channel, start, stop, title, image) VALUES ('gn:4', ?, ?, 'News at 6', 'https://i/x.jpg')",
           (now - 600, now + 600))
    return now


def test_favorites_recent_and_games(monkeypatch):
    _setup(monkeypatch)
    config.update({"favorites": [4]})
    d = home.overview([4, 9, 99])
    assert [c["number"] for c in d["favorites"]] == [4]
    assert d["favorites"][0]["now"]["title"] == "News at 6" and d["favorites"][0]["now"]["image"] == "https://i/x.jpg"
    assert [c["number"] for c in d["recent"]] == [9]          # favorites aren't repeated; unknown channels left out
    assert d["recent"][0]["now"] is None
    assert [g["title"] for g in d["sports"]] == ["Lions at Bears"]   # only games you can watch
    assert d["teams"] == []


def test_favorite_teams_games_get_their_own_row(monkeypatch):
    _setup(monkeypatch)
    monkeypatch.setattr(sports, "overview", lambda tab: {"on_now": [
        {"title": "Lions at Bears", "ch": {"number": 7}, "event": {"fav": ["Detroit Lions"], "on": []}, "feeds": []},
        {"title": "Cowboys at Eagles", "ch": {"number": 4}, "event": {"fav": [], "on": []}, "feeds": []},
        {"title": "Packers at Vikings", "ch": None, "event": {"fav": ["Green Bay Packers"], "on": []}, "feeds": []}]})
    d = home.overview()
    assert [g["title"] for g in d["teams"]] == ["Lions at Bears"]        # nothing carries the Packers game
    assert [g["title"] for g in d["sports"]] == ["Cowboys at Eagles"]    # not shown twice


def test_recordings_in_progress_recorded_and_coming_up(monkeypatch):
    now = _setup(monkeypatch)
    for i, (status, start) in enumerate([("done", now - 9000), ("done", now - 5000), ("scheduled", now + 3600)]):
        db.run("INSERT INTO recordings(number, title, start, stop, status, file, image) VALUES (4, ?, ?, ?, ?, ?, ?)",
               (f"Show {i}", start, start + 1800, status, "x.mp4" if status == "done" else "", "https://i/r.jpg" if i == 0 else ""))
    db.run("INSERT INTO reminders(number, channel_name, title, start, stop) VALUES (7, 'Ch 7', 'Big Game', ?, ?)",
           (now + 600, now + 4000))
    dvr.progress(1, 300, 1800)                      # part-way through Show 0
    dvr.progress(2, 1790, 1800)                     # Show 1: as good as finished
    d = home.overview()
    assert [(x["type"], x["title"]) for x in d["continue"]] == [("rec", "Show 0")]
    assert d["continue"][0]["position"] == 300 and d["continue"][0]["art"]
    assert d["continue"][0]["file"] == "x.mp4"                      # the player needs it to play from Home
    assert db.one("SELECT watched, position FROM recordings WHERE id=2") == {"watched": 1, "position": 0}
    assert [r["title"] for r in d["recorded"]] == ["Show 1", "Show 0"]                 # newest first
    assert [(x["type"], x["title"]) for x in d["coming"]] == [("remind", "Big Game"), ("rec", "Show 2")]


def test_home_api(monkeypatch):
    _setup(monkeypatch)
    c = TestClient(api.app)
    r = c.get("/api/home?recent=9,abc,4")
    assert r.status_code == 200 and [x["number"] for x in r.json()["recent"]] == [9, 4]
    db.run("INSERT INTO recordings(number, title, start, stop, status, file) VALUES (4, 'S', 1, 2, 'done', 'x.mp4')")
    assert c.post("/api/recordings/1/progress", json={"position": 120, "duration": 1800}).status_code == 200
    assert db.one("SELECT position, duration FROM recordings WHERE id=1") == {"position": 120, "duration": 1800}
    assert c.get("/api/recordings/1/art").status_code == 404          # no picture


def test_recordings_keep_the_shows_picture(monkeypatch):
    monkeypatch.setattr(guide, "channel", lambda n: _chan(n, "gn:4"))
    db.run("INSERT INTO programs(channel, start, stop, title, image) VALUES ('gn:4', 1000, 2800, 'News', 'https://i/n.jpg')")
    assert dvr.schedule_program(4, 1000)["image"] == "https://i/n.jpg"


def test_channel_tiles_carry_the_game_they_show(monkeypatch):
    _setup(monkeypatch)
    ev = {"id": "nba:1", "name": "Detroit Pistons at Miami Heat", "score": "DET 92, MIA 88", "on": []}
    monkeypatch.setattr(sports, "overview", lambda tab: {"on_now": [
        {"title": "NBA Basketball", "ch": {"number": 7}, "also": [{"number": 4}], "event": ev, "feeds": []}]})
    config.update({"favorites": [4]})
    d = home.overview([7, 9])
    assert d["favorites"][0]["game"] == ev                         # channel 4 has the game too
    assert [(c["number"], c["game"]) for c in d["recent"]] == [(7, ev), (9, None)]


def test_progressive_home_keeps_other_rows_and_loads_scores_separately(monkeypatch):
    _setup(monkeypatch)
    ev = {"id": "nba:1", "name": "Detroit at Miami", "fav": ["Detroit"], "on": []}
    calls = []
    monkeypatch.setattr(sports, "overview", lambda tab: calls.append(tab) or {"on_now": [
        {"title": "NBA Basketball", "ch": {"number": 7}, "also": [{"number": 4}], "event": ev, "feeds": []}]})
    config.update({"favorites": [4]})
    client = TestClient(api.app)

    base = client.get("/api/home?recent=7,9&include_sports=false").json()
    assert calls == [] and base["sports_pending"] is True
    assert base["favorites"][0]["now"]["title"] == "News at 6"
    assert base["favorites"][0]["game"] is None and base["teams"] == base["sports"] == []

    update = client.get("/api/home/sports").json()
    assert calls == ["now"]
    assert update["teams"][0]["event"] == ev and update["sports"] == []
    assert update["games_by_channel"] == {"4": ev, "7": ev}
    full = client.get("/api/home?recent=7,9").json()
    assert "sports_pending" not in full
    assert full["teams"] == update["teams"] and full["favorites"][0]["game"] == ev


def test_progressive_home_respects_hidden_rows_and_reports_sports_errors(monkeypatch):
    _setup(monkeypatch)
    calls = []
    monkeypatch.setattr(sports, "overview", lambda tab: calls.append(tab) or {"on_now": []})
    config.update({"home_hidden": ["fav", "recent", "teams", "sports"]})
    client = TestClient(api.app, raise_server_exceptions=False)
    assert client.get("/api/home?include_sports=false").json()["sports_pending"] is False
    assert client.get("/api/home/sports").json() == {"teams": [], "sports": [], "games_by_channel": {}}
    assert calls == []

    config.update({"home_hidden": ["teams", "sports"]})
    assert client.get("/api/home?include_sports=false").json()["sports_pending"] is True
    assert client.get("/api/home/sports").json() == {"teams": [], "sports": [], "games_by_channel": {}}
    assert calls == ["now"]
    monkeypatch.setattr(sports, "overview", lambda tab: (_ for _ in ()).throw(RuntimeError("sports failed")))
    assert client.get("/api/home/sports").status_code == 500
    assert client.get("/api/home").status_code == 200


def test_rows_follow_the_saved_order_and_leave_hidden_ones_empty(monkeypatch):
    _setup(monkeypatch)
    called = []
    monkeypatch.setattr(sports, "overview", lambda tab: called.append(tab) or {"on_now": []})
    config.update({"favorites": [4], "home_order": ["coming", "fav"], "home_hidden": ["teams", "sports", "fav", "recent"]})
    d = home.overview([9])
    # rows the saved order doesn't name keep their usual place after the rows they follow
    assert d["rows"] == ["coming", "cont", "contrec", "libnew", "recorded"]
    assert d["favorites"] == [] and d["recent"] == [] and d["teams"] == [] and d["sports"] == []
    assert called == []                     # sports switched off: the scoreboard isn't asked at all
    config.update({"home_order": [], "home_hidden": []})
    assert home.overview()["rows"] == list(home.ROWS)


def test_continue_rows_hide_separately(monkeypatch):
    now = _setup(monkeypatch)
    db.run("INSERT INTO recordings(number, title, start, stop, status, file) VALUES (4, 'Show', ?, ?, 'done', 'x.mp4')",
           (now - 9000, now - 7200))
    dvr.progress(1, 300, 1800)
    config.update({"home_hidden": ["contrec"]})
    assert home.overview()["continue"] == []
    config.update({"home_hidden": ["cont"]})
    assert [x["title"] for x in home.overview()["continue"]] == ["Show"]


def test_home_row_settings_are_checked():
    c = TestClient(api.app)
    r = c.post("/api/settings", json={"home_order": ["sports", "nope", "sports", "fav"], "home_hidden": ["teams", 3]})
    assert r.status_code == 200
    assert config.get("home_order") == ["sports", "fav"] and config.get("home_hidden") == ["teams"]
    assert c.post("/api/settings", json={"home_order": "fav"}).status_code == 400
    # unnamed rows follow the row they usually come after (Recent channels follows Sports on now)
    assert c.get("/api/home").json()["rows"] == ["sports", "recent", "recorded", "coming", "fav", "cont", "contrec", "libnew"]


def test_home_says_whether_recordings_are_on(monkeypatch):
    _setup(monkeypatch)
    db.run("INSERT INTO recordings(number, title, start, stop, status, file) VALUES (4, 'S', 1, 2, 'done', 'x.mp4')")
    assert home.overview()["dvr"] is True
    monkeypatch.setattr(config, "get", lambda k, d=None: False if k == "dvr_enabled" else d)
    d = home.overview()
    assert d["dvr"] is False and d["recorded"] == [] and d["continue"] == []
