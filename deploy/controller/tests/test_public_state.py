from concurrent.futures import ThreadPoolExecutor

import pytest

from deploy.controller.state import CapacityFull, RateLimited, Settings, Store


def settings(tmp_path, **kw):
    return Settings(state_dir=tmp_path, public=True, capacity=2, **kw)


def test_creation_rate_persists_and_capacity_slots_are_atomic(tmp_path):
    config = settings(tmp_path, creation_limit=2)
    store = Store(config)

    def create(n):
        try:
            return store.create(20000 + n, client_key="same")[0]
        except (RateLimited, CapacityFull):
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = [r for r in pool.map(create, range(8)) if r]
    assert len(rows) == 2
    assert {r["slot"] for r in rows} == {0, 1}
    assert all(r["public"] for r in rows)
    for row in rows:
        store.terminated(row["id"])
    store.close()
    store = Store(config)
    try:
        with pytest.raises(RateLimited):
            store.create(30000, client_key="same")
        row, _ = store.create(30001, client_key="another")
        assert row["slot"] == 0
    finally:
        store.close()


def test_training_budget_is_idempotent_and_session_scoped(tmp_path):
    store = Store(settings(tmp_path, training_attempts=2))
    try:
        row, _ = store.create(20000, client_key="one")
        for _ in range(3):
            store.training_attempt(row["id"], "request-one")
        store.training_attempt(row["id"], "request-two")
        with pytest.raises(RateLimited):
            store.training_attempt(row["id"], "request-three")
        other, _ = store.create(20001, client_key="two")
        store.training_attempt(other["id"], "request-three")
        assert "one" not in store.client_key("one")
    finally:
        store.close()


def test_private_defaults_and_invalid_public_settings(tmp_path):
    assert not Settings(state_dir=tmp_path).public
    with pytest.raises(ValueError):
        settings(tmp_path, public_workspace_bytes=3 * 1024**3)
    with pytest.raises(ValueError):
        settings(tmp_path, public_run_seconds=0)
