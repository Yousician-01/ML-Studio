from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from types import SimpleNamespace

import pytest

from deploy.controller.infrastructure import Infrastructure
from deploy.controller.state import AdmissionClosed, Settings, Store


def harness(tmp_path, boot="boot-one"):
    config = Settings(state_dir=tmp_path, idle_grace_seconds=300, boot_grace_seconds=600)
    store = Store(config)
    manager = SimpleNamespace(settings=config, store=store, guard=Lock(), jobs=set(), leases={})
    clock = [0.0]
    gate = Infrastructure(manager, boot_id=boot, clock=lambda: clock[0])
    return store, manager, gate, clock


def test_boot_grace_idle_grace_and_admission_are_atomic(tmp_path):
    store, manager, gate, clock = harness(tmp_path)
    try:
        clock[0] = 599
        assert not gate.claim_idle()
        clock[0] = 600
        assert not gate.claim_idle()
        clock[0] = 900
        with ThreadPoolExecutor(max_workers=2) as pool:
            shutdown = pool.submit(gate.claim_idle)
            create = pool.submit(store.create, 23000)
            stopped = shutdown.result()
            try:
                row, _ = create.result()
            except AdmissionClosed:
                assert stopped
            else:
                assert not stopped
                assert row["status"] == "starting"
        if gate.draining():
            with pytest.raises(AdmissionClosed):
                store.create(23001)
    finally:
        store.close()


def test_sessions_jobs_and_launch_reservation_block_shutdown(tmp_path):
    store, manager, gate, clock = harness(tmp_path)
    try:
        clock[0] = 700
        gate.reserve()
        clock[0] = 819
        assert not gate.claim_idle()
        clock[0] = 820
        assert not gate.claim_idle()
        row, _ = store.create(23000)
        clock[0] = 1120
        assert not gate.claim_idle()
        store.stop(row["id"], "cleanup pending")
        assert not gate.claim_idle()
        store.terminated(row["id"])
        manager.jobs.add(row["id"])
        assert not gate.claim_idle()
        manager.jobs.clear()
        assert not gate.claim_idle()
        clock[0] += 300
        assert gate.claim_idle()
    finally:
        store.close()


def test_reservations_do_not_extend_from_polling_or_repeated_starts(tmp_path):
    store, _, gate, clock = harness(tmp_path)
    try:
        clock[0] = 700
        gate.reserve()
        for n in range(701, 1201):
            clock[0] = n
            gate.reserve()
            gate.draining()
            stop = gate.claim_idle()
            if stop:
                break
        assert stop and clock[0] == 1001
        gate.reserve()
        assert gate.draining()
    finally:
        store.close()


def test_drain_survives_controller_restart_but_resets_on_new_host_boot(tmp_path):
    store, manager, gate, clock = harness(tmp_path)
    try:
        clock[0] = 700
        assert not gate.claim_idle()
        clock[0] = 1000
        assert gate.claim_idle()
        assert Infrastructure(manager, boot_id="boot-one", clock=lambda: clock[0]).draining()
        fresh = Infrastructure(manager, boot_id="boot-two", clock=lambda: 0)
        assert not fresh.draining() and not fresh.claim_idle()
    finally:
        store.close()
