"""Isolated privileged firewall entry point, packaged with the shared policy."""

import json
import os
import re
import subprocess
from pathlib import Path

from firewall_policy import firewall_policy


def main():
    if os.geteuid() != 0:
        raise SystemExit("Root required")
    path = Path("/etc/mlstudio/public-firewall.json")
    for parent in [path, *path.parents]:
        info = parent.lstat()
        if parent.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise SystemExit("Unprotected firewall policy path")
    policy = json.loads(path.read_text())
    table = policy["nftables"][0]["add"]["table"]["name"]
    if not re.fullmatch(r"mls_public_[0-9a-f]{12}", table):
        raise SystemExit("Invalid firewall owner")
    if policy != firewall_policy(table.removeprefix("mls_public_")):
        raise SystemExit("Firewall document differs from generated policy")
    probe = subprocess.run(
        ["/usr/sbin/nft", "-j", "list", "table", "inet", table],
        capture_output=True,
        timeout=10,
        check=False,
    )
    if probe.returncode == 0:
        policy["nftables"].insert(0, {"delete": {"table": {"family": "inet", "name": table}}})
    transaction = json.dumps(policy).encode()
    subprocess.run(
        ["/usr/sbin/nft", "-c", "-j", "-f", "-"], input=transaction, check=True, timeout=10
    )
    subprocess.run(["/usr/sbin/nft", "-j", "-f", "-"], input=transaction, check=True, timeout=10)


if __name__ == "__main__":
    main()
