# Limited anonymous playground profile

Status: implementation and local automated checks only. Keep
`MLS_CONTROLLER_PUBLIC` unset (private mode) until the acceptance checklist below
passes on the intended Linux Docker host. Existing private Docker acceptance does
not establish acceptance of this new profile. No host/container security probes
or public deployment were performed on the Windows development machine.

## What changes, and what stays private

The existing launcher at `/__controller` starts anonymous sessions only when
`MLS_CONTROLLER_PUBLIC=1`. The existing controller API, cookie ownership, Compose
stack and three prebuilt images are reused. No website, core product, application
schema, CLI branch, model compiler or MLflow implementation changes are required.
Private mode still requires the launcher bearer token. Public mode does not
publish that token, an administrative session list, Docker configuration, ports,
workspace paths or cleanup controls for somebody else's session. Supplying a
bearer token does not bypass any public limits.

An opaque, random HttpOnly, host-only, SameSite=Strict cookie identifies a visitor.
Only its SHA-256 digest is stored. Knowing a session or Project ID conveys no
ownership. HTTPS origins set Secure cookies and HSTS. All controller and proxied
responses, including errors, use `Cache-Control: no-store` and `Vary: Cookie`.
Unsafe methods require an exact configured Origin, including session creation
and deletion. Cross-site Fetch Metadata requests and unexpected Hosts are denied.
There is no CORS allowance. Use a dedicated origin with TLS; do not put unrelated
applications on that origin or expose the upstream runtime ports.

Public visitors receive three independent synthetic demonstration Projects.
Binary and multiclass classification each have 120 rows and four source columns.
The daily-demand regression demo has 365 dates spanning 2025 and five source
columns. Its datetime source feeds month, day-of-week and day-of-year extraction,
with numeric/categorical predictors and a numeric demand target. The supported
80/20 random split demonstrates datetime feature engineering; it is not a
chronological forecasting backtest. Each Project has a ready visual pipeline.
Visitors may inspect Data/Explore, change semantics, Prepare, configure Train,
run visual models, Evaluate, compare Runs and inspect generated/historical code.

The controller denies **all visitor uploads**, Project creation/deletion, manual
code-draft mutations, manual Code Runs, unlisted APIs and arbitrary filesystem
routes. Generated Python remains viewable. The existing application still denies
manual execution through its container entrypoint and Nginx. Read-only active
code-draft lookup remains available because the workspace provider requires it.
Unsupported actions remain visible in the unchanged product UI and return a
sanitized error; this is intentional for the initial limited launch. Do not enter
personal information, real datasets or confidential Project text.

## Enforced budgets

Defaults below apply only to public provisioned runtimes:

| Control | Default |
| --- | --- |
| Concurrent stacks (starting + ready + stopping) | 2 |
| Absolute lifetime, including startup | 1800 seconds |
| New sessions per actual peer | 2 per 600 seconds |
| New sessions globally | 6 per 60 seconds |
| Requests per actual peer | 240 per 60 seconds |
| Requests globally | peer request limit multiplied by capacity |
| Simultaneous upstream responses per visitor | 4 |
| Visual training attempts per visitor across all Projects | 5 |
| Generated training execution timeout | 90 seconds |
| Public request body / read deadline | 64 KiB / 10 seconds |
| Session creation body / read deadline | 4096 bytes / 10 seconds |
| Backend | 1 CPU, 2 GiB RAM, 128 PIDs |
| Frontend | 0.5 CPU, 512 MiB RAM, 128 PIDs |
| Nginx | 0.25 CPU, 128 MiB RAM, 128 PIDs |
| Managed workspace `/data` | 256 MiB kernel-enforced tmpfs |
| Public Docker logs per service | local driver, 5 MiB x 2 files |

Memory+swap equals memory, so container swap is disabled. Workspace pages count
against backend memory as well as the tmpfs limit. Existing smaller `/tmp` and
frontend cache tmpfs mounts remain bounded. Exhausting `/data` cannot grow the
host workspace filesystem. This is a hard workspace budget, not a total host disk
quota: images, Docker metadata and the private controller ledger still need host
monitoring. Containers remain read-only, unprivileged, cap-dropped, without Docker
socket mounts. The launcher binds loopback, disables forwarded-header trust and
access logs, limits concurrent connections to 32, header buffering to 8 KiB and
keepalive to five seconds.

Public pipeline JSON is finite, duplicate-key-free and bounded in size/depth:
16 entries per feature/operation list, depth 24, strings 1000 characters, category
maps/boundaries 100 entries, bins/quantiles at most 100. Random Forest permits at
most 100 trees, Logistic Regression at most 1000 iterations and C <=100, explicit
tree depth at most 20, Ridge alpha <=10000. Default unlimited tree depth is safe
here because uploads are denied and source rows are bounded at 365 (and cannot grow
through the supported transformations). Existing backend validation still applies.
No arbitrary Python, shell, URL input or Python execution endpoint is enabled.

Rate counters survive controller restart. Capacity admission, public bridge-slot
reservation and creation allowances share a SQLite immediate transaction.
Training quota accounting is atomic and keyed by Project plus canonical request
UUID: replaying an accepted intent is not charged twice, while reusing its UUID
for another Project cannot bypass the budget. Rejected/new training intents may
consume an attempt. One existing execution coordinator permits one active Run per
runtime; global training concurrency is therefore bounded by runtime capacity.

No idle expiry was introduced: automated polling **never extends** the absolute
expiry. Expiration revokes access before cleanup. Failed startup, shutdown races
and restart reconciliation use the existing owned-stack cleanup/retry mechanism.
A stopped/abandoned session releases capacity only after Docker confirms removal.
If Docker is down, capacity deliberately stays reserved until cleanup succeeds;
freeing the slot while orphaned containers exist would be unsafe. Teardown uses the original Compose description and remains possible when the
public firewall is absent/invalid or an old Compose rejected the public overlay;
failed preflight must not strand a capacity slot merely because no stack exists. Do not delete the private
controller state after a failure.

## Network boundary and host prerequisites

Public mode requires a local Linux Docker engine, cgroup v2 with working CPU,
memory, swap and PID controllers, and Compose >=2.24.4 (`!override` support).
Provisioning checks Docker capabilities; readiness verifies effective limits,
workspace mount type/size, network memberships and labels, and the host policy.
Docker Desktop or a Cloud Shell host without these capabilities must fail closed.

The public Compose overlay removes the ingress network, workspace volume and
all inherited web host-port publications. Public requests and seeding connect to
the dynamically inspected, owned web IPv4 endpoint on port 8080 after composite
readiness; private sessions retain strict loopback publication. See
[ROUTING.md](ROUTING.md) for ownership, connection leases, IP reuse protection,
Linux staging acceptance, and rollback. No internal address is a visitor API field.
Each runtime has one internal bridge, shared only by its frontend/backend/Nginx.
No external DNS resolver is configured; Docker service DNS still resolves the
internal services. Internal networks alone are insufficient: containers may
otherwise access the host or cloud metadata endpoints.

An operator-installed owner-specific nftables `inet` table drops new host-bound
traffic from all reserved public bridges, drops traffic leaving them, and blocks
cross-runtime forwarding (IPv4 and IPv6). Same-bridge communication and established
replies to host-initiated proxy connections remain allowed. Drop rules count
packets. The controller checks the **actual ordered rules**, not a marker file,
before provisioning and while validating readiness/routing. It never installs,
flushes or modifies host firewall rules automatically. No unrelated rules change.

The Docker host and controller are trusted infrastructure. Containers are not an
acceptable sandbox for arbitrary visitor Python; that functionality stays denied.
Do not make the Docker socket, controller state, upstream MLflow/backend/frontend
ports, firewall control or operator credentials remotely accessible.

## Local / Google Cloud Shell acceptance

Use the existing prebuilt images and controller Python environment from README.
These steps neither rebuild nor pull product images and do not affect the manual
stack on port 8080. Stop the controller first so its exclusive registry lease is
available. Keep an existing state directory only if it belongs to this controller.

```bash
export MLS_CONTROLLER_STATE="$HOME/.mlstudio-controller"
export MLS_CONTROLLER_ORIGIN="https://8090-${WEB_HOST}" # or http://127.0.0.1:8090 locally
# Public mode stays OFF while preparing/checking the host.
unset MLS_CONTROLLER_PUBLIC
python -m deploy.controller.public_runtime --write-firewall "$HOME/mlstudio-firewall.json"
# Review the file. Syntax-check on the actual target kernel before installing:
sudo nft -c -j -f "$HOME/mlstudio-firewall.json"
sudo nft -j -f "$HOME/mlstudio-firewall.json"
# The controller needs read-only access to this specific table, e.g. a narrowly
# scoped sudoers command for: nft -j list table inet mls_public_<owner>.
# Never grant visitors sudo or a writable controller state directory.
export MLS_CONTROLLER_PUBLIC=1
python -m deploy.controller --port 8090
```

If `nft`, privileges, cgroup limits or Compose features are unavailable in Cloud
Shell, use a suitable isolated Linux Docker host; do not bypass the checks. Review
existing host firewall policy for conflicting chains that may deny required proxy
replies. Reboot clears nonpersistent nft rules: reinstall/revalidate before use.
Keep the original private command available by unsetting `MLS_CONTROLLER_PUBLIC`.
The HTTPS preview origin sets Secure cookies; direct loopback smoke tools supply
Host/Origin and cookie explicitly and do not replace browser cookie acceptance.

In another terminal with the same controller environment, run:

```bash
python -m deploy.controller.public_smoke --sessions 2 --train --security-probes
```

This is destructive only to its own newly created temporary sessions. It must
prove anonymous creation, readiness, owner/Project isolation, Code Run denial,
actual visual training, effective resource settings, hard workspace exhaustion,
internal communication, denied host/metadata/egress/cross-runtime access and final
owned resource removal. It is an opt-in operator diagnostic, never a visitor API.
Do not claim success from unit mocks or unreachable network destinations alone.
Inspect nft drop counters and positive controls in the measured report. The
smoke currently probes IPv4 sockets. The inet rules cover both families by design,
but live IPv6 isolation must additionally be verified on any IPv6-enabled target
before exposure; no live IPv6 acceptance result is available here.

Before external access also verify in a browser: anonymous launch, Secure cookie,
refresh ownership, Data/Explore/Prepare/Train/Evaluate/Runs/Code, useful rejection
of uploads/manual code, expiry despite background polling, missing/cross-origin
Origin denial, another cookie's ID returning 404, expired cookies returning 410,
and rate/capacity denial with Retry-After. Exercise controller kill/restart and
Docker outage/recovery; verify all owned containers, networks and volumes gone.
Repeat private-mode token acceptance with `python -m deploy.controller.smoke`.

## Local resource measurements (no invented benchmark results)

Use a quiet host with recorded CPU model/core count, RAM, free disk, OS/kernel,
Docker/Compose versions, image IDs and configured budgets. Use newly created
sessions for every run (delete/expiry does not reset the per-peer creation rate).
Keep the same small workload and model configuration across measurements.

```bash
free -h; df -h; docker info; docker compose version
# Idle baseline with controller but no active sessions:
ps -eo pid,comm,%cpu,rss --sort=-rss | head -20
# First one, then two independent runtimes training in parallel:
python -m deploy.controller.public_smoke --sessions 1 --train
# Wait for creation-window allowance before the next run (default 600 seconds).
python -m deploy.controller.public_smoke --sessions 2 --train
# In another terminal during training, record samples (Ctrl-C after completion):
docker stats --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}} {{.PIDs}} {{.BlockIO}}'
```

Record cold/warm readiness times, complete training/finalization duration, peak
container/host memory, CPU saturation, PIDs, filesystem consumption and teardown
time. Docker stats can exclude reclaimable cache; on cgroup v2 also record each
backend's `memory.current`, `memory.peak`, `memory.events`, `cpu.stat`, `pids.current`
and `pids.events` via its cgroup when available. Workspace tmpfs must count toward
memory. Keep both runs' real result/integrity state before cleanup. A snapshot
alone is not a peak measurement; sample throughout training. Run the quota test
separately from benchmark timing because it intentionally allocates tmpfs pages.

Estimated provisioned maxima (not measured consumption): one runtime has 1.75 CPU
and 2.625 GiB memory caps; two have 3.5 CPU and 5.25 GiB caps. Start with a dedicated
4-vCPU/8-GiB Linux host for capacity two, leaving room for Docker, controller and
OS, and validate under real load before deciding capacity. A smaller host should
start at capacity one. There is no promise of anonymous Internet-scale service.

## Configuration

Existing `MLS_CONTROLLER_STATE`, `ORIGIN`, `CAPACITY`, `TTL_SECONDS`, `REAP_SECONDS`
and `ACCESS_TOKEN` names retain their `MLS_CONTROLLER_` prefix and meanings.
Only `MLS_CONTROLLER_PUBLIC=1` enables anonymous provisioning; unset/default is
private. Public environment overrides use prefix `MLS_PUBLIC_`:

| Suffix | Default |
| --- | --- |
| CREATION_LIMIT / CREATION_WINDOW | 2 / 600 seconds |
| GLOBAL_CREATION_LIMIT | 6 per 60 seconds |
| REQUEST_LIMIT | 240 per peer/minute (global = this x capacity) |
| TRAINING_ATTEMPTS | 5 per session |
| BODY_BYTES | 65536 |
| WORKSPACE_BYTES | 268435456 |
| BACKEND_MEMORY / FRONTEND_MEMORY / PROXY_MEMORY | 2147483648 / 536870912 / 134217728 bytes |
| BACKEND_CPUS / FRONTEND_CPUS / PROXY_CPUS | 1 / 0.5 / 0.25 |
| PIDS | 128 per service |
| RUN_SECONDS | 90 |

Startup rejects invalid budgets. Workspace must be at least 64 MiB and at most a
quarter of backend memory; CPU 0.1?2 per service, PIDs 32?256, training 10?120 s,
request bodies at most 64 KiB. Source count, model/IR policy and maximum concurrent
upstream responses are deliberately small code constants rather than a quota
framework.

## Remaining public-launch gates and limitations

- Run real public-profile Docker/kernel security acceptance and browser checks;
  earlier private-profile acceptance does not cover it. No Docker is installed
  on the development host, so those results remain unverified.
- Terminate TLS at a trusted edge, forward the exact configured Host/Origin,
  disable shared caches and enforce header/connection/time limits there as well.
  The supplied launcher does not trust X-Forwarded-For: visitors behind an edge
  share that peer's allowance. This is conservative and spoof-resistant but limits
  throughput; changing client-IP trust requires a separately reviewed edge policy.
- IP limits are not identity: NAT users share allowances, distributed attackers
  can consume the global budget. Small capacity/global limits bound spend, not
  availability. An upstream denial-of-service boundary is still required before
  broad publicity. No CAPTCHA or accounts were introduced.
- Verify nft rule serialization and actual packet paths on the target kernel.
  A mismatch fails closed; never relax comparison merely to permit startup.
- Host root/Docker administrator compromise, kernel/container escape and hostile
  image contents are outside this profile. Use trusted, patched prebuilt images,
  host security updates and image/dependency scanning before exposure.
- Keep the controller registry private and monitor its disk growth. Terminated
  session port identities are deliberately retained to prevent stale in-flight
  requests reaching a later visitor; finite port space/ledger retention makes
  this suitable for a limited playground, not an indefinite high-volume service.
- Workspace data is deliberately memory-backed and lost on container stop/restart.
  Sessions are not durable user accounts. Never promise saved work after expiry.
- An operator who loses the registry or removes firewall rules must close the
  public entry point and reconcile owned resources, not silently free capacity.

## Local verification record

The development machine has no Docker CLI/engine. Automated tests use fake Docker
operations and actual controller ASGI/SQLite behavior, not a container substitute
for acceptance. A separate optional backend contract test migrates a fresh
**temporary** database and verifies the seeded Projects have their expected bounded row/column counts,
ready configuration and ready generated code through the actual API.
It skips when the backend development dependencies/package are unavailable.

Run from the repository root with the existing backend development environment:

```bash
PYTHONPATH=backend/src python -B -m pytest deploy/controller/tests -q
python -B -m unittest discover -s deploy/container/tests -p 'test_*.py'
python -m ruff check --no-cache --config backend/pyproject.toml deploy/controller
python -m ruff format --check --no-cache --config backend/pyproject.toml deploy/controller
git diff --check
```

On Windows set `$env:PYTHONPATH = (Resolve-Path backend/src).Path` and use
`backend/.venv/Scripts/python.exe`. Tests use fresh temporary roots; if an existing
system pytest temp directory is inaccessible, supply a new unique `--basetemp`
under the operating system temporary directory. Do not point tests at real state.
Final results for this change: **176 controller tests passed**, **9 existing
container packaging tests passed**, Ruff lint/format and whitespace checks passed.
One upstream Starlette TestClient/httpx deprecation warning remains; no dependency
changes were made. No full ML suite, model execution or Docker acceptance was
claimed from these checks. Public-smoke training executes real models only when
explicitly run on the target Docker host.

The daily-demand seed change is host-controller code. Update the reviewed
controller checkout and restart the controller through the normal maintenance
workflow; only newly created sessions receive the revised demo. Existing sessions
retain their dataset artifacts. No backend image rebuild is required:
`deploy/container/backend.Dockerfile` copies backend sources and container
entrypoints, not `deploy/controller/seed.py`. No frontend/proxy image rebuild or
trusted privileged bundle update is needed for this seed-only change. Verify a
fresh regression Project's datetime source, extracted features and training on
Linux before release. No EC2 host was edited during implementation.
