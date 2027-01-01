#!/usr/bin/bash
# Installed only inside a validated root-owned trusted release.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo 'Run as root.' >&2; exit 1; }
exec /usr/bin/python3 -I -S /opt/mlstudio-trusted/current/firewall.pyz
