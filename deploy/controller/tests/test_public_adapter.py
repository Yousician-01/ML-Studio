import json
from unittest.mock import Mock

import pytest

from deploy.controller.manager import Manager
from deploy.controller.state import Settings
from deploy.controller.tests.test_controller import FakeRuntime, wait_for
from deploy.controller.tests.test_runtime import row, runtime


def public_runner():
    runner, item = runtime(), {**row(), "public": 1, "slot": 0}
    runner.profile = Mock()
    runner.profile.compose_files.return_value = ["public.override.yaml"]
    runner.profile.env.return_value = {}
    return runner, item


@pytest.mark.parametrize(
    "missing", ["MemoryLimit", "SwapLimit", "PidsLimit", "CpuCfsQuota", "CpuCfsPeriod"]
)
def test_public_start_checks_host_capabilities_before_creating_containers(missing):
    runner, item = public_runner()
    host = dict.fromkeys(
        ("MemoryLimit", "SwapLimit", "PidsLimit", "CpuCfsQuota", "CpuCfsPeriod"), True
    )
    host.update(OSType="linux", CgroupVersion="2")
    host[missing] = False
    runner._run = Mock(return_value=json.dumps(host))
    runner.compose = Mock()
    with pytest.raises(RuntimeError, match="cgroup"):
        runner.start(item)
    runner.compose.assert_not_called()


def test_missing_firewall_prevents_start_but_never_prevents_cleanup():
    runner, item = public_runner()
    runner.profile.preflight.side_effect = RuntimeError("firewall missing")
    runner._run = Mock(return_value="")
    with pytest.raises(RuntimeError, match="firewall"):
        runner.start(item)
    runner._run.assert_not_called()
    runner.stop(item)
    assert "down" in runner._run.call_args_list[0].args[0]
    assert "public.override.yaml" not in runner._run.call_args_list[0].args[0]


def test_public_seeding_failure_does_not_mark_session_ready(tmp_path):
    settings = Settings(state_dir=tmp_path, public=True, reap_interval=3600)
    backend = FakeRuntime()

    def failed_start(row):
        backend.live.add(row["project"])
        raise RuntimeError("preparation failed")

    backend.start = failed_start
    manager = Manager(settings, backend)
    try:
        item, _ = manager.create(client_key="one")
        wait_for(lambda: manager.store.get(item["id"]), lambda r: r["status"] == "terminated")
        assert not backend.live
        assert not manager.store.active()
        assert manager.store.get(item["id"])["reason"] == "startup_failed"
    finally:
        manager.close()


def test_restart_retries_failed_public_cleanup_and_releases_slot(tmp_path):
    settings = Settings(state_dir=tmp_path, public=True, reap_interval=3600)
    backend = FakeRuntime()
    manager = Manager(settings, backend)
    item, _ = manager.create(client_key="one")
    wait_for(lambda: manager.store.get(item["id"]), lambda r: r["status"] == "ready")
    backend.fail_stop = True
    manager.close()
    backend.fail_stop = False
    manager = Manager(settings, backend)
    try:
        wait_for(lambda: manager.store.get(item["id"]), lambda r: r["status"] == "terminated")
        assert not backend.live
        replacement, _ = manager.create(client_key="two")
        assert replacement["slot"] == item["slot"]
    finally:
        manager.close()


def test_public_start_accepts_actual_docker_info_json_field_names():
    # Engine serializes Go CPUCfsQuota/Period fields as CpuCfsQuota/Period.
    runner, item = public_runner()
    host = {
        "OSType": "linux",
        "CgroupVersion": "2",
        "MemoryLimit": True,
        "SwapLimit": True,
        "PidsLimit": True,
        "CpuCfsQuota": True,
        "CpuCfsPeriod": True,
    }
    runner._run = Mock(side_effect=[json.dumps(host), "2.24.4"])
    runner._check_public_config = Mock()
    runner.compose = Mock(side_effect=["", "c" * 64])
    runner.verify = Mock(return_value=True)
    runner.resolve = Mock()
    from unittest.mock import patch

    with patch("deploy.controller.seed.seed_runtime") as seed:
        assert runner.start(item) == "c" * 64
        seed.assert_called_once_with({**item, "container_id": "c" * 64}, runner.resolve)
