import sqlite3
import time
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from deploy.controller.app import create_app
from deploy.controller.manager import Manager
from deploy.controller.state import CapacityFull, Settings, Store
from deploy.controller.tests.test_controller import ORIGIN, FakeRuntime, wait_for


def test_presence_owned_refresh_tabs_absolute_expiry_and_revocation(tmp_path):
    app = create_app(
        Settings(state_dir=tmp_path, public=True, reap_interval=3600), runtime=FakeRuntime()
    )
    with TestClient(app, base_url=ORIGIN) as client:
        headers = {"Origin": ORIGIN}
        assert client.get("/__controller/presence").json() == {"enabled": True}
        sid = client.post("/__controller/sessions", headers=headers).json()["id"]
        store = app.state.manager.store
        row = wait_for(lambda: store.get(sid), lambda r: r["status"] == "ready")
        expires = row["expires"]
        store.connection.execute(
            "UPDATE sessions SET last_seen_at=? WHERE id=?", (time.time() - 179, sid)
        )
        assert client.post("/__controller/session/heartbeat", headers=headers).status_code == 204
        assert store.get(sid)["last_seen_at"] > time.time() - 2
        assert store.get(sid)["expires"] == expires
        assert client.post("/__controller/session/heartbeat").status_code == 403
        token = client.cookies.get("mlstudio_runtime")
        client.cookies.clear()
        assert client.post("/__controller/session/heartbeat", headers=headers).status_code == 404
        client.cookies.set("mlstudio_runtime", token)
        client.delete("/__controller/session", headers=headers)
        assert client.post("/__controller/session/heartbeat", headers=headers).status_code == 410


@pytest.mark.parametrize("busy", [False, True])
def test_abandonment_training_protection_and_bounded_failure(tmp_path, busy):
    runtime = FakeRuntime()
    runtime.training_active = Mock(return_value=busy)
    manager = Manager(Settings(state_dir=tmp_path, public=True, reap_interval=3600), runtime)
    try:
        row, _ = manager.create("one")
        row = wait_for(lambda: manager.store.get(row["id"]), lambda r: r["status"] == "ready")
        manager.store.connection.execute(
            "UPDATE sessions SET last_seen_at=? WHERE id=?", (time.time() - 181, row["id"])
        )
        row = manager.store.get(row["id"])
        manager.check_presence(row)
        assert manager.live(row["id"]) == busy
        if busy:
            runtime.training_active.side_effect = RuntimeError("offline")
            manager.absence_checks[row["id"]] = time.monotonic() - 121
            manager.check_presence(row)
            assert not manager.live(row["id"])
    finally:
        manager.close()


def test_capacity_does_not_charge_success_and_new_identity_has_own_allowance(tmp_path):
    store = Store(Settings(state_dir=tmp_path, public=True, capacity=1, creation_limit=1))
    try:
        first, _ = store.create(22000, "one")
        with pytest.raises(CapacityFull):
            store.create(22001, "two")
        store.terminated(first["id"])
        second, _ = store.create(22002, "two")
        assert second["id"] != first["id"]
    finally:
        store.close()


def test_old_registry_gets_additive_presence_upgrade(tmp_path):
    store = Store(Settings(state_dir=tmp_path))
    row, _ = store.create(22000)
    store.close()
    with sqlite3.connect(tmp_path / "controller.sqlite3") as database:
        database.execute("ALTER TABLE sessions DROP COLUMN last_seen_at")
    store = Store(Settings(state_dir=tmp_path))
    try:
        assert store.get(row["id"])["last_seen_at"] is None
    finally:
        store.close()


def test_trusted_proxy_cannot_be_selected_by_caller(tmp_path):
    secret = "s" * 40
    app = create_app(
        Settings(state_dir=tmp_path, public=True, proxy_secret=secret), runtime=FakeRuntime()
    )
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 12345)) as client:
        assert (
            client.get("/__controller", headers={"X-MLStudio-Client": "1.2.3.4"}).status_code == 403
        )
        assert (
            client.get(
                "/__controller",
                headers={"X-MLStudio-Client": "1.2.3.4", "X-MLStudio-Proxy-Secret": secret},
            ).status_code
            == 200
        )


def test_private_presence_is_disabled_and_polling_does_not_touch_presence(tmp_path):
    from deploy.controller.tests.test_controller import HEADERS, KEY

    app = create_app(Settings(state_dir=tmp_path, access_token=KEY), runtime=FakeRuntime())
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/__controller/presence").json() == {"enabled": False}
        sid = client.post("/__controller/sessions", headers=HEADERS).json()["id"]
        store = app.state.manager.store
        row = wait_for(lambda: store.get(sid), lambda r: r["status"] == "ready")
        seen = row["last_seen_at"]
        client.get("/__controller/session")
        assert store.get(sid)["last_seen_at"] == seen
        assert client.post("/__controller/session/heartbeat", headers=HEADERS).status_code == 410


def test_consumed_hold_allows_next_visitor_without_resetting_global_budget(tmp_path):
    from deploy.controller.infrastructure import Infrastructure

    settings = Settings(state_dir=tmp_path, public=True, reap_interval=3600)
    manager = Manager(settings, FakeRuntime())
    clock = [1000.0]
    try:
        gate = Infrastructure(manager, boot_id="test", clock=lambda: clock[0])
        manager.infrastructure = gate
        gate.reserve()
        row, _ = manager.create("first")
        wait_for(lambda: manager.store.get(row["id"]), lambda r: r["status"] == "ready")
        manager.stop(row["id"])
        wait_for(lambda: manager.store.get(row["id"]), lambda r: r["status"] == "terminated")
        clock[0] += 10
        gate.reserve()
        assert gate._load()["reserved_until"] == 1130
        assert (
            manager.store.connection.execute(
                "SELECT count FROM limits WHERE key='create:global'"
            ).fetchone()[0]
            == 1
        )
    finally:
        manager.close()


def test_heartbeat_during_drain_does_not_renew_presence(tmp_path):
    app = create_app(Settings(state_dir=tmp_path, public=True), runtime=FakeRuntime())
    with TestClient(app, base_url=ORIGIN) as client:
        sid = client.post("/__controller/sessions", headers={"Origin": ORIGIN}).json()["id"]
        manager = app.state.manager
        row = wait_for(lambda: manager.store.get(sid), lambda r: r["status"] == "ready")
        manager.infrastructure = Mock(draining=Mock(return_value=True))
        assert (
            client.post("/__controller/session/heartbeat", headers={"Origin": ORIGIN}).status_code
            == 410
        )
        assert manager.store.get(sid)["last_seen_at"] == row["last_seen_at"]
