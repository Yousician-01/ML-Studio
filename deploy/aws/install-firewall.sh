#!/usr/bin/env bash
# Reinstall one generated owner table atomically; do not flush Docker/host rules.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo 'Run as root.' >&2; exit 1; }
policy=/etc/mlstudio/public-firewall.json
[[ -f "$policy" && ! -L "$policy" ]] || { echo 'Missing regular firewall policy.' >&2; exit 1; }
transaction=$(mktemp /run/mlstudio-firewall.XXXXXX)
trap 'rm -f "$transaction"' EXIT
/opt/mlstudio-venv/bin/python - "$policy" "$transaction" <<'PY'
import json
import re
import subprocess
import sys
from pathlib import Path
from deploy.controller.public_runtime import firewall_policy
policy = json.loads(Path(sys.argv[1]).read_text())
table = policy['nftables'][0]['add']['table']['name']
if not re.fullmatch(r'mls_public_[0-9a-f]{12}', table):
    raise SystemExit('Invalid firewall owner')
if policy != firewall_policy(table.removeprefix('mls_public_')):
    raise SystemExit('Firewall document differs from the generated owner policy')
probe = subprocess.run(['/usr/sbin/nft', '-j', 'list', 'table', 'inet', table],
                       capture_output=True)
if probe.returncode == 0:
    policy['nftables'].insert(0, {'delete': {'table': {'family': 'inet', 'name': table}}})
Path(sys.argv[2]).write_text(json.dumps(policy))
PY
/usr/sbin/nft -c -j -f "$transaction"
/usr/sbin/nft -j -f "$transaction"
