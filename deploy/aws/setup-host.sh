#!/usr/bin/env bash
# Run on Ubuntu 24.04 x86_64 after placing this reviewed checkout at /opt/mlstudio.
# Usage: sudo bash /opt/mlstudio/deploy/aws/setup-host.sh play.example.com
# This installs host packages/services only. It never fetches code or builds images.
set -euo pipefail
umask 077
fail() { printf '%s\n' "$*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || fail 'Run as root.'
[[ $# -eq 1 ]] || fail 'Usage: setup-host.sh play.example.com'
domain=$1
[[ ${#domain} -le 253 && $domain != *..* && $domain != -* && $domain != *- && $domain == *.* ]] || fail 'Use a DNS hostname without a scheme, path or port.'
[[ $domain =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ]] || fail 'Use a lowercase DNS hostname.'
IFS=. read -r -a labels <<< "$domain"
for label in "${labels[@]}"; do
    [[ ${#label} -le 63 && $label =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] || fail 'Invalid DNS label.'
done
. /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 && $(uname -m) == x86_64 ]] || fail 'Requires Ubuntu 24.04 x86_64.'
[[ $(stat -fc %T /sys/fs/cgroup) == cgroup2fs ]] || fail 'Requires unified cgroup v2.'
project=/opt/mlstudio
[[ $(realpath "$(dirname "${BASH_SOURCE[0]}")/../..") == "$project" ]] || fail 'Place the reviewed checkout at /opt/mlstudio first.'
[[ -f $project/deploy/controller/requirements.txt && -f $project/deploy/aws/idle_monitor.py ]] || fail 'Incomplete controller/host checkout.'
# Reruns must not interrupt sessions or update their dependencies underfoot.
if systemctl is-active --quiet mlstudio-controller.service; then
    fail 'Stop the controller after draining sessions before rerunning setup.'
fi
# Fail instead of silently uninstalling an existing distribution Docker stack.
for package in docker.io docker-compose docker-compose-v2 podman-docker containerd runc; do
    if dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q 'install ok installed'; then
        fail "Remove conflicting package $package explicitly before installing official Docker."
    fi
done
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl gnupg python3 python3-venv nftables sudo
install -d -m 0755 /etc/apt/keyrings
curl --fail --silent --show-error --location https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod 0644 /etc/apt/keyrings/docker.asc
cat > /etc/apt/sources.list.d/docker.sources <<'SOURCES'
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: noble
Components: stable
Architectures: amd64
Signed-By: /etc/apt/keyrings/docker.asc
SOURCES
# Key and signed-by scoped repository follow Caddy's official package instructions.
key_download=$(mktemp /run/mlstudio-caddy-key.XXXXXX)
trap 'rm -f "$key_download"; if [[ -n ${bootstrap_dir:-} ]]; then rm -f "$bootstrap_dir/policy.json"; rmdir "$bootstrap_dir"; fi' EXIT
curl --fail --silent --show-error --location https://dl.cloudsmith.io/public/caddy/stable/gpg.key -o "$key_download"
gpg --batch --yes --dearmor --output /etc/apt/keyrings/caddy-stable.gpg "$key_download"
chmod 0644 /etc/apt/keyrings/caddy-stable.gpg
cat > /etc/apt/sources.list.d/caddy-stable.list <<'SOURCES'
deb [signed-by=/etc/apt/keyrings/caddy-stable.gpg] https://dl.cloudsmith.io/public/caddy/stable/deb/debian any-version main
SOURCES
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin caddy
systemctl enable --now docker.service
[[ $(docker info --format '{{.CgroupVersion}}') == 2 ]] || fail 'Docker did not detect cgroup v2.'
docker compose version >/dev/null
getent group mlstudio >/dev/null || groupadd --system mlstudio
if ! id mlstudio >/dev/null 2>&1; then
    useradd --system --gid mlstudio --home-dir /var/lib/mlstudio --no-create-home --shell /usr/sbin/nologin mlstudio
fi
# Do not move existing HOME contents: an older install may use STATE as HOME.
# Keep the persistent registry in place while assigning a distinct service home.
usermod --home /var/lib/mlstudio mlstudio
usermod --append --groups docker mlstudio
# The code/venv must not be writable by the service: the firewall unit runs code as root.
chown -R root:root "$project"
# Production checkout contains code only; keep secrets in /etc/mlstudio.
chmod -R a+rX,go-w "$project"
chmod 0755 "$project/deploy/aws/install-firewall.sh"
[[ ! -L /var/lib/mlstudio && ! -L /var/lib/mlstudio-controller ]] || fail 'Service home/state must not be symlinks.'
install -d -o mlstudio -g mlstudio -m 0700 /var/lib/mlstudio /var/lib/mlstudio-controller
install -d -o root -g root -m 0700 /etc/mlstudio
if [[ ! -e /opt/mlstudio-venv ]]; then python3 -m venv /opt/mlstudio-venv; fi
[[ ! -L /opt/mlstudio-venv && -x /opt/mlstudio-venv/bin/python ]] || fail 'Invalid existing virtual environment.'
chown -R root:root /opt/mlstudio-venv
/opt/mlstudio-venv/bin/python -m pip install --disable-pip-version-check -r "$project/deploy/controller/requirements.txt"
# umask 077 also applies to pip output: grant the nonroot service read/traverse
# access only after installation, while retaining root ownership and write access.
chmod -R a+rX,go-w /opt/mlstudio-venv
# Never replace an operator's existing configuration or print a credential.
if [[ ! -e /etc/mlstudio/controller.env ]]; then
    /opt/mlstudio-venv/bin/python - "$project/deploy/aws/controller.env.example" "$domain" <<'PY'
import secrets
import sys
from pathlib import Path
text = Path(sys.argv[1]).read_text()
text = text.replace('play.example.com', sys.argv[2])
text = text.replace('GENERATE_ON_HOST_AT_LEAST_32_RANDOM_CHARACTERS', secrets.token_urlsafe(48))
with Path('/etc/mlstudio/controller.env').open('x') as stream:
    stream.write(text)
PY
fi
[[ -f /etc/mlstudio/controller.env && ! -L /etc/mlstudio/controller.env ]] || fail 'Configuration must be a regular file.'
chown root:root /etc/mlstudio/controller.env
chmod 0600 /etc/mlstudio/controller.env
# Parse the supported simple KEY=value format without sourcing arbitrary shell code.
/opt/mlstudio-venv/bin/python - "$domain" <<'PY'
import sys
from pathlib import Path
values = {}
for line in Path('/etc/mlstudio/controller.env').read_text().splitlines():
    if not line.strip() or line.lstrip().startswith('#'):
        continue
    key, separator, value = line.partition('=')
    if not separator or key.strip() != key or value.strip() != value:
        raise SystemExit('Use simple KEY=value lines in controller.env')
    values[key] = value
if values.get('MLS_CONTROLLER_STATE') != '/var/lib/mlstudio-controller':
    raise SystemExit('Existing state path differs; migrate explicitly before setup')
if values.get('MLS_CONTROLLER_ORIGIN') != 'https://' + sys.argv[1]:
    raise SystemExit('Existing origin differs from requested hostname')
secret = values.get('MLS_CONTROLLER_INFRA_TOKEN', '')
if len(secret) < 32 or secret == 'GENERATE_ON_HOST_AT_LEAST_32_RANDOM_CHARACTERS':
    raise SystemExit('Configure a random infrastructure token of at least 32 characters')
PY
# Generate using the existing exclusive Store lease, as its nonroot owner.
# This refuses an active controller, preserves owner/access-token and needs no images.
bootstrap_dir=$(mktemp -d /run/mlstudio-bootstrap.XXXXXX)
chown mlstudio:mlstudio "$bootstrap_dir"
cd "$project"
runuser -u mlstudio -- env HOME=/var/lib/mlstudio PYTHONDONTWRITEBYTECODE=1 MLS_CONTROLLER_STATE=/var/lib/mlstudio-controller \
    /opt/mlstudio-venv/bin/python -m deploy.controller.public_runtime --write-firewall "$bootstrap_dir/policy.json"
install -o root -g root -m 0600 "$bootstrap_dir/policy.json" /etc/mlstudio/public-firewall.json
owner=$(/opt/mlstudio-venv/bin/python - /etc/mlstudio/public-firewall.json <<'PY'
import json
import re
import sys
from pathlib import Path
name = json.loads(Path(sys.argv[1]).read_text())['nftables'][0]['add']['table']['name']
if not re.fullmatch(r'mls_public_[0-9a-f]{12}', name):
    raise SystemExit('Invalid generated firewall owner')
print(name)
PY
)
printf 'mlstudio ALL=(root) NOPASSWD: /usr/sbin/nft -j list table inet %s\n' "$owner" > /etc/sudoers.d/mlstudio-firewall
chmod 0440 /etc/sudoers.d/mlstudio-firewall
visudo -cf /etc/sudoers.d/mlstudio-firewall
for unit in mlstudio-controller.service mlstudio-firewall.service mlstudio-idle.service mlstudio-idle.timer; do
    install -o root -g root -m 0644 "$project/deploy/aws/$unit" "/etc/systemd/system/$unit"
done
# Preserve existing Caddy edits on rerun; the operator controls the public body cap.
if [[ ! -e /etc/mlstudio/caddy-installed ]]; then
    if [[ -f /etc/caddy/Caddyfile && ! -e /etc/mlstudio/Caddyfile.before-mlstudio ]]; then
        cp --preserve=mode,ownership,timestamps /etc/caddy/Caddyfile /etc/mlstudio/Caddyfile.before-mlstudio
    fi
    sed "s/__PLAYGROUND_DOMAIN__/$domain/g" "$project/deploy/aws/Caddyfile" > /etc/caddy/Caddyfile
    chown root:root /etc/caddy/Caddyfile
    chmod 0644 /etc/caddy/Caddyfile
    touch /etc/mlstudio/caddy-installed
fi
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl daemon-reload
systemctl enable mlstudio-firewall.service mlstudio-controller.service mlstudio-idle.timer caddy.service
systemctl restart mlstudio-firewall.service
runuser -u mlstudio -- sudo -n /usr/sbin/nft -j list table inet "$owner" >/dev/null
systemctl start mlstudio-controller.service mlstudio-idle.timer
systemctl restart caddy.service
printf '%s\n' 'Host services installed. Configuration/secrets: /etc/mlstudio/controller.env.' \
    'Anonymous access and idle shutdown default OFF. Review settings before enabling.' \
    'Build/load the three application images separately; no boot-time image builds occur.' \
    'Keep /opt/mlstudio, /var/lib/docker, and /var/lib/mlstudio-controller on persistent EBS.' \
    'Set EC2 instance-initiated shutdown behavior to stop before enabling idle shutdown.'
