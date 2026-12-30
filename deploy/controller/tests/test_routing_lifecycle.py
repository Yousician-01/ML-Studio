import asyncio
import json
from dataclasses import replace
from threading import Event
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from deploy.controller.app import create_app
from deploy.controller.endpoint import RuntimeEndpoint
from deploy.controller.manager import Manager
from deploy.controller.state import Settings
from deploy.controller.tests.test_controller import ORIGIN, FakeRuntime, wait_for
from deploy.controller.tests.test_public_routing import fixture


@pytest.mark.parametrize(
    "field,value",
    [
        ("network_id", "different"),
        ("container_id", "f" * 64),
        ("endpoint_id", "e" * 64),
        ("started_at", "restarted"),
        ("restart_count", 1),
        ("url", "http://172.22.0.4:8080"),
    ],
)
def test_reused_ip_does_not_authorize_old_session_or_new_container_incarnation(
    tmp_path, field, value
):
    manager = Manager(Settings(state_dir=tmp_path, public=True, reap_interval=3600), FakeRuntime())
    try:
        row, _ = manager.create("one")
        row = wait_for(lambda: manager.store.get(row["id"]), lambda r: r["status"] == "ready")
        endpoint = manager.resolve(row)
        manager.runtime.resolve = Mock(return_value=replace(endpoint, **{field: value}))
        with pytest.raises(RuntimeError, match="changed"):
            manager.resolve(row)
        revoked = manager.store.get(row["id"])
        # Startup's finalizer can finish teardown concurrently with this check.
        assert revoked["status"] in {"stopping", "terminated"}
        assert revoked["reason"] == "runtime_changed"
        assert not manager.live(row["id"])
        manager.schedule(row["id"], "stop")
        wait_for(lambda: manager.store.get(row["id"]), lambda r: r["status"] == "terminated")
        manager.runtime.resolve = Mock(return_value=endpoint)
        other, _ = manager.create("two")
        other = wait_for(lambda: manager.store.get(other["id"]), lambda r: r["status"] == "ready")
        assert (
            manager.resolve(other) == endpoint
        )  # simulated reused address after completed teardown
        with pytest.raises(RuntimeError, match="revoked"):
            manager.resolve(row)  # old ID cannot acquire even if Docker IP was reused
    finally:
        manager.close()


def test_cleanup_retains_network_and_capacity_while_request_is_pinned(tmp_path):
    manager = Manager(Settings(state_dir=tmp_path, public=True, reap_interval=3600), FakeRuntime())
    try:
        row, _ = manager.create("one")
        row = wait_for(lambda: manager.store.get(row["id"]), lambda r: r["status"] == "ready")
        manager.acquire(row["id"])
        manager.stop(row["id"])
        wait_for(lambda: manager.jobs, lambda jobs: not jobs)
        assert manager.store.get(row["id"])["status"] == "stopping"
        assert row["project"] in manager.runtime.live
        with pytest.raises(RuntimeError):
            manager.acquire(row["id"])
        manager.release(row["id"])
        manager.sweep()
        wait_for(lambda: manager.store.get(row["id"]), lambda r: r["status"] == "terminated")
        assert row["project"] not in manager.runtime.live
    finally:
        manager.close()


@pytest.mark.parametrize("stream", [False, True])
def test_expiry_cancels_upstream_and_releases_lease_before_cleanup(tmp_path, stream):
    entered, closed = Event(), Event()

    async def run():
        class Stalled(httpx.AsyncByteStream):
            async def __aiter__(self):
                entered.set()
                await asyncio.Event().wait()
                yield b"never"

            async def aclose(self):
                closed.set()

        async def upstream(request):
            if not stream:
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    closed.set()
            return httpx.Response(200, stream=Stalled())

        settings = Settings(state_dir=tmp_path, public=True, reap_interval=3600)
        runtime = FakeRuntime()
        app = create_app(settings, runtime=runtime, proxy_transport=httpx.MockTransport(upstream))
        async with app.router.lifespan_context(app):
            manager = app.state.manager
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={"Origin": ORIGIN}
            ) as client:
                result = await client.post("/__controller/sessions")
                sid = result.json()["id"]
                for _ in range(100):
                    if manager.store.get(sid)["status"] == "ready":
                        break
                    await asyncio.sleep(0.01)
                pending = asyncio.create_task(client.get("/api/v1/projects"))
                async with asyncio.timeout(3):
                    while not entered.is_set():
                        await asyncio.sleep(0.01)
                    manager.store.connection.execute(
                        "UPDATE sessions SET expires=0 WHERE id=?", (sid,)
                    )
                    try:
                        result = await pending
                    except AssertionError:
                        # ASGITransport signals an interrupted response if headers
                        # were already sent. No downstream bytes may be forwarded.
                        assert stream
                    else:
                        assert result.status_code == (200 if stream else 410)
                        if stream:
                            assert result.content == b""
                assert closed.is_set() and not manager.leases
                assert row_unavailable(manager, sid)
                manager.sweep()
                for _ in range(100):
                    if manager.store.get(sid)["status"] == "terminated":
                        break
                    await asyncio.sleep(0.01)
                assert manager.store.get(sid)["status"] == "terminated"
                assert not runtime.live

    asyncio.run(run())


def row_unavailable(manager, sid):
    with pytest.raises(RuntimeError):
        manager.acquire(sid)
    return True


def test_compose_effective_config_rejects_any_host_publication():
    runner, row, _, _ = fixture()
    config = {
        "services": {
            name: {"networks": {"application": {}}} for name in ("backend", "frontend", "web")
        },
        "networks": {"application": {"internal": True}},
    }
    runner.compose = Mock(return_value=json.dumps(config))
    runner._check_public_config(row)
    config["services"]["web"]["ports"] = [{"published": "12345"}]
    runner.compose.return_value = json.dumps(config)
    with pytest.raises(RuntimeError, match="exposure"):
        runner._check_public_config(row)


def test_public_proxy_uses_only_verified_endpoint_and_rewrites_internal_redirect(tmp_path):
    runtime = FakeRuntime()

    def resolve(row):
        if not runtime.verify(row):
            raise RuntimeError("unavailable")
        return RuntimeEndpoint("http://172.21.0.4:8080", row["container_id"], "d" * 64, "e" * 64)

    runtime.resolve = resolve
    seen = []

    def upstream(request):
        seen.append(request)
        return httpx.Response(
            302, headers={"Location": "http://172.21.0.4:8080/projects", "Set-Cookie": "bad=value"}
        )

    settings = Settings(state_dir=tmp_path, public=True, reap_interval=3600)
    app = create_app(settings, runtime=runtime, proxy_transport=httpx.MockTransport(upstream))
    with TestClient(app, base_url=ORIGIN) as client:
        result = client.post("/__controller/sessions", headers={"Origin": ORIGIN})
        sid = result.json()["id"]
        wait_for(lambda: app.state.manager.store.get(sid), lambda row: row["status"] == "ready")
        result = client.get(
            "/api/v1/projects?limit=2",
            follow_redirects=False,
            headers={"X-Forwarded-Host": "169.254.169.254", "Authorization": "secret"},
        )
        assert str(seen[0].url) == "http://172.21.0.4:8080/api/v1/projects?limit=2"
        assert result.headers["location"] == ORIGIN + "/projects"
        assert "set-cookie" not in result.headers and "172.21.0.4" not in str(result.headers)
        assert "cookie" not in seen[0].headers and "authorization" not in seen[0].headers
        assert "x-forwarded-host" not in seen[0].headers
        cookie = client.cookies.get("mlstudio_runtime")
        client.cookies.clear()
        assert client.get("/api/v1/projects").status_code == 401
        assert len(seen) == 1
        client.cookies.set("mlstudio_runtime", cookie)


def test_canceled_inspection_keeps_lease_until_worker_finishes(tmp_path):
    entered, finish = Event(), Event()

    async def run():
        runtime = FakeRuntime()
        app = create_app(
            Settings(state_dir=tmp_path, public=True, reap_interval=3600), runtime=runtime
        )
        async with app.router.lifespan_context(app):
            manager = app.state.manager
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={"Origin": ORIGIN}
            ) as client:
                result = await client.post("/__controller/sessions")
                sid = result.json()["id"]
                for _ in range(100):
                    if manager.store.get(sid)["status"] == "ready":
                        break
                    await asyncio.sleep(0.01)
                normal_resolve = runtime.resolve

                def delayed(row):
                    entered.set()
                    assert finish.wait(3)
                    return normal_resolve(row)

                runtime.resolve = delayed
                pending = asyncio.create_task(client.get("/api/v1/projects"))
                try:
                    async with asyncio.timeout(3):
                        while not entered.is_set():
                            await asyncio.sleep(0.01)
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                    manager.stop(sid)
                    await asyncio.sleep(0.05)
                    assert manager.leases.get(sid) and runtime.live
                finally:
                    finish.set()
                async with asyncio.timeout(3):
                    while manager.leases:
                        await asyncio.sleep(0.01)
                manager.sweep()
                async with asyncio.timeout(3):
                    while manager.store.get(sid)["status"] != "terminated":
                        await asyncio.sleep(0.01)
                assert not runtime.live

    asyncio.run(run())
