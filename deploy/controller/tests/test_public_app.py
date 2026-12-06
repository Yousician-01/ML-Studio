import asyncio
import importlib
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from deploy.controller.app import create_app
from deploy.controller.state import COOKIE, Settings
from deploy.controller.tests.test_controller import ORIGIN, FakeRuntime, wait_for


def test_anonymous_session_owned_csrf_upload_code_and_training_limits(tmp_path):
    settings = Settings(state_dir=tmp_path, public=True, reap_interval=3600, training_attempts=1)
    seen = []

    def upstream(request):
        seen.append(request)
        return httpx.Response(200, json={"status": "ok"})

    app = create_app(settings, runtime=FakeRuntime(), proxy_transport=httpx.MockTransport(upstream))
    with TestClient(app, base_url=ORIGIN) as client:
        page = client.get("/__controller").text
        assert 'id="token"' not in page and "playground" in page.lower()
        assert client.post("/__controller/sessions").status_code == 403
        assert client.post("/__controller/sessions", headers={"Origin": "null"}).status_code == 403
        result = client.post("/__controller/sessions", headers={"Origin": ORIGIN})
        assert result.status_code == 202
        sid = result.json()["id"]
        token = client.cookies.get(COOKIE)
        wait_for(
            lambda: client.get("/__controller/session").json(), lambda r: r["status"] == "ready"
        )
        expires = app.state.manager.store.get(sid)["expires"]
        client.get("/__controller/session")
        assert app.state.manager.store.get(sid)["expires"] == expires
        assert client.get("/api/v1/projects").headers["cache-control"] == "no-store"
        prefix = "/api/v1/projects/" + "a" * 32
        for path in (prefix + "/dataset", prefix + "/code-runs", prefix + "/code-drafts"):
            assert client.post(path, headers={"Origin": ORIGIN}, content=b"{}").status_code == 403
        assert client.get(prefix + "/code-drafts/active").status_code == 200
        assert client.get("/").status_code == 200
        assert client.get("/_next/static/chunks/app.js").status_code == 200
        run = {
            "request_id": str(uuid4()),
            "expected_revision": 1,
            "expected_source_sha256": "sha256:" + "a" * 64,
            "expected_plan_sha256": "sha256:" + "b" * 64,
        }
        for _ in range(2):
            assert (
                client.post(prefix + "/runs", headers={"Origin": ORIGIN}, json=run).status_code
                == 200
            )
        assert (
            client.post(
                "/api/v1/projects/" + "b" * 32 + "/runs", headers={"Origin": ORIGIN}, json=run
            ).status_code
            == 429
        )
        run["request_id"] = str(uuid4())
        assert (
            client.post(prefix + "/runs", headers={"Origin": ORIGIN}, json=run).status_code == 429
        )
        assert (
            client.patch(prefix, headers={"Origin": ORIGIN}, content=b"x" * 65537).status_code
            == 413
        )
        client.cookies.clear()
        assert client.get("/__controller/sessions/" + sid).status_code == 404
        assert client.get("/api/v1/projects").status_code == 401
        client.cookies.set(COOKIE, token)
        assert client.delete("/__controller/session", headers={"Origin": ORIGIN}).status_code == 202


def test_rate_limits_not_bypassed_by_forwarded_ip_and_secure_cookie(tmp_path):
    settings = Settings(
        state_dir=tmp_path,
        public=True,
        origin="https://demo.example",
        creation_limit=1,
        reap_interval=3600,
    )
    app = create_app(settings, runtime=FakeRuntime())
    with TestClient(app, base_url=settings.origin) as client:
        headers = {"Origin": settings.origin, "X-Forwarded-For": "1.2.3.4"}
        result = client.post("/__controller/sessions", headers=headers)
        assert result.status_code == 202
        assert "Secure" in result.headers["set-cookie"]
        assert "HttpOnly" in result.headers["set-cookie"]
        assert "SameSite=strict" in result.headers["set-cookie"]
        client.cookies.clear()
        headers["X-Forwarded-For"] = "5.6.7.8"
        assert client.post("/__controller/sessions", headers=headers).status_code == 429


def test_public_request_rate(tmp_path):
    settings = Settings(state_dir=tmp_path, public=True, request_limit=1)
    app = create_app(settings, runtime=FakeRuntime())
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/__controller").status_code == 200
        response = client.get("/__controller")
        assert response.status_code == 429
        assert response.headers["cache-control"] == "no-store"


def test_external_website_navigation_allowed_but_cross_site_fetch_denied(tmp_path):
    app = create_app(Settings(state_dir=tmp_path, public=True), runtime=FakeRuntime())
    with TestClient(app, base_url=ORIGIN) as client:
        headers = {
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
        }
        assert client.get("/__controller", headers=headers).status_code == 200
        headers["Sec-Fetch-Mode"] = "cors"
        assert client.get("/__controller", headers=headers).status_code == 403


def test_stalled_creation_and_public_body_deadlines(tmp_path, monkeypatch):
    module = importlib.import_module("deploy.controller.app")
    monkeypatch.setattr(module, "BODY_TIMEOUT_SECONDS", 0.02)
    app = create_app(Settings(state_dir=tmp_path, public=True), runtime=FakeRuntime())

    async def stalled():
        yield b"{"
        await asyncio.sleep(2)

    async def run():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={"Origin": ORIGIN}
            ) as client:
                result = await client.post("/__controller/sessions", content=stalled())
                assert result.status_code == 408
                assert not app.state.manager.store.active()
                created = await client.post("/__controller/sessions")
                assert created.status_code == 202
                sid = created.json()["id"]
                for _ in range(100):
                    if app.state.manager.store.get(sid)["status"] == "ready":
                        break
                    await asyncio.sleep(0.01)
                result = await client.patch("/api/v1/projects/" + "a" * 32, content=stalled())
                assert result.status_code == 408

    asyncio.run(run())


def test_concurrent_stream_limit_and_release_after_stream_or_connection_failure(tmp_path):
    async def run():
        gate = asyncio.Event()
        entered = 0
        fail = False

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                await gate.wait()
                yield b"ok"

        async def upstream(request):
            nonlocal entered
            if fail:
                raise httpx.ConnectError("fixture unavailable", request=request)
            entered += 1
            return httpx.Response(200, stream=Stream())

        app = create_app(
            Settings(state_dir=tmp_path, public=True),
            runtime=FakeRuntime(),
            proxy_transport=httpx.MockTransport(upstream),
        )
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={"Origin": ORIGIN}
            ) as client:
                created = await client.post("/__controller/sessions")
                sid = created.json()["id"]
                for _ in range(100):
                    if app.state.manager.store.get(sid)["status"] == "ready":
                        break
                    await asyncio.sleep(0.01)
                jobs = [asyncio.create_task(client.get("/api/v1/projects")) for _ in range(4)]
                try:
                    async with asyncio.timeout(3):
                        while entered < 4:
                            await asyncio.sleep(0.01)
                    assert (await client.get("/api/v1/projects")).status_code == 429
                finally:
                    gate.set()
                    results = await asyncio.gather(*jobs)
                assert all(r.status_code == 200 for r in results)
                assert (await client.get("/api/v1/projects")).status_code == 200
                fail = True
                for _ in range(5):
                    assert (await client.get("/api/v1/projects")).status_code == 502
                fail = False
                assert (await client.get("/api/v1/projects")).status_code == 200

    asyncio.run(run())
