import json
import os
from unittest.mock import Mock

import pytest

from deploy.controller.runtime import ComposeRuntime


def runtime():
    value = ComposeRuntime.__new__(ComposeRuntime)
    value.owner = "a" * 12
    value.docker = "docker"
    value.endpoint = "unix:///var/run/docker.sock"
    return value


def row():
    return {
        "id": "b" * 32,
        "project": "mlsrt-" + "a" * 12 + "-" + "b" * 32,
        "port": 25000,
        "container_id": "c" * 64,
    }


def test_reuses_existing_compose_without_build_or_pull():
    runner, item = runtime(), row()
    runner._run = Mock(side_effect=["", "c" * 64])
    runner.verify = Mock(return_value=True)
    assert runner.start(item) == "c" * 64
    args = runner._run.call_args_list[0].args[0]
    assert "--no-build" in args
    assert args[args.index("--pull") + 1] == "never"
    assert "--env-file" in args and os.devnull in args
    assert args[args.index("--project-name") + 1] == item["project"]


def test_cleanup_is_project_scoped_and_checks_all_resource_kinds():
    runner, item = runtime(), row()
    runner._run = Mock(return_value="")
    runner.stop(item)
    calls = [call.args[0] for call in runner._run.call_args_list]
    assert "down" in calls[0] and "--volumes" in calls[0]
    assert len(calls) == 4
    assert all("prune" not in args for args in calls)
    assert all("label=com.docker.compose.project=" + item["project"] in args for args in calls[1:])
    runner._run = Mock(side_effect=["", "still-exists"])
    with pytest.raises(RuntimeError, match="remain"):
        runner.stop(item)


def test_forged_project_never_reaches_docker():
    runner = runtime()
    with pytest.raises(ValueError, match="unowned"):
        runner.compose({**row(), "project": "another-existing-stack"}, "down")


def test_ambient_controller_secrets_and_remote_context_are_not_inherited(monkeypatch):
    monkeypatch.setenv("MLS_CONTROLLER_ACCESS_TOKEN", "secret")
    monkeypatch.setenv("DOCKER_HOST", "ssh://remote")
    env = runtime().environment(row())
    assert "MLS_CONTROLLER_ACCESS_TOKEN" not in env
    assert "DOCKER_HOST" not in env
    assert "DOCKER_CONTEXT" not in env
    assert env["MLSTUDIO_BIND_ADDRESS"] == "127.0.0.1"


def test_endpoint_requires_exact_container_labels_health_and_loopback_binding():
    runner, item = runtime(), row()
    info = {
        "Id": item["container_id"],
        "State": {"Running": True, "Health": {"Status": "healthy"}},
        "Config": {
            "Labels": {
                "com.docker.compose.project": item["project"],
                "com.docker.compose.service": "web",
            }
        },
        "NetworkSettings": {"Ports": {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "25000"}]}},
    }
    runner._run = Mock(side_effect=lambda *_: json.dumps([info]))
    assert runner.verify(item)
    info["NetworkSettings"]["Ports"]["8080/tcp"][0]["HostIp"] = "0.0.0.0"
    assert not runner.verify(item)
    info["NetworkSettings"]["Ports"]["8080/tcp"][0]["HostIp"] = "127.0.0.1"
    info["Config"]["Labels"]["com.docker.compose.project"] = "other"
    assert not runner.verify(item)
