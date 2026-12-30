import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from deploy.controller.app import create_app
from deploy.controller.state import CapacityFull, Settings, Store

ORIGIN = "http://127.0.0.1:8090"
KEY = "private-test-key-" + "a" * 32
HEADERS = {"Origin": ORIGIN, "Authorization": "Bearer " + KEY}


class FakeRuntime:
    def __init__(self):
        self.live = set()
        self.stopped = []
        self.fail_stop = False
        self.launch_gate = None
        self.launch_entered = Event()

    def start(self, row):
        self.launch_entered.set()
        if self.launch_gate:
            assert self.launch_gate.wait(3)
        self.live.add(row["project"])
        return "a" * 64

    def verify(self, row):
        return row["project"] in self.live

    def resolve(self, row):
        from deploy.controller.endpoint import RuntimeEndpoint

        if not self.verify(row):
            raise RuntimeError("Fixture unavailable")
        return RuntimeEndpoint(f"http://127.0.0.1:{row['port']}", row["container_id"])

    def stop(self, row):
        if self.fail_stop:
            raise RuntimeError("fixture cleanup failure")
        self.live.discard(row["project"])
        self.stopped.append(row["project"])


def wait_for(load, predicate):
    until = time.monotonic() + 3
    while time.monotonic() < until:
        value = load()
        if predicate(value):
            return value
        time.sleep(0.01)
    raise AssertionError("Controller fixture did not converge")


@pytest.fixture
def harness(tmp_path):
    runtime = FakeRuntime()
    settings = Settings(
        state_dir=tmp_path, access_token=KEY, capacity=1, reap_interval=3600, max_body_bytes=64
    )
    seen = []

    def upstream(request):
        seen.append(request)
        return httpx.Response(
            200, content=b"real upstream bytes", headers={"set-cookie": "bad=value"}
        )

    app = create_app(settings, runtime=runtime, proxy_transport=httpx.MockTransport(upstream))
    with TestClient(app, base_url=ORIGIN) as client:
        yield client, app.state.manager, runtime, seen


def create(client):
    response = client.post("/__controller/sessions", headers=HEADERS)
    assert response.status_code == 202, response.text
    sid = response.json()["id"]
    wait_for(
        lambda: client.get(f"/__controller/sessions/{sid}").json(), lambda r: r["status"] == "ready"
    )
    return sid


def test_private_creation_host_and_origin(harness):
    client, _, _, _ = harness
    assert client.post("/__controller/sessions", headers={"Origin": ORIGIN}).status_code == 401
    assert (
        client.post(
            "/__controller/sessions", headers={"Authorization": "Bearer " + KEY}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/__controller/sessions", headers={**HEADERS, "Origin": "https://evil.test"}
        ).status_code
        == 403
    )
    assert client.get("/", headers={"Host": "evil.test"}).status_code == 400
    assert client.get("/api/v1/projects").status_code == 401


def test_ownership_proxy_and_capacity(harness):
    client, _, runtime, seen = harness
    sid = create(client)
    assert len(runtime.live) == 1
    result = client.get(
        "/api/v1/projects", headers={"Authorization": "Bearer must-not-reach-runtime"}
    )
    assert result.status_code == 200
    assert result.content == b"real upstream bytes"
    assert "set-cookie" not in result.headers
    assert "cookie" not in seen[-1].headers
    assert "authorization" not in seen[-1].headers
    assert seen[-1].url.host == "127.0.0.1"
    assert (
        client.post("/api/v1/projects", headers={"Origin": "https://evil.test"}).status_code == 403
    )
    token = client.cookies.get("mlstudio_runtime")
    client.cookies.clear()
    assert client.get(f"/__controller/sessions/{sid}").status_code == 404
    assert client.post("/__controller/sessions", headers=HEADERS).status_code == 429
    assert (
        client.delete(f"/__controller/sessions/{sid}", headers={"Origin": ORIGIN}).status_code
        == 404
    )
    client.cookies.set("mlstudio_runtime", token)
    assert (
        client.delete(f"/__controller/sessions/{sid}", headers={"Origin": ORIGIN}).status_code
        == 202
    )
    wait_for(lambda: len(runtime.live), lambda n: n == 0)


def test_expiration_retries_failed_cleanup_without_freeing_capacity(harness):
    client, manager, runtime, _ = harness
    sid = create(client)
    runtime.fail_stop = True
    manager.store.connection.execute("UPDATE sessions SET expires=0 WHERE id=?", (sid,))
    assert client.get("/api/v1/projects").status_code == 410
    wait_for(lambda: manager.store.get(sid)["status"], lambda s: s == "stopping")
    with pytest.raises(CapacityFull):
        manager.store.create(25000)
    wait_for(lambda: sid not in manager.jobs, bool)
    runtime.fail_stop = False
    manager.sweep()
    wait_for(lambda: manager.store.get(sid)["status"], lambda s: s == "terminated")
    assert manager.store.create(25000)[0]["status"] == "starting"


def test_terminate_during_start_never_publishes_ready(harness):
    client, manager, runtime, _ = harness
    runtime.launch_gate = Event()
    response = client.post("/__controller/sessions", headers=HEADERS)
    sid = response.json()["id"]
    assert runtime.launch_entered.wait(2)
    assert (
        client.delete(f"/__controller/sessions/{sid}", headers={"Origin": ORIGIN}).status_code
        == 202
    )
    runtime.launch_gate.set()
    wait_for(lambda: manager.store.get(sid)["status"], lambda s: s == "terminated")
    assert not runtime.live


def test_dead_runtime_is_not_proxied(harness):
    client, _, runtime, seen = harness
    create(client)
    runtime.live.clear()
    assert client.get("/api/v1/projects").status_code == 503
    assert not seen


def test_atomic_capacity_and_hash_only_storage(tmp_path):
    store = Store(Settings(state_dir=tmp_path, capacity=1, access_token=KEY))
    try:

        def attempt(port):
            try:
                return store.create(port)
            except CapacityFull:
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(attempt, range(25000, 25008)))
        accepted = [r for r in results if r]
        assert len(accepted) == 1
        row, token = accepted[0]
        assert token not in str(row)
        assert len(row["token_hash"]) == 64
        assert store.authorize(token, row["id"])["id"] == row["id"]
        assert store.authorize("wrong", row["id"]) is None
    finally:
        store.close()


def test_streamed_and_declared_body_bounds(harness):
    client, _, _, seen = harness
    create(client)
    assert (
        client.post("/api/v1/projects", headers={"Origin": ORIGIN}, content=b"x" * 65).status_code
        == 413
    )
    assert (
        client.post(
            "/api/v1/projects", headers={"Origin": ORIGIN}, content=iter([b"x" * 40, b"x" * 40])
        ).status_code
        == 413
    )
    assert not seen


def test_two_authenticated_visitors_cannot_select_each_others_runtime(tmp_path):
    runtime, seen = FakeRuntime(), []

    def upstream(request):
        seen.append(request.url.port)
        return httpx.Response(200, content=b"product")

    app = create_app(
        Settings(state_dir=tmp_path, access_token=KEY, capacity=2, reap_interval=3600),
        runtime=runtime,
        proxy_transport=httpx.MockTransport(upstream),
    )
    with TestClient(app, base_url=ORIGIN) as client:
        first = create(client)
        first_token = client.cookies.get("mlstudio_runtime")
        client.cookies.clear()
        second = create(client)
        assert first != second
        assert client.get(f"/__controller/sessions/{first}").status_code == 404
        assert (
            client.delete(f"/__controller/sessions/{first}", headers={"Origin": ORIGIN}).status_code
            == 404
        )
        assert client.get("/api/v1/projects").status_code == 200
        assert seen[-1] == app.state.manager.store.get(second)["port"]
        client.cookies.clear()
        client.cookies.set("mlstudio_runtime", first_token)
        assert client.get(f"/__controller/sessions/{second}").status_code == 404
        assert client.get("/api/v1/projects").status_code == 200
        assert seen[-1] == app.state.manager.store.get(first)["port"]


def test_controller_restart_cleans_recorded_stacks(tmp_path):
    from deploy.controller.manager import Manager

    settings = Settings(state_dir=tmp_path, access_token=KEY, capacity=1, reap_interval=3600)
    store = Store(settings)
    row, _ = store.create(25001)
    owner = store.owner
    store.close()  # Simulate a controller dying after reservation/Compose creation.
    runtime = FakeRuntime()
    runtime.live.add(row["project"])
    manager = Manager(settings, runtime)
    try:
        wait_for(lambda: manager.store.get(row["id"])["status"], lambda s: s == "terminated")
        assert row["project"] in runtime.stopped
        assert manager.store.owner == owner
    finally:
        manager.close()


@pytest.mark.parametrize(
    "origin", ["http://public.test", "https://user:pass@public.test", "https://public.test/path"]
)
def test_unsafe_origin_settings_rejected(tmp_path, origin):
    with pytest.raises(ValueError):
        Settings(state_dir=tmp_path, origin=origin)


def test_expiration_is_automatic_without_a_followup_request(tmp_path):
    runtime = FakeRuntime()
    settings = Settings(state_dir=tmp_path, access_token=KEY, ttl_seconds=0.1, reap_interval=0.05)
    app = create_app(settings, runtime=runtime)
    with TestClient(app, base_url=ORIGIN) as client:
        sid = client.post("/__controller/sessions", headers=HEADERS).json()["id"]
        wait_for(lambda: app.state.manager.store.get(sid)["status"], lambda s: s == "terminated")
        assert not runtime.live


def test_monitor_removes_unhealthy_runtime(harness):
    client, manager, runtime, _ = harness
    sid = create(client)
    wait_for(lambda: sid not in manager.jobs, bool)
    runtime.live.clear()
    manager.sweep()
    wait_for(lambda: manager.store.get(sid)["status"], lambda s: s == "terminated")
    assert manager.store.get(sid)["reason"] == "runtime_unavailable"


def test_partial_start_failure_is_cleaned_before_slot_reuse(harness):
    client, manager, runtime, _ = harness

    def partial(row):
        runtime.live.add(row["project"])
        raise RuntimeError("partial Docker setup")

    runtime.start = partial
    response = client.post("/__controller/sessions", headers=HEADERS)
    assert response.status_code == 202
    sid = response.json()["id"]
    wait_for(lambda: manager.store.get(sid)["status"], lambda s: s == "terminated")
    assert manager.store.get(sid)["reason"] == "startup_failed"
    assert not runtime.live


def test_creation_rejects_user_selected_images_or_upstreams(harness):
    client, _, runtime, _ = harness
    response = client.post(
        "/__controller/sessions",
        headers=HEADERS,
        json={"image": "attacker/image", "upstream": "http://169.254.169.254"},
    )
    assert response.status_code == 422
    assert not runtime.live


def test_https_cookie_is_secure_httponly_and_host_only(tmp_path):
    origin = "https://preview.example.test"
    app = create_app(
        Settings(state_dir=tmp_path, origin=origin, access_token=KEY), runtime=FakeRuntime()
    )
    with TestClient(app, base_url=origin) as client:
        response = client.post(
            "/__controller/sessions", headers={"Origin": origin, "Authorization": "Bearer " + KEY}
        )
        assert response.status_code == 202
        cookie = response.headers["set-cookie"].lower()
        assert "httponly" in cookie and "secure" in cookie and "samesite=strict" in cookie
        assert "domain=" not in cookie


def test_assigned_ports_are_not_reused_for_other_visitors(tmp_path):
    import sqlite3

    store = Store(Settings(state_dir=tmp_path, access_token=KEY))
    try:
        row, _ = store.create(25001)
        store.terminated(row["id"])
        with pytest.raises(sqlite3.IntegrityError):
            store.create(25001)
        assert store.create(25002)[0]["port"] == 25002
    finally:
        store.close()


def test_private_registry_singleton(tmp_path):
    settings = Settings(state_dir=tmp_path, access_token=KEY)
    first = Store(settings)
    try:
        with pytest.raises(OSError):
            Store(settings)
    finally:
        first.close()


def test_unrepresentable_session_lifetime_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        Settings(state_dir=tmp_path, ttl_seconds=1e300)
