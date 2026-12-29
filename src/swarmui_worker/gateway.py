"""Authenticated reverse proxy in front of a loopback-only SwarmUI.

SwarmUI treats every loopback caller as its local admin, and cloud providers publish a worker's port
on the open internet (RunPod's proxy docs say plainly to put auth in the application). So nothing
reaches SwarmUI unless it carries the current worker token:

- `Authorization: Bearer <token>`: what core SwarmUI's swarm backend sends, on HTTP and WebSocket
  alike (its `AuthorizationHeader` setting).
- An HttpOnly cookie, set only by the optional one-time `?worker_token=` browser login.

With no token set (between leases), every request is refused. Rotating the token closes every open
connection, so whoever held the previous lease is cut off at once.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import ssl
import time
from typing import Mapping, Optional
from urllib.parse import urlencode

import aiohttp
from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

from . import logs
from .preparation import JOB_ID, ModelPreparation

log = logging.getLogger("swarmui_worker.gateway")

COOKIE_NAME = "swarmui_worker_token"
WS_HEARTBEAT_SECONDS = 20.0
URL_LOGIN_PARAM = "worker_token"
PREPARE_PATH = "/worker/prepare-models"
CANCEL_PATH = "/worker/cancel-model-preparation"

# Never forwarded upstream: hop-by-hop headers, plus our own credentials (SwarmUI never needs them and
# must not log them) and client-supplied forwarding headers (SwarmUI trusts the socket address only).
_HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade", "host", "content-length",
}
_STRIPPED_REQUEST = _HOP_BY_HOP | {"authorization", "forwarded", "x-forwarded-for", "x-forwarded-host",
                                   "x-forwarded-proto", "x-real-ip"}
# Bodies pass through undecoded (auto_decompress=False), so Content-Encoding is kept as-is.
_STRIPPED_RESPONSE = _HOP_BY_HOP


def _tokens_match(given: Optional[str], expected: Optional[str]) -> bool:
    if not given or not expected:
        return False
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def _forward_headers(headers: Mapping[str, str], stripped: set[str]) -> CIMultiDict:
    # A multidict, so repeated headers (e.g. several Set-Cookie) all survive.
    return CIMultiDict((k, v) for k, v in headers.items() if k.lower() not in stripped)


def _without_worker_cookie(headers: CIMultiDict) -> CIMultiDict:
    """Drops only our own cookie; SwarmUI's cookies pass through untouched."""
    cookies = headers.getall("Cookie", [])
    if not cookies:
        return headers
    del headers["Cookie"]
    kept = []
    for line in cookies:
        for part in line.split(";"):
            if part.strip() and part.split("=", 1)[0].strip() != COOKIE_NAME:
                kept.append(part.strip())
    if kept:
        headers["Cookie"] = "; ".join(kept)
    return headers


def _is_https(request: web.Request) -> bool:
    # TLS usually ends at the provider's proxy, which says so in X-Forwarded-Proto.
    return request.secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"


class Gateway:
    """The public-facing proxy. One per worker process."""

    def __init__(self, upstream_port: int, allow_url_login: bool = False):
        self._upstream = f"http://127.0.0.1:{upstream_port}"
        self._allow_url_login = allow_url_login
        self._token: Optional[str] = None
        self._upstream_ready = False
        self._sockets: set[web.WebSocketResponse] = set()
        self._requests: set[asyncio.Task] = set()
        self._client: Optional[aiohttp.ClientSession] = None
        self._runner: Optional[web.AppRunner] = None
        self.preparation: Optional[ModelPreparation] = None

    # ── Token lifecycle ─────────────────────────────────────────────────────

    async def set_token(self, token: Optional[str]) -> None:
        """Replaces the accepted token (None refuses everything) and drops every open connection."""
        old = self._token
        self._token = token
        if token:
            logs.register_secret(token)
        if old and old != token:
            await self.close_connections()
            logs.forget_secret(old)

    def set_upstream_ready(self, ready: bool) -> None:
        """Until SwarmUI answers, authenticated requests get a clean 503 instead of a connect error."""
        self._upstream_ready = ready

    async def close_connections(self) -> None:
        """Closes every proxied WebSocket and cancels every in-flight HTTP request, e.g. when a lease ends."""
        for task in list(self._requests):
            task.cancel()
        self._requests.clear()
        for ws in list(self._sockets):
            await ws.close(code=aiohttp.WSCloseCode.GOING_AWAY, message=b"lease ended")
        self._sockets.clear()

    # ── Server lifecycle ────────────────────────────────────────────────────

    def make_app(self) -> web.Application:
        """Builds the aiohttp application (exposed for tests)."""
        app = web.Application(client_max_size=0)
        app.router.add_route("*", "/{tail:.*}", self._handle)
        app.on_startup.append(self._on_startup)
        app.on_cleanup.append(self._on_cleanup)
        return app

    async def start(self, host: str, port: int, tls_cert: str = "", tls_key: str = "") -> None:
        """Starts listening, over TLS when a certificate is given."""
        context = None
        if tls_cert:
            context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(tls_cert, tls_key)
        self._runner = web.AppRunner(self.make_app(), access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, host, port, ssl_context=context).start()
        log.info("Gateway listening on %s://%s:%d", "https" if context else "http", host, port)

    async def stop(self) -> None:
        """Stops listening and closes every connection."""
        await self.close_connections()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _on_startup(self, app: web.Application) -> None:
        # No total timeout: a generation can legitimately run for many minutes.
        self._client = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=10),
                                             auto_decompress=False)

    async def _on_cleanup(self, app: web.Application) -> None:
        if self._client is not None:
            await self._client.close()

    # ── Request handling ────────────────────────────────────────────────────

    def _presented_token(self, request: web.Request) -> Optional[str]:
        auth = request.headers.get("Authorization", "")
        if auth[:7].lower() == "bearer ":
            return auth[7:].strip()
        return request.cookies.get(COOKIE_NAME)

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        started = time.monotonic()
        response = await self._dispatch(request)
        # Path only: the query string may carry a login token.
        log.debug("%s %s -> %s in %.0fms", request.method, request.path, response.status,
                  (time.monotonic() - started) * 1000)
        return response

    async def _dispatch(self, request: web.Request) -> web.StreamResponse:
        if self._allow_url_login and URL_LOGIN_PARAM in request.query:
            return self._url_login(request)
        if not _tokens_match(self._presented_token(request), self._token):
            return web.json_response({"error": "unauthorized", "error_id": "worker_unauthorized"}, status=401,
                                     headers={"WWW-Authenticate": 'Bearer realm="swarmui-worker"'})
        if not self._upstream_ready:
            return web.json_response({"error": "SwarmUI is still starting", "error_id": "worker_starting"},
                                     status=503, headers={"Retry-After": "5"})
        prepare = request.path in (PREPARE_PATH, CANCEL_PATH)
        if not prepare and self.preparation and not self.preparation.listing_ready:
            return web.json_response({"error": "Model list unavailable", "error_id": "worker_refreshing"},
                                     status=503, headers={"Retry-After": "1"})
        if not prepare and request.headers.get("Upgrade", "").lower() == "websocket":
            return await self._proxy_websocket(request)
        task = asyncio.current_task()
        self._requests.add(task)
        try:
            if prepare:
                return await self._prepare_models(request)
            return await self._proxy_http(request)
        finally:
            self._requests.discard(task)

    async def _prepare_models(self, request: web.Request) -> web.Response:
        preparation = self.preparation
        if preparation is None:
            return web.json_response({"state": "failed", "error": "disabled"}, status=404)
        # Require the server-to-server credential here even if browser sign-in is enabled.
        if not request.headers.get("Authorization", "").lower().startswith("bearer "):
            return web.json_response({"state": "failed", "error": "unauthorized"}, status=401)
        if request.method == "POST":
            try:
                body = json.loads(await request.clone(client_max_size=65536).read())
                if request.path == PREPARE_PATH:
                    return web.json_response(preparation.submit(body))
                if (not isinstance(body, dict) or body.keys() != {"id"} or not isinstance(body["id"], str)
                        or not JOB_ID.fullmatch(body["id"])):
                    raise ValueError
                return web.json_response(preparation.cancel(body["id"]))
            except (ValueError, RecursionError):
                return web.json_response({"state": "failed", "error": "invalid_manifest"}, status=400)
        return web.json_response({"state": "failed", "error": "unsupported_request"}, status=400)

    def _upstream_url(self, request: web.Request, scheme: str = "http") -> URL:
        """The upstream URL, still percent-encoded (so `?`, `#` and `%` in names survive), minus any login token."""
        rel = request.rel_url
        if URL_LOGIN_PARAM in rel.query:
            rel = rel.without_query_params(URL_LOGIN_PARAM)
        return URL(self._upstream.replace("http", scheme, 1) + rel.raw_path_qs, encoded=True)

    def _url_login(self, request: web.Request) -> web.StreamResponse:
        if not _tokens_match(request.query.get(URL_LOGIN_PARAM), self._token):
            return web.json_response({"error": "unauthorized", "error_id": "worker_unauthorized"}, status=401)
        rest = {k: v for k, v in request.query.items() if k != URL_LOGIN_PARAM}
        location = request.path + (f"?{urlencode(rest)}" if rest else "")
        response = web.Response(status=303, headers={"Location": location})
        response.set_cookie(COOKIE_NAME, self._token, httponly=True, secure=_is_https(request), samesite="Strict",
                            path="/")
        return response

    async def _proxy_http(self, request: web.Request) -> web.StreamResponse:
        assert self._client is not None
        url = self._upstream_url(request)
        headers = _without_worker_cookie(_forward_headers(request.headers, _STRIPPED_REQUEST))
        # Buffered, not streamed: SwarmUI's API rejects requests without an exact Content-Length, which a
        # chunked upload would not carry. API bodies are JSON; responses still stream.
        data = await request.read() if request.body_exists else None
        # Only compress if the client asked to: the upstream client would otherwise add its own
        # Accept-Encoding, and the compressed body would reach a client that cannot decode it.
        if "Accept-Encoding" not in headers:
            headers["Accept-Encoding"] = "identity"
        try:
            async with self._client.request(request.method, url, headers=headers, data=data,
                                            allow_redirects=False) as upstream:
                response = web.StreamResponse(status=upstream.status, reason=upstream.reason,
                                              headers=_forward_headers(upstream.headers, _STRIPPED_RESPONSE))
                await response.prepare(request)
                async for chunk in upstream.content.iter_chunked(64 * 1024):
                    await response.write(chunk)
                await response.write_eof()
                return response
        except aiohttp.ClientConnectionError as ex:
            log.warning("Upstream SwarmUI unreachable for %s: %s", request.path, ex)
            return web.json_response({"error": "SwarmUI is not reachable", "error_id": "worker_upstream_down"},
                                     status=502)

    async def _proxy_websocket(self, request: web.Request) -> web.StreamResponse:
        assert self._client is not None
        # Model loading can be silent for minutes. Protocol pings keep the provider proxy
        # alive without inventing generation progress or counting as GPU activity.
        client_ws = web.WebSocketResponse(max_msg_size=0, autoping=True, heartbeat=WS_HEARTBEAT_SECONDS)
        token = self._token
        # Tracked before the handshake, so a token rotation during it still closes this socket.
        self._sockets.add(client_ws)
        try:
            await client_ws.prepare(request)
            if self._token != token:
                return client_ws
            url = self._upstream_url(request, "ws")
            headers = _without_worker_cookie(_forward_headers(request.headers, _STRIPPED_REQUEST | {
                "sec-websocket-key", "sec-websocket-version", "sec-websocket-extensions"}))
            async with self._client.ws_connect(url, headers=headers, max_msg_size=0, autoping=True) as upstream_ws:
                async def pump(source, sink) -> None:
                    async for msg in source:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await sink.send_str(msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            await sink.send_bytes(msg.data)
                        else:
                            break
                tasks = [asyncio.create_task(pump(client_ws, upstream_ws)),
                         asyncio.create_task(pump(upstream_ws, client_ws))]
                _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
        except aiohttp.ClientError as ex:
            log.warning("Upstream WebSocket failed for %s: %s", request.path, ex)
        finally:
            self._sockets.discard(client_ws)
            if client_ws.prepared and not client_ws.closed:
                await client_ws.close()
        return client_ws
