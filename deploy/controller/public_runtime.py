"""Fail-closed public Compose limits and an operator-installed host firewall.

The CLI writes JSON only. An operator reviews and installs it with
``sudo nft -j -f FILE`` before enabling public admission. The controller never
changes host firewall rules. Rules cover IPv4 and IPv6 using the inet family.
"""

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from deploy.controller.endpoint import RuntimeEndpoint
from deploy.controller.firewall_policy import _owner, bridge_name, firewall_policy, policy_matches

OVERLAY = Path(__file__).with_name("public.override.yaml")
DEFAULTS = {
    "workspace_bytes": 256 * 1024**2,
    "backend_memory": 2 * 1024**3,
    "frontend_memory": 512 * 1024**2,
    "proxy_memory": 128 * 1024**2,
    "backend_cpus": 1.0,
    "frontend_cpus": 0.5,
    "proxy_cpus": 0.25,
    "pids": 128,
    "run_seconds": 90,
}


class PublicProfile:
    def __init__(self, settings, owner):
        self.settings = settings
        self.owner = _owner(owner)

    def env(self, row):
        if not row.get("public"):
            return {}
        result = {"MLS_PUBLIC_BRIDGE": bridge_name(self.owner, row.get("slot"))}
        for name, default in DEFAULTS.items():
            result["MLS_PUBLIC_" + name.upper()] = str(
                getattr(self.settings, "public_" + name, default)
            )
        result["MLSTUDIO_RUN_TIMEOUT_SECONDS"] = result["MLS_PUBLIC_RUN_SECONDS"]
        return result

    def compose_files(self, row):
        if not row.get("public"):
            return []
        bridge_name(self.owner, row.get("slot"))
        return [str(OVERLAY)]

    def preflight(self):
        """Require the exact owner policy already installed on the local host."""
        if sys.platform != "linux":
            raise RuntimeError("Public firewall requires a local Linux Docker host")
        prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
        try:
            response = subprocess.run(
                [*prefix, "nft", "-j", "list", "table", "inet", "mls_public_" + self.owner],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            valid = response.returncode == 0 and policy_matches(
                json.loads(response.stdout), firewall_policy(self.owner)
            )
        except (OSError, ValueError, subprocess.TimeoutExpired):
            valid = False
        if not valid:
            raise RuntimeError(
                "Public firewall missing or different; install the generated owner policy"
            )

    def verify(self, row, runner):
        """Check effective Docker limits and network membership, not YAML intent."""
        if not row.get("public"):
            return
        self.preflight()
        env = self.env(row)
        try:
            ids = runner.compose(row, "ps", "--quiet").splitlines()
            if len(ids) != 3 or any(not re.fullmatch("[0-9a-f]{64}", cid) for cid in ids):
                raise ValueError("Unexpected public container count")
            containers = json.loads(runner._run(["inspect", *ids], row))
            if (
                len(set(ids)) != 3
                or len(containers) != 3
                or {c["Id"] for c in containers} != set(ids)
            ):
                raise ValueError("Public container identity mismatch")
            seen, networks = set(), set()
            web = None
            for info in containers:
                labels = info["Config"]["Labels"]
                service = labels["com.docker.compose.service"]
                name = {"backend": "backend", "frontend": "frontend", "web": "proxy"}[service]
                if service in seen or labels["com.docker.compose.project"] != row["project"]:
                    raise ValueError("Unowned or duplicate container")
                seen.add(service)
                if (
                    info["State"]["Running"] is not True
                    or info["State"].get("Health", {}).get("Status") != "healthy"
                ):
                    raise ValueError("Public service is not healthy")
                if service == "web":
                    if info["Id"] != row["container_id"]:
                        raise ValueError("Unexpected web container identity")
                    web = info
                host = info["HostConfig"]
                if (
                    host.get("PublishAllPorts")
                    or any((host.get("PortBindings") or {}).values())
                    or any(info["NetworkSettings"].get("Ports", {}).values())
                ):
                    raise ValueError("Public runtime must not publish host ports")
                memory = int(env["MLS_PUBLIC_" + name.upper() + "_MEMORY"])
                cpus = float(env["MLS_PUBLIC_" + name.upper() + "_CPUS"])
                if (
                    host["Memory"] != memory
                    or host["MemorySwap"] != memory
                    or host["NanoCpus"] != round(cpus * 1_000_000_000)
                    or host["PidsLimit"] != int(env["MLS_PUBLIC_PIDS"])
                    or host["Dns"] != ["127.0.0.1"]
                    or not host["ReadonlyRootfs"]
                ):
                    raise ValueError("Missing public resource limits")
                if host["LogConfig"] != {
                    "Type": "local",
                    "Config": {"max-size": "5m", "max-file": "2"},
                }:
                    raise ValueError("Missing bounded container logs")
                attached = info["NetworkSettings"]["Networks"]
                if len(attached) != 1:
                    raise ValueError("Unexpected public network")
                networks.add(next(iter(attached.values()))["NetworkID"])
                if service == "backend":
                    mounts = [mount for mount in info["Mounts"] if mount["Destination"] == "/data"]
                    tmpfs = [
                        mount for mount in host.get("Mounts", []) if mount.get("Target") == "/data"
                    ]
                    if (
                        len(mounts) != 1
                        or mounts[0]["Type"] != "tmpfs"
                        or len(tmpfs) != 1
                        or tmpfs[0]["Type"] != "tmpfs"
                        or tmpfs[0]["TmpfsOptions"]["SizeBytes"]
                        != int(env["MLS_PUBLIC_WORKSPACE_BYTES"])
                    ):
                        raise ValueError("Workspace is not bounded tmpfs")
            if seen != {"backend", "frontend", "web"} or len(networks) != 1:
                raise ValueError("Unexpected public service or network")
            network_id = networks.pop()
            if not re.fullmatch("[0-9a-f]{64}", network_id):
                raise ValueError("Invalid public network identity")
            network = json.loads(runner._run(["network", "inspect", network_id], row))[0]
            if (
                network["Id"] != network_id
                or network["Name"] != row["project"] + "_application"
                or network["Labels"]["com.docker.compose.network"] != "application"
                or set(network["Containers"]) != set(ids)
                or not network["Internal"]
                or network["Driver"] != "bridge"
                or network["Options"]["com.docker.network.bridge.name"] != env["MLS_PUBLIC_BRIDGE"]
                or network["Labels"]["com.docker.compose.project"] != row["project"]
            ):
                raise ValueError("Missing isolated bridge")
            subnets = [
                ipaddress.ip_network(entry["Subnet"], strict=True)
                for entry in network["IPAM"]["Config"]
                if entry.get("Subnet")
            ]
            ipv4 = [subnet for subnet in subnets if subnet.version == 4]
            if len(ipv4) != 1:
                raise ValueError("Ambiguous IPv4 subnet")
            subnet = ipv4[0]
            addresses = set()
            for info in containers:
                attached = info["NetworkSettings"]["Networks"]
                if set(attached) != {network["Name"]}:
                    raise ValueError("Unexpected public network membership")
                attached = attached[network["Name"]]
                address = ipaddress.IPv4Address(attached["IPAddress"])
                endpoint_id = attached["EndpointID"]
                assignment = network["Containers"][info["Id"]]
                gateways = {entry.get("Gateway") for entry in network["IPAM"]["Config"]}
                if (
                    address not in subnet
                    or not address.is_private
                    or address.is_loopback
                    or address.is_link_local
                    or address.is_multicast
                    or address.is_unspecified
                    or address in {subnet.network_address, subnet.broadcast_address}
                    or str(address) in gateways
                    or address in addresses
                    or attached["IPPrefixLen"] != subnet.prefixlen
                    or not re.fullmatch("[0-9a-f]{64}", endpoint_id)
                    or assignment["EndpointID"] != endpoint_id
                    or assignment["IPv4Address"] != f"{address}/{subnet.prefixlen}"
                ):
                    raise ValueError("Untrusted public container address")
                addresses.add(address)
            attached = web["NetworkSettings"]["Networks"][network["Name"]]
            started_at, restart_count = web["State"]["StartedAt"], web["RestartCount"]
            if not isinstance(started_at, str) or not started_at or type(restart_count) is not int:
                raise ValueError("Missing container incarnation")
            return RuntimeEndpoint(
                f"http://{attached['IPAddress']}:8080",
                web["Id"],
                network_id,
                attached["EndpointID"],
                started_at,
                restart_count,
            )
        except (RuntimeError, KeyError, ValueError, TypeError, IndexError, AttributeError):
            raise RuntimeError("Public runtime resource or network verification failed") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write-firewall", type=Path, required=True, metavar="FILE")
    args = parser.parse_args()
    from .state import Settings, Store

    store = Store(Settings.from_environment())
    try:
        # Store holds the exclusive controller lease; refuse a running controller.
        with args.write_firewall.open("x", encoding="utf-8") as stream:
            json.dump(firewall_policy(store.owner), stream, indent=2)
            stream.write("\n")
    finally:
        store.close()


if __name__ == "__main__":
    main()
