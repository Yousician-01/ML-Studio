"""Docker-inspection regression for internal-only public Nginx routing."""

import json
from unittest.mock import Mock

import httpx
import pytest

from deploy.controller.runtime import ComposeRuntime
from deploy.controller.tests.test_public_runtime import inspection_fixture


def fixture():
    profile, item, _, containers, network = inspection_fixture()
    owner, sid = "a" * 12, "b" * 32
    item.update(id=sid, project=f"mlsrt-{owner}-{sid}", port=25000, container_id="c" * 64)
    network.update(
        Id="d" * 64,
        Name=item["project"] + "_application",
        IPAM={"Config": [{"Subnet": "172.21.0.0/24", "Gateway": "172.21.0.1"}]},
        Containers={},
    )
    network["Labels"].update(
        {"com.docker.compose.project": item["project"], "com.docker.compose.network": "application"}
    )
    for i, (info, char) in enumerate(zip(containers, "abc", strict=True), 2):
        cid, eid, address = char * 64, str(i) * 64, f"172.21.0.{i}"
        info.update(
            Id=cid,
            RestartCount=0,
            State={"Running": True, "Health": {"Status": "healthy"}, "StartedAt": "boot-one"},
        )
        info["Config"]["Labels"]["com.docker.compose.project"] = item["project"]
        info["HostConfig"].update(PortBindings={}, PublishAllPorts=False)
        info["NetworkSettings"] = {
            "Ports": {"8080/tcp": None},
            "Networks": {
                network["Name"]: {
                    "NetworkID": network["Id"],
                    "EndpointID": eid,
                    "IPAddress": address,
                    "IPPrefixLen": 24,
                }
            },
        }
        network["Containers"][cid] = {"EndpointID": eid, "IPv4Address": address + "/24"}
    runner = ComposeRuntime.__new__(ComposeRuntime)
    runner.owner, runner.profile = owner, profile
    runner.compose = Mock(return_value="\n".join(c * 64 for c in "abc"))

    def inspect(args, row):
        if args[0] == "network":
            return json.dumps([network])
        try:
            return json.dumps(
                [next(info for info in containers if info["Id"] == cid) for cid in args[1:]]
            )
        except StopIteration:
            raise RuntimeError("Docker cannot find container") from None

    runner._run = Mock(side_effect=inspect)
    runner._ready = Mock()
    return runner, item, containers, network


def test_internal_only_null_port_bindings_resolve_exact_web_endpoint():
    runner, item, _, _ = fixture()
    endpoint = runner.resolve(item)
    assert endpoint.url == "http://172.21.0.4:8080"
    assert endpoint.container_id == "c" * 64 and endpoint.network_id == "d" * 64
    runner._ready.assert_called_once_with(endpoint)
    assert runner.verify(item)


@pytest.mark.parametrize(
    "change",
    [
        "id",
        "project",
        "service",
        "dead",
        "unhealthy",
        "membership",
        "network_id",
        "network_owner",
        "network_name",
        "network_label",
        "bridge",
        "external",
        "extra_network",
        "no_address",
        "malformed",
        "ipv6",
        "outside",
        "gateway",
        "broadcast",
        "wrong_assignment",
        "wrong_endpoint",
        "extra_container",
        "ambiguous_subnet",
        "published",
        "publish_all",
        "substituted_web",
        "metadata",
        "loopback",
        "multicast",
    ],
)
def test_untrusted_or_ambiguous_public_endpoint_rejected(change):
    runner, item, containers, network = fixture()
    web = containers[2]
    attached = next(iter(web["NetworkSettings"]["Networks"].values()))
    if change == "id":
        item["container_id"] = "f" * 64
    elif change == "project":
        web["Config"]["Labels"]["com.docker.compose.project"] = "other"
    elif change == "service":
        web["Config"]["Labels"]["com.docker.compose.service"] = "backend"
    elif change == "dead":
        web["State"]["Running"] = False
    elif change == "unhealthy":
        web["State"]["Health"]["Status"] = "starting"
    elif change == "membership":
        runner.compose.return_value = "\n".join(c * 64 for c in "abf")
    elif change == "network_id":
        network["Id"] = "e" * 64
    elif change == "network_owner":
        network["Labels"]["com.docker.compose.project"] = "other"
    elif change == "network_name":
        network["Name"] = "foreign_application"
    elif change == "network_label":
        network["Labels"]["com.docker.compose.network"] = "ingress"
    elif change == "bridge":
        network["Options"]["com.docker.network.bridge.name"] = "foreign"
    elif change == "external":
        network["Internal"] = False
    elif change == "extra_network":
        web["NetworkSettings"]["Networks"]["foreign"] = dict(attached)
    elif change == "no_address":
        del attached["IPAddress"]
    elif change == "malformed":
        attached["IPAddress"] = "127.0.0.1:9999"
    elif change == "ipv6":
        attached["IPAddress"] = "::1"
    elif change == "outside":
        attached["IPAddress"] = "172.22.0.4"
    elif change == "gateway":
        attached["IPAddress"] = "172.21.0.1"
    elif change == "broadcast":
        attached["IPAddress"] = "172.21.0.255"
    elif change == "wrong_assignment":
        network["Containers"][web["Id"]]["IPv4Address"] = "172.21.0.5/24"
    elif change == "wrong_endpoint":
        network["Containers"][web["Id"]]["EndpointID"] = "e" * 64
    elif change == "extra_container":
        network["Containers"]["e" * 64] = {}
    elif change == "ambiguous_subnet":
        network["IPAM"]["Config"].append({"Subnet": "172.22.0.0/24"})
    elif change == "published":
        web["HostConfig"]["PortBindings"] = {"8080/tcp": [{"HostPort": "12345"}]}
    elif change == "publish_all":
        web["HostConfig"]["PublishAllPorts"] = True
    elif change == "substituted_web":
        item["container_id"] = "b" * 64
    elif change == "metadata":
        attached["IPAddress"] = "169.254.169.254"
    elif change == "loopback":
        attached["IPAddress"] = "127.0.0.1"
    elif change == "multicast":
        attached["IPAddress"] = "224.0.0.1"
    assert not runner.verify(item)
    runner._ready.assert_not_called()


@pytest.mark.parametrize("status", [200, 302, 503])
def test_direct_readiness_status_and_no_proxy_redirects(monkeypatch, status):
    runner, item, _, _ = fixture()
    endpoint = runner.resolve(item)
    del runner._ready
    calls = []
    real_client = httpx.Client

    def client(**kwargs):
        calls.append(kwargs)
        return real_client(
            **kwargs, transport=httpx.MockTransport(lambda r: httpx.Response(status))
        )

    monkeypatch.setattr("deploy.controller.runtime.httpx.Client", client)
    if status == 200:
        runner._ready(endpoint)
    else:
        with pytest.raises(RuntimeError):
            runner._ready(endpoint)
    assert calls[0]["trust_env"] is False and calls[0]["follow_redirects"] is False


def test_direct_readiness_timeout_is_closed(monkeypatch):
    runner, item, _, _ = fixture()
    endpoint = runner.resolve(item)
    del runner._ready

    def failed(*args, **kwargs):
        raise httpx.ReadTimeout("fixture")

    monkeypatch.setattr("deploy.controller.runtime.httpx.Client", failed)
    with pytest.raises(RuntimeError):
        runner._ready(endpoint)
