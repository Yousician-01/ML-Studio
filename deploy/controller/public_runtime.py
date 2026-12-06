"""Fail-closed public Compose limits and an operator-installed host firewall.

The CLI writes JSON only. An operator reviews and installs it with
``sudo nft -j -f FILE`` before enabling public admission. The controller never
changes host firewall rules. Rules cover IPv4 and IPv6 using the inet family.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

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


def _owner(owner):
    if not isinstance(owner, str) or not re.fullmatch("[0-9a-f]{12}", owner):
        raise ValueError("Invalid public runtime owner")
    return owner


def bridge_name(owner, slot):
    _owner(owner)
    if type(slot) is not int or not 0 <= slot < 8:
        raise ValueError("Invalid public runtime slot")
    return f"mp{owner[:10]}{slot}"


def firewall_policy(owner):
    """Return an nft JSON transaction, without flushing unrelated host rules."""
    table = "mls_public_" + _owner(owner)
    objects = [{"table": {"family": "inet", "name": table}}]
    for hook in ("input", "forward"):
        objects.append(
            {
                "chain": {
                    "family": "inet",
                    "table": table,
                    "name": hook,
                    "type": "filter",
                    "hook": hook,
                    "prio": -10,
                    "policy": "accept",
                }
            }
        )
        for slot in range(8):
            bridge = bridge_name(owner, slot)
            incoming = {
                "match": {"op": "==", "left": {"meta": {"key": "iifname"}}, "right": bridge}
            }
            established = {
                "match": {
                    "op": "in",
                    "left": {"ct": {"key": "state"}},
                    "right": {"set": ["established", "related"]},
                }
            }
            reply = {"match": {"op": "==", "left": {"ct": {"key": "direction"}}, "right": "reply"}}
            expressions = []
            if hook == "forward":
                outgoing = {
                    "match": {"op": "==", "left": {"meta": {"key": "oifname"}}, "right": bridge}
                }
                expressions.append([incoming, outgoing, {"accept": None}])
                other_public = {
                    "match": {
                        "op": "in",
                        "left": {"meta": {"key": "oifname"}},
                        "right": {"set": [bridge_name(owner, index) for index in range(8)]},
                    }
                }
                expressions.append([incoming, other_public, {"counter": None}, {"drop": None}])
            expressions.extend(
                (
                    [incoming, established, reply, {"accept": None}],
                    [incoming, {"counter": None}, {"drop": None}],
                )
            )
            for expression in expressions:
                objects.append(
                    {"rule": {"family": "inet", "table": table, "chain": hook, "expr": expression}}
                )
    return {"nftables": [{"add": item} for item in objects]}



def _canonical(document):
    """Normalize nft JSON while preserving rule ordering and semantics."""

    def normalize(value):
        if isinstance(value, list):
            return [normalize(item) for item in value]

        if isinstance(value, dict):
            result = {
                key: normalize(item)
                for key, item in value.items()
            }

            match = result.get("match")
            if (
                isinstance(match, dict)
                and match.get("op") == "in"
                and isinstance(match.get("right"), dict)
                and "set" in match["right"]
            ):
                # nftables may serialize set membership as == with a set.
                match["op"] = "=="

            return result

        return value

    result = []

    for item in document["nftables"]:
        if "metainfo" in item:
            continue

        item = item.get("add", item)

        if len(item) != 1:
            raise ValueError("Unexpected nft object")

        kind, body = next(iter(item.items()))

        body = {
            key: value
            for key, value in body.items()
            if key not in {"handle", "index"}
        }

        if kind == "rule":
            body["expr"] = [
                expr
                for expr in body["expr"]
                if "counter" not in expr
            ]

        body = normalize(body)
        result.append((kind, body))

    definitions = sorted(
        (item for item in result if item[0] != "rule"),
        key=lambda item: json.dumps(item, sort_keys=True),
    )

    rules = {}

    for kind, body in result:
        if kind == "rule":
            rules.setdefault(body["chain"], []).append(body)

    return definitions, rules


def policy_matches(actual, expected):
    try:
        return _canonical(actual) == _canonical(expected)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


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
            seen, networks = set(), set()
            for info in containers:
                labels = info["Config"]["Labels"]
                service = labels["com.docker.compose.service"]
                name = {"backend": "backend", "frontend": "frontend", "web": "proxy"}[service]
                if service in seen or labels["com.docker.compose.project"] != row["project"]:
                    raise ValueError("Unowned or duplicate container")
                seen.add(service)
                host = info["HostConfig"]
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
            network = json.loads(runner._run(["network", "inspect", networks.pop()], row))[0]
            if (
                not network["Internal"]
                or network["Driver"] != "bridge"
                or network["Options"]["com.docker.network.bridge.name"] != env["MLS_PUBLIC_BRIDGE"]
                or network["Labels"]["com.docker.compose.project"] != row["project"]
            ):
                raise ValueError("Missing isolated bridge")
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
