"""The Kodi add-on (separate repo, tunerbox-kodi) is another front end on this API, like the Roku app
(test_roku_contract.py). These fail when a change here would break it: a route it calls is renamed or
removed. If one fails on purpose, update tunerbox-kodi in the same change."""
import pytest
from fastapi.testclient import TestClient
from starlette.routing import Route

from tunerbox import api, guide

# (method, path) as resources/lib/tunerbox/client.py calls them
KODI_ROUTES = [
    ("GET", "/discover.json"),
    ("GET", "/api/me"),
    ("GET", "/channels.json"),
    ("GET", "/api/guide"),
    ("GET", "/api/favorites"),
    ("POST", "/api/favorites"),
    ("GET", "/api/stream/{number}"),
    ("GET", "/playlist.m3u"),
    ("GET", "/epg.xml"),
    ("GET", "/api/vod/categories"),
    ("GET", "/api/vod/titles"),
    ("GET", "/api/vod/search"),
    ("GET", "/api/vod/title/{title_id}"),
    ("GET", "/api/vod/play/{item_id}"),
    ("GET", "/api/vod/stream/{item_id}"),
    ("POST", "/api/vod/progress"),
    ("POST", "/api/vod/list"),
    ("GET", "/api/recordings"),
    ("POST", "/api/recordings"),
    ("DELETE", "/api/recordings/{rid}"),
    ("GET", "/api/recordings/{rid}/file"),
    ("POST", "/api/recordings/{rid}/progress"),
    ("GET", "/api/sports"),
]


def _routes():
    return {(m, r.path) for r in api.app.routes if isinstance(r, Route) for m in r.methods or ()}


@pytest.mark.parametrize("method,path", KODI_ROUTES, ids=[f"{m} {p}" for m, p in KODI_ROUTES])
def test_route_the_kodi_add_on_calls_exists(method, path):
    assert (method, path) in _routes(), f"the Kodi add-on calls {method} {path}; update tunerbox-kodi too"


def test_the_playlist_can_leave_the_number_out_of_the_name(monkeypatch):
    """Kodi's TV section shows tvg-chno itself: "5 WXMI" would read "5  5 WXMI" there."""
    monkeypatch.setattr(guide, "channels", lambda *a: [{"number": 5, "name": "WXMI", "logo": "", "kind": "lineup"}])
    c = TestClient(api.app)
    assert '",5 WXMI\n' in c.get("/playlist.m3u").text                     # as before, for VLC and TiviMate
    plain = c.get("/playlist.m3u", params={"names": "plain"}).text
    assert 'tvg-chno="5"' in plain and '",WXMI\n' in plain
