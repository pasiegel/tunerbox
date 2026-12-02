"""Gzip for the pages, scripts, styles and JSON, never for video.

The TV page's script, its styles and Setup's script are about 600 KB together, and /api/guide sends every
description; on a TV or phone over Wi-Fi they're several times smaller gzipped. Only the text types listed in
TEXT are compressed, so an MPEG-TS stream, an HLS playlist or segment, a recording, a picture and the phone
remote's event stream all pass through untouched. Only a client that says Accept-Encoding: gzip gets it, so
a client that doesn't (an older Roku app, curl) gets exactly what it got before.

A plain ASGI middleware rather than Starlette's GZipMiddleware: requirements.txt allows FastAPI versions
whose Starlette compresses every type it's handed, and an allowlist can't be wrong about a new video type.

Gzipping a big answer takes real time (the 12-hour guide, about 10 MB, takes about 100 ms), so bodies over
THREAD_MIN are gzipped on a worker thread: zlib lets other threads run while it works, so the event loop, and
every stream it's relaying, carries on meanwhile. An answer with an ETag (the TV script, the static files) is
the same bytes every time until the ETag changes, so its gzipped copy is kept and sent again as it is.
"""
import collections
import zlib

import anyio

TEXT = {"application/json", "text/html", "text/css", "text/javascript", "application/javascript",
        "text/plain", "image/svg+xml", "application/manifest+json", "application/xml", "text/xml"}
MIN_SIZE = 1024         # smaller answers aren't worth it
LEVEL = 5               # most of level 9's saving for a fraction of the work
THREAD_MIN = 256 * 1024 # bodies at least this big are gzipped on a worker thread
CACHE_BODY_MAX = 2 * 1024 * 1024    # an answer with an ETag up to this size is gzipped whole and kept
CACHE_MAX = 8 * 1024 * 1024         # total gzipped bytes kept; the least recently used go first

_kept = collections.OrderedDict()   # (path, query) -> (etag, gzipped body); one ETag per address
_kept_size = 0


class Gzip:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("GET", "POST"):
            return await self.app(scope, receive, send)
        headers = dict(scope["headers"])
        if b"gzip" not in headers.get(b"accept-encoding", b"").lower() or b"range" in headers:
            return await self.app(scope, receive, send)

        # An answer's body comes in one message (Response) or in pieces (FileResponse's 64 KB reads, and every
        # answer that passes through an @app.middleware("http") function). The start message and the first
        # bytes are held until there are MIN_SIZE of them or the body ends: a small answer then goes out as it
        # was, a whole one gets a Content-Length, and a longer one in pieces is gzipped as it streams (chunked).
        held = None             # an eligible answer's start message, until it's decided
        pending = bytearray()   # the body bytes held with it
        comp = None             # a zlib compressor, once gzipping
        key = etag = None       # where a whole gzipped answer is kept, if it has an ETag
        done = False            # a kept copy has been sent: the app's own body is dropped

        async def wrapped(message):
            nonlocal held, pending, comp, key, etag, done
            if done:
                return
            if message["type"] == "http.response.start":
                h = {k.lower(): v for k, v in message.get("headers", [])}
                ctype = h.get(b"content-type", b"").split(b";")[0].strip().decode("latin-1").lower()
                if message["status"] == 200 and ctype in TEXT and b"content-encoding" not in h:
                    etag = h.get(b"etag")
                    if etag and scope["method"] == "GET":
                        key = (scope["path"], scope.get("query_string", b""))
                        gz = _kept_copy(key, etag)
                        if gz is not None:
                            done = True
                            await send({**message, "headers": _headers(message["headers"], len(gz))})
                            return await send({"type": "http.response.body", "body": gz, "more_body": False})
                    held = message
                    return
                return await send(message)
            if message["type"] != "http.response.body":
                return await send(message)
            body, more = message.get("body", b""), message.get("more_body", False)
            if held is not None:
                pending += body
                if more:
                    if key is not None and len(pending) <= CACHE_BODY_MAX:
                        return                      # one to keep: gzipped once it's all here
                    if len(pending) < MIN_SIZE:
                        return                      # not enough to decide yet
                first, body, held, pending = held, bytes(pending), None, bytearray()
                if not more:                        # the whole body is here
                    if len(body) < MIN_SIZE:
                        await send(first)
                        return await send({"type": "http.response.body", "body": body, "more_body": False})
                    body = await _off_loop(zlib.compress, body, body, LEVEL, 31)   # 31: gzip header and trailer
                    if key is not None:
                        _keep(key, etag, body)
                    await send({**first, "headers": _headers(first["headers"], len(body))})
                    return await send({"type": "http.response.body", "body": body, "more_body": False})
                comp = zlib.compressobj(LEVEL, zlib.DEFLATED, 31)
                await send({**first, "headers": _headers(first["headers"], None)})
            if comp is None:
                return await send(message)
            out = await _off_loop(comp.compress, body, body)
            if not more:
                out += comp.flush()
            await send({"type": "http.response.body", "body": out, "more_body": more})

        await self.app(scope, receive, wrapped)


async def _off_loop(fn, body, *args):
    """fn(*args), on a worker thread when `body` is big enough to hold up the event loop."""
    if len(body) >= THREAD_MIN:
        return await anyio.to_thread.run_sync(fn, *args)
    return fn(*args)


def _kept_copy(key, etag):
    hit = _kept.get(key)
    if hit is None or hit[0] != etag:
        return None
    _kept.move_to_end(key)
    return hit[1]


def _keep(key, etag, gz):
    global _kept_size
    old = _kept.pop(key, None)
    if old is not None:
        _kept_size -= len(old[1])
    _kept[key] = (etag, gz)
    _kept_size += len(gz)
    while _kept_size > CACHE_MAX and len(_kept) > 1:
        _kept_size -= len(_kept.popitem(last=False)[1][1])


def _headers(raw, length):
    """The start message's headers for a gzipped body: `length` its size (None: unknown, sent chunked)."""
    out = []
    for k, v in raw:
        lk = k.lower()
        if lk == b"content-length":
            continue
        if lk == b"etag" and not v.startswith(b"W/"):
            v = b"W/" + v                   # not the same bytes as the file: a weak validator
        if lk == b"vary":
            continue
        out.append((k, v))
    vary = [v for k, v in raw if k.lower() == b"vary"]
    out.append((b"vary", (vary[0] + b", Accept-Encoding") if vary and b"accept-encoding" not in vary[0].lower()
                else (vary[0] if vary else b"Accept-Encoding")))
    out.append((b"content-encoding", b"gzip"))
    if length is not None:
        out.append((b"content-length", str(length).encode()))
    return out
