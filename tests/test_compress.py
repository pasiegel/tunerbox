"""Gzip for text answers only (compress.py), and the TV script's ETag."""
import gzip
import json

from fastapi import FastAPI
from fastapi.responses import Response, StreamingResponse
from fastapi.testclient import TestClient

from tunerbox import api, bundle, compress, config

GZ = {"Accept-Encoding": "gzip"}
PLAIN = {"Accept-Encoding": "identity"}


def _app():
    app = FastAPI()
    big = b'{"x": "' + b"a" * 5000 + b'"}'

    @app.get("/json")
    def j():
        return Response(big, media_type="application/json")

    @app.get("/small")
    def small():
        return Response(b'{"ok": true}', media_type="application/json")

    @app.get("/ts")
    def ts():
        return StreamingResponse(iter([b"G" * 4000, b"G" * 4000]), media_type="video/mp2t")

    @app.get("/events")
    def events():
        return StreamingResponse(iter([b"data: " + b"x" * 3000 + b"\n\n"]), media_type="text/event-stream")

    @app.get("/pieces")
    def pieces():
        return StreamingResponse(iter([b"body{}" * 500, b"p{}" * 500]), media_type="text/css")

    @app.get("/small-pieces")
    def small_pieces():
        return StreamingResponse(iter([b'{"a": ', b"1}"]), media_type="application/json")

    @app.get("/big-pieces")
    def big_pieces():
        return StreamingResponse(iter([b"[", b"1," * 3000, b"1]"]), media_type="application/json")

    @app.get("/already")
    def already():
        return Response(gzip.compress(big), media_type="application/json", headers={"Content-Encoding": "gzip"})
    app.add_middleware(compress.Gzip)
    return TestClient(app), big


def _raw(client, path, headers):
    """The bytes on the wire (httpx would otherwise decode the gzip for us)."""
    with client.stream("GET", path, headers=headers) as r:
        return r, b"".join(r.iter_raw())


def test_text_is_gzipped_only_when_asked():
    c, big = _app()
    r, body = _raw(c, "/json", GZ)
    assert r.headers["content-encoding"] == "gzip" and "Accept-Encoding" in r.headers["vary"]
    assert gzip.decompress(body) == big and int(r.headers["content-length"]) == len(body) < len(big)
    r, body = _raw(c, "/json", PLAIN)
    assert "content-encoding" not in r.headers and body == big


def test_video_events_small_answers_ranges_and_gzipped_answers_pass_through():
    c, big = _app()
    for path in ("/ts", "/events", "/small"):
        r, _ = _raw(c, path, GZ)
        assert "content-encoding" not in r.headers, path
    r, _ = _raw(c, "/json", {**GZ, "Range": "bytes=0-10"})
    assert "content-encoding" not in r.headers
    r, body = _raw(c, "/already", GZ)
    assert gzip.decompress(body) == big                              # not gzipped twice


def test_an_answer_in_pieces_is_gzipped_as_a_stream():
    c, _ = _app()
    r, body = _raw(c, "/pieces", GZ)
    assert r.headers["content-encoding"] == "gzip" and "content-length" not in r.headers
    assert gzip.decompress(body) == b"body{}" * 500 + b"p{}" * 500


def test_small_answers_in_pieces_go_out_as_they_were():
    c, _ = _app()
    r, body = _raw(c, "/small-pieces", GZ)
    assert "content-encoding" not in r.headers and body == b'{"a": 1}'
    r, body = _raw(c, "/big-pieces", GZ)
    assert r.headers["content-encoding"] == "gzip" and gzip.decompress(body) == b"[" + b"1," * 3000 + b"1]"


def test_through_the_apps_own_middleware_small_answers_stay_plain():
    r, body = _raw(TestClient(api.app), "/api/me", GZ)
    assert len(body) < compress.MIN_SIZE and "content-encoding" not in r.headers


def test_static_files_and_the_tv_script_are_gzipped():
    c = TestClient(api.app)
    r, body = _raw(c, "/static/tv.css", GZ)
    assert r.headers["content-encoding"] == "gzip" and r.headers["etag"].startswith("W/")
    assert gzip.decompress(body) == (config.WEB / "tv.css").read_bytes()
    r, body = _raw(c, "/static/tv.js", GZ)
    assert r.headers["content-encoding"] == "gzip" and gzip.decompress(body).decode() == bundle.tv_js()
    assert len(body) * 3 < len(bundle.tv_js().encode())


def test_the_tv_script_answers_304_when_unchanged():
    c = TestClient(api.app)
    tag = c.get("/static/tv.js", headers=PLAIN).headers["etag"]
    assert tag == bundle.etag()
    assert c.get("/static/tv.js", headers={"If-None-Match": tag}).status_code == 304
    assert c.get("/static/tv.js", headers={"If-None-Match": "W/" + tag}).status_code == 304   # as sent after gzip
    assert c.get("/static/tv.js", headers={"If-None-Match": '"old"'}).status_code == 200


def test_the_roku_guide_is_still_gzipped_once():
    c = TestClient(api.app)
    r, body = _raw(c, "/guide.json", GZ)
    assert r.headers["content-encoding"] == "gzip" and "programs" in json.loads(gzip.decompress(body))
    r, body = _raw(c, "/guide.json", PLAIN)
    assert "content-encoding" not in r.headers and "programs" in json.loads(body)


def _tagged_app(state):
    app = FastAPI()

    @app.get("/tagged")
    def tagged():
        return Response(state["body"], media_type="text/css", headers={"ETag": state["tag"]})

    @app.get("/tagged-pieces")
    def tagged_pieces():
        b = state["body"]
        return StreamingResponse(iter([b[:3000], b[3000:]]), media_type="text/css", headers={"ETag": state["tag"]})
    app.add_middleware(compress.Gzip)
    return TestClient(app)


def test_an_answer_with_an_etag_is_gzipped_once_and_kept_until_the_etag_changes(monkeypatch):
    calls = []
    real = compress.zlib.compress
    monkeypatch.setattr(compress.zlib, "compress", lambda *a: calls.append(1) or real(*a))
    state = {"body": b"a{color:red}" * 800, "tag": '"one"'}
    c = _tagged_app(state)
    for path in ("/tagged", "/tagged-pieces", "/tagged", "/tagged-pieces"):
        r, body = _raw(c, path, GZ)
        assert gzip.decompress(body) == state["body"] and r.headers["etag"] == 'W/"one"', path
        assert int(r.headers["content-length"]) == len(body)
    assert len(calls) == 2                                          # once for each address
    state.update(body=b"b{color:blue}" * 800, tag='"two"')
    r, body = _raw(c, "/tagged", GZ)
    assert gzip.decompress(body) == state["body"] and r.headers["etag"] == 'W/"two"' and len(calls) == 3
    r, body = _raw(c, "/tagged", PLAIN)
    assert body == state["body"] and "content-encoding" not in r.headers


def test_kept_copies_are_limited_in_size(monkeypatch):
    monkeypatch.setattr(compress, "_kept", compress.collections.OrderedDict())
    monkeypatch.setattr(compress, "_kept_size", 0)
    monkeypatch.setattr(compress, "CACHE_MAX", 2500)
    for i in range(5):
        compress._keep((f"/{i}", b""), b'"t"', b"x" * 1000)
    assert list(compress._kept) == [("/3", b""), ("/4", b"")] and compress._kept_size == 2000
    compress._keep(("/4", b""), b'"u"', b"y" * 10)
    assert compress._kept_copy(("/4", b""), b'"t"') is None and compress._kept_copy(("/4", b""), b'"u"') == b"y" * 10
    assert compress._kept_size == 1010


def test_big_bodies_are_gzipped_off_the_event_loop(monkeypatch):
    sent = []
    real = compress.anyio.to_thread.run_sync

    async def spy(fn, *args, **kw):
        if args and isinstance(args[0], bytes):                     # not FastAPI running an endpoint
            sent.append(len(args[0]))
        return await real(fn, *args, **kw)
    monkeypatch.setattr(compress.anyio.to_thread, "run_sync", spy)
    monkeypatch.setattr(compress, "THREAD_MIN", 4000)
    c, big = _app()
    r, body = _raw(c, "/json", GZ)                                  # whole, 5 KB
    assert gzip.decompress(body) == big and sent == [len(big)]
    r, body = _raw(c, "/big-pieces", GZ)                            # in pieces: "[" is held and joins the 6 KB piece
    assert gzip.decompress(body) == b"[" + b"1," * 3000 + b"1]" and sent == [len(big), 6001]
    r, body = _raw(c, "/pieces", GZ)                                # 3 KB and 1.5 KB: both stay on the loop
    assert gzip.decompress(body) == b"body{}" * 500 + b"p{}" * 500 and len(sent) == 2
