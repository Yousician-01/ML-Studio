"""Private host Runtime Controller. It delegates all product traffic to existing stacks."""

import asyncio
import hmac
import ipaddress
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from deploy.controller.manager import Manager, PresenceChecking
from deploy.controller.state import COOKIE, AdmissionClosed, CapacityFull, RateLimited, Settings

LAUNCHER = """<!doctype html><html lang="en"><meta charset="utf-8">
<title>ML Studio Runtime Controller</title><h1>Start a private ML Studio session</h1>
<p>This controller is for private testing. Enter the operator access token.</p>
<form id="start"><input id="token" type="password" autocomplete="off"
 aria-label="Operator access token" required>
<button>Start session</button></form>
<button id="stop">Stop current session</button> <a href="/">Open workspace</a>
<p id="status" role="status"></p>
<script>
const status = document.getElementById('status');
let openWhenReady = false;
async function poll() {
 const r = await fetch('/__controller/session', {cache:'no-store'});
 if (!r.ok) return;
 const session = await r.json();
 status.textContent = session.status + (session.reason ? ': ' + session.reason : '');
 if (session.status === 'ready' && openWhenReady) { location.replace('/'); return; }
 if (session.status !== 'terminated') setTimeout(poll, 1000);
}
document.getElementById('start').onsubmit = async event => {
 event.preventDefault();
 try {
  const input = document.getElementById('token');
  const r = await fetch('/__controller/sessions', {
   method:'POST', headers:{Authorization:'Bearer '+input.value}
  });
  input.value = '';
  if (!r.ok) { status.textContent = (await r.json()).detail; return; }
  for (const key of Object.keys(sessionStorage)) {
   if (key.startsWith('mlstudio:')) sessionStorage.removeItem(key);
  }
  openWhenReady = true;
  status.textContent = 'Starting existing application containers...'; poll();
 } catch { status.textContent = 'Controller unavailable. Reload before trying again.'; }
};
document.getElementById('stop').onclick = async () => {
 openWhenReady = false;
 try {
  const r = await fetch('/__controller/session', {method:'DELETE'});
  if (!r.ok) { status.textContent = (await r.json()).detail; return; }
  poll();
 } catch { status.textContent = 'Controller unavailable.'; }
};
poll();
</script></html>"""
PUBLIC_LAUNCHER = (
    LAUNCHER.replace("Start a private ML Studio session", "Start an ML Studio playground session")
    .replace(
        "This controller is for private testing. Enter the operator access token.",
        "Temporary public playground: preloaded synthetic datasets, bounded visual training. "
        "Uploads and manual Python execution are unavailable. Sessions expire automatically; "
        "do not enter personal or confidential information.",
    )
    .replace(
        '<input id="token" type="password" autocomplete="off"\n'
        ' aria-label="Operator access token" required>',
        "",
    )
    .replace("headers:{Authorization:'Bearer '+input.value}", "headers:{}")
    .replace("  input.value = '';", "  if (input) input.value = '';")
    .replace(
        " if (session.status !== 'terminated') setTimeout(poll, 1000);",
        " if (session.status === 'ready') "
        "await fetch('/__controller/session/heartbeat', {method:'POST'});\n"
        " if (session.status !== 'terminated') "
        "setTimeout(poll, session.status === 'ready' ? 30000 : 1000);",
    )
)

BODY_TIMEOUT_SECONDS = 10

HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


def description(row):
    return {
        "id": row["id"],
        "status": row["status"],
        "reason": row["reason"],
        "expires_at": datetime.fromtimestamp(row["expires"], UTC).isoformat(),
        "url": "/",
    }


def create_app(settings=None, *, runtime=None, proxy_transport=None):
    settings = settings or Settings.from_environment()
    public = urlsplit(settings.origin)

    @asynccontextmanager
    async def lifespan(app):
        app.state.manager = Manager(settings, runtime)
        try:
            yield
        finally:
            await asyncio.to_thread(app.state.manager.close)

    app = FastAPI(
        title="ML Studio Runtime Controller",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    launcher = PUBLIC_LAUNCHER if settings.public else LAUNCHER
    inflight = {}

    def rate_error():
        return HTTPException(
            429, "Playground allowance reached; try later.", headers={"Retry-After": "60"}
        )

    @app.middleware("http")
    async def boundary(request, call_next):
        response = None
        if request.headers.get("host", "").lower() != public.netloc.lower():
            response = JSONResponse({"detail": "Unrecognized controller Host."}, status_code=400)
        elif (
            request.method not in {"GET", "HEAD", "OPTIONS"}
            and request.headers.get("origin") != settings.origin
        ) or (
            request.headers.get("sec-fetch-site") == "cross-site"
            and not (
                request.method in {"GET", "HEAD"}
                and request.headers.get("sec-fetch-mode") == "navigate"
                and request.headers.get("sec-fetch-dest") == "document"
            )
        ):
            response = JSONResponse(
                {"detail": "A same-origin request is required."}, status_code=403
            )
        elif settings.public:
            peer = request.client.host if request.client else "unknown"
            administrative = (
                peer in {"127.0.0.1", "::1"}
                and request.url.path.startswith("/__controller/infrastructure/")
                and settings.infrastructure_token
                and hmac.compare_digest(
                    request.headers.get("authorization", ""),
                    "Bearer " + settings.infrastructure_token,
                )
            )
            if settings.proxy_secret and not administrative:
                supplied = request.headers.get("x-mlstudio-proxy-secret", "")
                if peer not in {"127.0.0.1", "::1"} or not hmac.compare_digest(
                    supplied.encode(), settings.proxy_secret.encode()
                ):
                    return JSONResponse({"detail": "Trusted proxy required."}, status_code=403)
                try:
                    peer = str(ipaddress.ip_address(request.headers.get("x-mlstudio-client", "")))
                except ValueError:
                    return JSONResponse({"detail": "Invalid client identity."}, status_code=403)
            key = app.state.manager.store.client_key(peer)
            request.state.client_key = key
            try:
                app.state.manager.store.limit(
                    "requests:global", settings.request_limit * settings.capacity
                )
                app.state.manager.store.limit("requests:" + key, settings.request_limit)
            except RateLimited:
                response = JSONResponse(
                    {"detail": "Request rate exceeded; try later."},
                    status_code=429,
                    headers={"Retry-After": "60"},
                )
        if response is None:
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "Cookie"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        if public.scheme == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    def owner(request, sid=None, *, missing=404):
        row = app.state.manager.store.authorize(request.cookies.get(COOKIE), sid)
        if row is None:
            raise HTTPException(missing, "Session not found.")
        return row

    def usable(row):
        manager = app.state.manager
        if row["expires"] <= time.time():
            manager.stop(row["id"], "expired")
            raise HTTPException(
                410, "Session expired. Open /__controller to start another session."
            )
        if row["status"] in {"stopping", "terminated"}:
            raise HTTPException(410, "Session is no longer available. Open /__controller.")

    @app.get("/__controller", response_class=HTMLResponse)
    async def launch_page():
        return launcher

    @app.get("/__controller/presence")
    async def presence_mode():
        return {"enabled": settings.public}

    @app.post("/__controller/session/heartbeat", status_code=204)
    async def heartbeat(request: Request):
        row = owner(request)
        gate = app.state.manager.infrastructure
        if (
            not settings.public
            or (gate is not None and gate.draining())
            or not app.state.manager.store.heartbeat(row["id"])
        ):
            raise HTTPException(410, "Session expired. Return to the launcher.")
        from fastapi import Response

        return Response(status_code=204)

    @app.get("/__controller/health")
    async def health():
        return {"status": "ok"}

    def infrastructure(request):
        gate = app.state.manager.infrastructure
        if gate is None:
            raise HTTPException(404, "Infrastructure integration is disabled.")
        supplied = request.headers.get("authorization", "")
        expected = "Bearer " + settings.infrastructure_token
        if len(supplied) > 512 or not hmac.compare_digest(supplied.encode(), expected.encode()):
            raise HTTPException(401, "Infrastructure authorization required.")
        return gate

    async def infrastructure_health(gate):
        ready = False
        if not gate.draining():
            ready = await asyncio.to_thread(app.state.manager.runtime.available)
        return {
            "ready": bool(ready) and not gate.draining(),
            "accepting": not gate.draining(),
            "public": settings.public,
        }

    @app.get("/__controller/infrastructure/health")
    async def host_health(request: Request):
        return await infrastructure_health(infrastructure(request))

    @app.post("/__controller/infrastructure/reserve")
    async def reserve_launch(request: Request):
        gate = infrastructure(request)
        gate.reserve()
        return await infrastructure_health(gate)

    @app.post("/__controller/infrastructure/idle")
    async def host_idle(request: Request):
        # The HTTPS edge also blocks this route; host monitor uses loopback.
        return {"stop": infrastructure(request).claim_idle()}

    @app.post("/__controller/sessions", status_code=202)
    async def create(request: Request):
        manager = app.state.manager
        expected = "Bearer " + manager.store.access_token
        supplied = request.headers.get("authorization", "")
        if not settings.public and (
            len(supplied) > 512
            or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))
        ):
            raise HTTPException(401, "A valid private controller access token is required.")
        size = 0
        body = bytearray()
        try:
            async with asyncio.timeout(BODY_TIMEOUT_SECONDS):
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > 4096:
                        raise HTTPException(413, "Session request is too large.")
                    body.extend(chunk)
        except TimeoutError:
            raise HTTPException(408, "Session request timed out.") from None
        if body.strip() not in (b"", b"{}"):
            raise HTTPException(422, "Session creation does not accept runtime configuration.")
        existing = manager.store.authorize(request.cookies.get(COOKIE))
        if existing and existing["status"] != "terminated":
            raise HTTPException(409, "Terminate the current session before starting another.")
        try:
            row, token = manager.create(getattr(request.state, "client_key", None))
        except RateLimited:
            raise rate_error() from None
        except AdmissionClosed:
            raise HTTPException(
                503,
                "Host is stopping. Return to the website to start it again.",
                headers={"Retry-After": "30"},
            ) from None
        except CapacityFull:
            raise HTTPException(
                429, "Runtime capacity is occupied; try later.", headers={"Retry-After": "10"}
            ) from None
        response = JSONResponse(description(row), status_code=202)
        response.set_cookie(
            COOKIE,
            token,
            httponly=True,
            secure=public.scheme == "https",
            samesite="strict",
            path="/",
            max_age=int(settings.ttl_seconds) + 300,
        )
        return response

    async def status(request, sid=None):
        row = owner(request, sid)
        if row["expires"] <= time.time() and row["status"] != "terminated":
            app.state.manager.stop(row["id"], "expired")
            row = app.state.manager.store.get(row["id"])
        elif row["status"] == "ready":
            try:
                await asyncio.to_thread(app.state.manager.resolve, row)
            except PresenceChecking:
                pass
            except (OSError, RuntimeError, ValueError):
                app.state.manager.stop(row["id"], "runtime_unavailable")
                row = app.state.manager.store.get(row["id"])
        return description(row)

    @app.get("/__controller/session")
    async def current(request: Request):
        return await status(request)

    @app.get("/__controller/sessions/{sid}")
    async def detail(sid: str, request: Request):
        return await status(request, sid)

    @app.delete("/__controller/session", status_code=202)
    @app.delete("/__controller/sessions/{sid}", status_code=202)
    async def terminate(request: Request, sid: str | None = None):
        row = owner(request, sid)
        if row["status"] != "terminated":
            app.state.manager.stop(row["id"])
        return description(app.state.manager.store.get(row["id"]))

    @app.api_route(
        "/{path:path}", methods=["GET", "HEAD", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"]
    )
    async def proxy(request: Request, path: str):
        if path.startswith("__controller"):
            raise HTTPException(404, "Controller endpoint not found.")
        if not path and not app.state.manager.store.authorize(request.cookies.get(COOKIE)):
            return HTMLResponse(launcher)
        row = owner(request, missing=401)
        usable(row)
        if row["status"] == "starting":
            if not path:
                return HTMLResponse(launcher)
            raise HTTPException(503, "Runtime is starting.", headers={"Retry-After": "2"})
        public_body = None
        if row.get("public"):
            from deploy.controller.public_policy import validate_request

            try:
                length = int(request.headers.get("content-length", "0"))
            except ValueError:
                raise HTTPException(400, "Invalid request length.") from None
            if length < 0 or length > settings.public_body_bytes:
                raise HTTPException(413, "Public request body exceeds the limit.")
            data = bytearray()
            try:
                async with asyncio.timeout(BODY_TIMEOUT_SECONDS):
                    async for chunk in request.stream():
                        if len(data) + len(chunk) > settings.public_body_bytes:
                            raise HTTPException(413, "Public request body exceeds the limit.")
                        data.extend(chunk)
            except TimeoutError:
                raise HTTPException(408, "Public request timed out.") from None
            public_body = bytes(data)
            payload = validate_request(request.method, "/" + path, public_body)
            if request.method == "POST" and path.endswith("/runs"):
                try:
                    app.state.manager.store.training_attempt(
                        row["id"], path + ":" + str(UUID(payload["request_id"]))
                    )
                except RateLimited:
                    raise HTTPException(429, "Session training attempt limit reached.") from None
            # Count complete upstream response lifetimes, not only request headers.
            if inflight.get(row["id"], 0) >= 4:
                raise HTTPException(
                    429, "Too many concurrent runtime requests.", headers={"Retry-After": "2"}
                )
        manager = app.state.manager
        with manager.guard:
            if row["id"] in manager.presence_checking:
                raise HTTPException(503, "Checking session availability. Retry shortly.")
        # Resolve on a worker thread. Cancellation must not let cleanup remove a
        # network until a still-running Docker inspection has returned.
        resolution = asyncio.create_task(asyncio.to_thread(manager.resolve, row))
        try:
            endpoint = await asyncio.shield(resolution)
        except asyncio.CancelledError:
            # Manager.resolve owns its own lease until its worker really exits.
            resolution.add_done_callback(
                lambda task: task.exception() if not task.cancelled() else None
            )
            raise
        except PresenceChecking:
            raise HTTPException(503, "Checking session availability. Retry shortly.") from None
        except (OSError, RuntimeError, ValueError):
            manager.stop(row["id"], "runtime_unavailable")
            raise HTTPException(503, "Runtime is unavailable; cleanup is scheduled.") from None
        usable(manager.store.get(row["id"]))
        try:
            if int(request.headers.get("content-length", "0")) > settings.max_body_bytes:
                raise HTTPException(413, "Request body exceeds the runtime limit.")
        except ValueError:
            raise HTTPException(400, "Invalid request length.") from None
        hops = HOP | {v.strip().lower() for v in request.headers.get("connection", "").split(",")}
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower()
            not in hops | {"host", "cookie", "authorization", "content-length", "forwarded"}
            and not k.lower().startswith(("x-forwarded-", "x-mlstudio-"))
        }
        headers["host"] = public.netloc
        target = endpoint.url
        raw = request.scope["raw_path"].decode("ascii")
        query = request.scope["query_string"].decode("ascii")
        url = target + raw + ("?" + query if query else "")

        async def body():
            total = 0
            async for chunk in request.stream():
                total += len(chunk)
                if total > settings.max_body_bytes:
                    raise HTTPException(413, "Request body exceeds the runtime limit.")
                yield chunk

        try:
            manager.acquire(row["id"])
        except PresenceChecking:
            raise HTTPException(503, "Checking session availability. Retry shortly.") from None
        except RuntimeError:
            raise HTTPException(410, "Session is no longer available.") from None
        counted = bool(row.get("public"))
        if counted:
            if inflight.get(row["id"], 0) >= 4:
                manager.release(row["id"])
                raise HTTPException(429, "Too many concurrent runtime requests.")
            inflight[row["id"]] = inflight.get(row["id"], 0) + 1

        released = False

        def release():
            nonlocal released
            if released:
                return
            released = True
            manager.release(row["id"])
            if counted:
                remaining = inflight.get(row["id"], 1) - 1
                if remaining:
                    inflight[row["id"]] = remaining
                else:
                    inflight.pop(row["id"], None)

        # Per-request clients prevent upstream cookies/connection state from
        # leaking between visitors. Never consult environment proxies or follow redirects.
        client = httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(180, connect=5),
            transport=proxy_transport,
        )

        async def revoked():
            while manager.live(row["id"]):
                await asyncio.sleep(0.25)

        watchdog = asyncio.create_task(revoked())

        async def guarded(awaitable):
            operation = asyncio.ensure_future(awaitable)
            try:
                done, _ = await asyncio.wait(
                    {operation, watchdog}, return_when=asyncio.FIRST_COMPLETED
                )
                if watchdog in done:
                    raise HTTPException(410, "Session access revoked.")
                return await operation
            finally:
                if not operation.done():
                    operation.cancel()
                    try:
                        await operation
                    except BaseException:
                        pass

        upstream = None
        cleanup = None

        async def close_connections():
            try:
                if upstream is not None:
                    await upstream.aclose()
                await client.aclose()
                # Only return the network lease after its sockets really close.
                release()
            finally:
                watchdog.cancel()

        async def close():
            nonlocal cleanup
            if cleanup is None:
                cleanup = asyncio.create_task(close_connections())
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await asyncio.shield(cleanup)
                raise

        try:
            upstream = await guarded(
                client.send(
                    client.build_request(
                        request.method,
                        url,
                        headers=headers,
                        content=public_body if public_body is not None else body(),
                    ),
                    stream=True,
                )
            )
        except HTTPException:
            await close()
            raise
        except httpx.HTTPError:
            await close()
            raise HTTPException(502, "Runtime connection failed.") from None
        except BaseException:
            await close()
            raise
        response_hops = HOP | {
            v.strip().lower() for v in upstream.headers.get("connection", "").split(",")
        }
        returned = {
            k: v
            for k, v in upstream.headers.items()
            if k.lower() not in response_hops | {"set-cookie", "cache-control"}
        }
        if "location" in returned:
            location = urlsplit(returned["location"])
            if location.netloc in {public.netloc, urlsplit(target).netloc}:
                returned["location"] = urlunsplit(
                    (public.scheme, public.netloc, location.path, location.query, location.fragment)
                )

        async def output():
            try:
                if not manager.live(row["id"]):
                    return
                if upstream.is_stream_consumed:
                    yield upstream.content
                else:
                    iterator = upstream.aiter_raw().__aiter__()
                    while True:
                        try:
                            yield await guarded(anext(iterator))
                        except StopAsyncIteration:
                            break
                        except HTTPException:
                            # Headers already sent: close the response, never
                            # connect again or relay more bytes after revocation.
                            break
            finally:
                await close()

        class LeasedResponse(StreamingResponse):
            async def __call__(self, scope, receive, send):
                # Also cover disconnect before iteration and a slow browser
                # blocked in ASGI send: neither may keep a network lease forever.
                response = asyncio.create_task(super().__call__(scope, receive, send))
                try:
                    done, _ = await asyncio.wait(
                        {response, watchdog}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if response in done:
                        await response
                finally:
                    if not response.done():
                        response.cancel()
                    await asyncio.gather(response, return_exceptions=True)
                    await close()

        return LeasedResponse(output(), status_code=upstream.status_code, headers=returned)

    return app
