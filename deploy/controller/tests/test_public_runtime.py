import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from deploy.controller.public_runtime import PublicProfile, firewall_policy, policy_matches


def profile():
    return PublicProfile(SimpleNamespace(), "a" * 12)


def test_profile_private_and_slot_validation():
    value = profile()
    assert value.env({"public": False}) == {}
    assert value.compose_files({"public": False}) == []
    env = value.env({"public": True, "slot": 7})
    assert env["MLS_PUBLIC_BRIDGE"] == "mp" + "a" * 10 + "7"
    assert env["MLS_PUBLIC_WORKSPACE_BYTES"] == str(256 * 1024**2)
    assert env["MLSTUDIO_RUN_TIMEOUT_SECONDS"] == "90"
    for slot in (-1, 8, None, "1", True):
        with pytest.raises(ValueError):
            value.env({"public": True, "slot": slot})


def test_firewall_exact_semantics_and_both_hooks():
    expected = firewall_policy("a" * 12)
    actual = {
        "nftables": [{"metainfo": {"version": "1"}}]
        + [copy.deepcopy(item["add"]) for item in expected["nftables"]]
    }
    for item in actual["nftables"][1:]:
        body = next(iter(item.values()))
        body["handle"] = 234
        if "rule" in item:
            body["expr"].insert(0, {"counter": {"packets": 20, "bytes": 42}})
    assert policy_matches(actual, expected)
    assert {
        item["add"]["chain"]["hook"] for item in expected["nftables"] if "chain" in item["add"]
    } == {"input", "forward"}
    drops = [
        i
        for i in expected["nftables"]
        if i["add"].get("rule", {}).get("expr", [])[-1:] == [{"drop": None}]
    ]
    assert len(drops) == 24
    actual["nftables"].pop()
    assert not policy_matches(actual, expected)
    assert not policy_matches({"nftables": []}, expected)


def test_firewall_matches_nft_serialized_set_comparisons():
    expected = firewall_policy("a" * 12)

    actual = {"nftables": [copy.deepcopy(item["add"]) for item in expected["nftables"]]}

    def serialize_sets(value):
        if isinstance(value, list):
            return [serialize_sets(item) for item in value]

        if isinstance(value, dict):
            result = {key: serialize_sets(item) for key, item in value.items()}

            match = result.get("match")
            if (
                isinstance(match, dict)
                and match.get("op") == "in"
                and isinstance(match.get("right"), dict)
                and "set" in match["right"]
            ):
                match["op"] = "=="

            return result

        return value

    actual["nftables"] = serialize_sets(actual["nftables"])

    assert policy_matches(actual, expected)


def test_preflight_reads_only_and_fails_closed(monkeypatch):
    value = profile()
    commands = []

    def run(args, **kwargs):
        commands.append(args)
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {"nftables": [i["add"] for i in firewall_policy(value.owner)["nftables"]]}
            ),
        )

    monkeypatch.setattr("deploy.controller.public_runtime.subprocess.run", run)
    monkeypatch.setattr("deploy.controller.public_runtime.os.geteuid", lambda: 0, raising=False)
    monkeypatch.setattr("deploy.controller.public_runtime.sys.platform", "linux")
    value.preflight()
    assert commands == [["nft", "-j", "list", "table", "inet", "mls_public_" + value.owner]]
    monkeypatch.setattr(
        "deploy.controller.public_runtime.subprocess.run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout=""),
    )
    with pytest.raises(RuntimeError, match="firewall"):
        value.preflight()


def test_overlay_contains_hard_storage_and_all_service_limits():
    path = profile().compose_files({"public": True, "slot": 0})[0]
    from pathlib import Path

    overlay = Path(path).read_text()
    assert "volumes: !override" in overlay
    assert "type: tmpfs" in overlay and "target: /data" in overlay
    assert "size: ${MLS_PUBLIC_WORKSPACE_BYTES}" in overlay
    assert "networks: !override [application]" in overlay
    assert overlay.count("memswap_limit:") == 3
    assert overlay.count("pids_limit:") == 3
    assert overlay.count("dns: [127.0.0.1]") == 3
    assert "com.docker.network.bridge.name: ${MLS_PUBLIC_BRIDGE}" in overlay
    assert "internal: true" in overlay


def inspection_fixture():
    value, item = profile(), {"public": True, "slot": 0, "project": "owned"}
    containers = []
    env = value.env(item)
    for service, name in (("backend", "BACKEND"), ("frontend", "FRONTEND"), ("web", "PROXY")):
        host = {
            "Memory": int(env["MLS_PUBLIC_" + name + "_MEMORY"]),
            "MemorySwap": int(env["MLS_PUBLIC_" + name + "_MEMORY"]),
            "NanoCpus": round(float(env["MLS_PUBLIC_" + name + "_CPUS"]) * 1_000_000_000),
            "PidsLimit": 128,
            "Dns": ["127.0.0.1"],
            "ReadonlyRootfs": True,
            "LogConfig": {"Type": "local", "Config": {"max-size": "5m", "max-file": "2"}},
        }
        mounts = []
        if service == "backend":
            mounts = [{"Type": "tmpfs", "Destination": "/data"}]
            host["Mounts"] = [
                {"Type": "tmpfs", "Target": "/data", "TmpfsOptions": {"SizeBytes": 256 * 1024**2}}
            ]
        containers.append(
            {
                "Config": {
                    "Labels": {
                        "com.docker.compose.service": service,
                        "com.docker.compose.project": "owned",
                    }
                },
                "HostConfig": host,
                "Mounts": mounts,
                "NetworkSettings": {"Networks": {"owned_application": {"NetworkID": "d" * 64}}},
            }
        )
    network = {
        "Internal": True,
        "Driver": "bridge",
        "Options": {"com.docker.network.bridge.name": env["MLS_PUBLIC_BRIDGE"]},
        "Labels": {"com.docker.compose.project": "owned"},
    }
    item["container_id"] = "c" * 64
    network.update(
        Id="d" * 64,
        Name="owned_application",
        Containers={},
        IPAM={"Config": [{"Subnet": "172.21.0.0/24", "Gateway": "172.21.0.1"}]},
    )
    network["Labels"]["com.docker.compose.network"] = "application"
    for i, (info, char) in enumerate(zip(containers, "abc", strict=True), 2):
        cid, eid, address = char * 64, str(i) * 64, f"172.21.0.{i}"
        info.update(
            Id=cid,
            RestartCount=0,
            State={"Running": True, "Health": {"Status": "healthy"}, "StartedAt": "first-boot"},
        )
        info["HostConfig"].update(PortBindings={}, PublishAllPorts=False)
        info["NetworkSettings"]["Ports"] = {"8080/tcp": None}
        info["NetworkSettings"]["Networks"]["owned_application"].update(
            IPAddress=address, EndpointID=eid, IPPrefixLen=24
        )
        network["Containers"][cid] = {"EndpointID": eid, "IPv4Address": address + "/24"}
    runner = Mock()
    runner.compose.return_value = "\n".join(character * 64 for character in "abc")
    runner._run.side_effect = lambda args, row: json.dumps(
        [network] if args[0] == "network" else containers
    )
    value.preflight = Mock()
    return value, item, runner, containers, network


def test_verify_inspects_effective_container_and_network_configuration():
    value, item, runner, _, _ = inspection_fixture()
    value.verify(item, runner)
    value.preflight.assert_called_once()
    assert runner._run.call_args_list[-1].args[0] == ["network", "inspect", "d" * 64]


@pytest.mark.parametrize(
    "change",
    [
        "disk",
        "swap",
        "cpu",
        "dns",
        "extra_network",
        "external",
        "wrong_bridge",
        "wrong_owner",
        "logs",
    ],
)
def test_verify_fails_closed_on_effective_configuration_drift(change):
    value, item, runner, containers, network = inspection_fixture()
    if change == "disk":
        containers[0]["Mounts"][0]["Type"] = "volume"
    elif change == "swap":
        containers[1]["HostConfig"]["MemorySwap"] = -1
    elif change == "cpu":
        containers[2]["HostConfig"]["NanoCpus"] = 0
    elif change == "dns":
        containers[0]["HostConfig"]["Dns"] = []
    elif change == "extra_network":
        containers[2]["NetworkSettings"]["Networks"]["ingress"] = {"NetworkID": "other"}
    elif change == "external":
        network["Internal"] = False
    elif change == "wrong_bridge":
        network["Options"]["com.docker.network.bridge.name"] = "other"
    elif change == "logs":
        containers[0]["HostConfig"]["LogConfig"] = {"Type": "json-file", "Config": {}}
    else:
        containers[1]["Config"]["Labels"]["com.docker.compose.project"] = "other"
    with pytest.raises(RuntimeError, match="verification"):
        value.verify(item, runner)


def firewall_verdict(policy, hook, incoming, outgoing, state="new", direction="original"):
    """Evaluate generated match/verdict expressions against packet metadata."""
    for item in policy["nftables"]:
        rule = item["add"].get("rule")
        if not rule or rule["chain"] != hook:
            continue
        matched = True
        for expression in rule["expr"]:
            if "match" in expression:
                match = expression["match"]
                if "meta" in match["left"]:
                    actual = {"iifname": incoming, "oifname": outgoing}[
                        match["left"]["meta"]["key"]
                    ]
                else:
                    actual = {"state": state, "direction": direction}[match["left"]["ct"]["key"]]
                expected = match["right"]
                matched = matched and (
                    actual in expected["set"] if match["op"] == "in" else actual == expected
                )
            elif matched and ("accept" in expression or "drop" in expression):
                return "drop" if "drop" in expression else "accept"
    return "accept"


@pytest.mark.parametrize("slot", range(8))
def test_firewall_packet_matrix_blocks_host_cross_runtime_and_egress(slot):
    policy = firewall_policy("a" * 12)
    source = "mp" + "a" * 10 + str(slot)
    other = "mp" + "a" * 10 + str((slot + 1) % 8)
    assert firewall_verdict(policy, "input", source, "") == "drop"
    assert firewall_verdict(policy, "input", source, "", "established", "original") == "drop"
    assert firewall_verdict(policy, "input", source, "", "established", "reply") == "accept"
    assert firewall_verdict(policy, "forward", source, source) == "accept"
    for destination in (other, "eth0", "docker0"):
        assert firewall_verdict(policy, "forward", source, destination) == "drop"
        assert firewall_verdict(policy, "forward", source, destination, "established") == "drop"
    assert firewall_verdict(policy, "forward", source, other, "established", "reply") == "drop"
    assert firewall_verdict(policy, "forward", source, "eth0", "established", "reply") == "accept"
    assert firewall_verdict(policy, "forward", "unrelated", "eth0") == "accept"
