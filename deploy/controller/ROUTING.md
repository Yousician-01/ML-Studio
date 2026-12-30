# Public internal-container routing fix

Branch: `fix/public-runtime-container-routing`, based on fetched
`feature/public-playground` commit `1d92fb77186ae03a88368b562a289e6c3401fca8`.
The working tree was clean before creating the branch. No commits, pushes, image
builds, host changes or AWS deployment were performed for this fix.

## Confirmed defect and repair

The supplied EC2 investigation establishes that Docker Engine 29.10.1 / Compose
5.8.1 accepted a loopback publication request on an internal-only network but
reported `NetworkSettings.Ports["8080/tcp"] = null`; loopback connections failed.
The healthy Nginx container was reachable directly from the host. That example
address is not configuration and is never hardcoded into runtime routing.

Public web ports now use `ports: !override []`. The base Compose description is
unchanged. See the official [Compose merge rules](https://docs.docker.com/reference/compose-file/merge/).
Before `up`, the controller inspects actual `compose config --format json` output:
exactly three expected services, one internal application network, no host ports.
It additionally verifies effective Docker port bindings after startup; null/empty
port publications are expected, never used as a routing destination.

`ComposeRuntime.resolve(row)` supplies a frozen `RuntimeEndpoint`. Public
resolution rechecks firewall/resource requirements and Docker inspection:

- Exactly the three full container IDs and their expected project/service labels;
  the web ID must match the immutable ID recorded for this session.
- Running/healthy services, one common internal bridge and the expected application
  network name/ID, Compose network label, owner and slot-derived bridge name.
- Exactly those container IDs in the network's membership map. Each assigned IPv4
  address, prefix and endpoint ID must match both container and network inspection.
- Exactly one IPv4 subnet, address inside it, unique within the stack, excluding
  gateway/network/broadcast, loopback, link-local, multicast and unspecified values.
- Existing CPU/memory/PID/tmpfs/read-only/DNS/log limits; no effective host ports.
- A direct HTTP200 from fixed port8080 `/ready`, with a three-second HTTP timeout,
  no environment proxy and no redirects. This retains Nginx's frontend+backend
  composite readiness. Docker inspections/firewall commands remain bounded too.

Private resolution retains the original exact `127.0.0.1:<recorded-port>` binding,
container/project/service identity and Docker health checks. Private publication
and the base Compose topology are unchanged.

Seeding and the workspace proxy use this same resolver. Seeding revalidates the
endpoint before every API operation and rejects an identity change. Browser
requests cannot provide any destination. Docker/HTTP inspection runs in worker
threads; FastAPI's event loop remains available. Cookies/Authorization/forwarded
headers remain stripped upstream, responses are not shared across visitors, and
redirects to the internal upstream are rewritten to the configured public origin.
Raw rows still live only in the managed source/explicit preview.

## Lifetime and IP reuse

The manager records an immutable per-session baseline (container incarnation,
network ID, Docker endpoint ID and URL) after startup. This is an identity check,
not a destination cache: every use still resolves Docker again. A changed baseline
revokes the session. Status polling and background checks also use that check.

A per-session reference-counted lease covers Docker resolution and each proxy
connection/stream. Status is revoked before cleanup. Cleanup and capacity release
wait for leases to finish, so the controller cannot remove a network/address and
assign it to another visitor while an old request may still connect or read.
A canceled async inspection keeps its worker lease until the worker really ends.

A watchdog observes expiry/termination while waiting for headers or streaming.
It cancels pending I/O and closes request-local sockets before releasing the lease.
It also bounds a slow browser blocked sending downstream. Already-started responses
may end abruptly on revocation; no retry/reconnect to another runtime is attempted.
New requests for a revoked old ID fail even if a later runtime uses the same IP.

No application schema or controller database migration is introduced. On controller
restart, existing nonterminal sessions are still revoked and cleaned up, rather
than resumed using stale in-memory bindings. Cleanup failure keeps capacity/slot
reserved for retries. A host administrator/Docker daemon can bypass these lifecycle
rules: Docker/root access remains trusted. Do not externally disconnect/reassign
networks or restart individual containers under active controller sessions. Such
changes are rejected on subsequent validation; this is not a sandbox against a
host administrator racing Docker inspection and TCP connection establishment.

## Automated checks

Run from the repository root, using the existing backend development environment:

```bash
PYTHONPATH=backend/src python -B -m pytest deploy/controller/tests deploy/aws/tests -q
python -B -m unittest discover -s deploy/container/tests -p 'test_*.py'
python -m ruff check --no-cache --config backend/pyproject.toml deploy/controller deploy/aws
python -m ruff format --check --no-cache --config backend/pyproject.toml deploy/controller deploy/aws
git diff --check
```

On Windows, use `backend/.venv/Scripts/python.exe`, set
`$env:PYTHONPATH = (Resolve-Path backend/src).Path`, and supply a fresh temporary
`--basetemp` if the system pytest directory is inaccessible. No real workspace
or controller state is used. Unit fixtures model the null-publication condition,
Docker/network identity failures, readiness failures/timeouts, IP reuse,
incarnation changes, cancellation, stream expiry, endpoint privacy and seeding.
The optional seed contract test uses the actual backend in a temporary migrated DB.
Final local results: **264 AWS/controller tests passed**, **9 container packaging
tests passed**, Ruff lint/format and whitespace checks passed. One existing
Starlette TestClient/httpx deprecation warning remains.

Repository CI is `.github/workflows/ci.yml` (frontend/backend gates) and
`.github/workflows/cli.yml` (CLI platform tests/artifacts). Neither currently runs
the deployment-specific tests above. This fix changes only deployment Python,
override/test files and deployment documentation; product frontend/backend/CLI
implementations and workflows are unchanged. Their full unrelated build/training
suites were not rerun. Deployment tests, Ruff and whitespace checks are the relevant
local gates; passing unit tests does not establish Docker integration acceptance.

## Linux staging acceptance (required; not executed locally)

Use a disposable Linux Docker host with the existing trusted images and controller
environment. Use two free slots, matching public settings and a valid installed
owner firewall. Do not install a separate firewall deployment permission fix as
part of this PR. If permission acceptance is blocked, report it independently.

1. With the controller stopped, render the *effective* Compose file using the
   operator's owner/slot/limit values. One way to use exactly controller interpolation:

   ```bash
   python - <<'PY'
   from deploy.controller.state import Settings, Store
   from deploy.controller.runtime import ComposeRuntime
   settings = Settings.from_environment()
   assert settings.public
   store = Store(settings)
   try:
       runner = ComposeRuntime(store.owner, settings)
       row = {"id": "0"*32, "project": "mlsrt-"+store.owner+"-"+"0"*32,
              "public": 1, "slot": 0, "port": 1}
       runner._check_public_config(row)
       print(runner.compose(row, "config", "--format", "json"))
   finally:
       store.close()
   PY
   ```

   Confirm all service ports absent/empty, exactly one internal application
   network, and unchanged resource/DNS/tmpfs restrictions. This renders only; it
   neither creates a stack nor changes firewall rules.
2. Start the existing controller on loopback and run:

   ```bash
   python -m deploy.controller.public_smoke --sessions 2 --train --security-probes
   ```

   The smoke records full web/network IDs and proves the shared resolver reaches
   `/ready`, the effective merged config has no publication, both synthetic
   workspaces and real training work, owner/Project isolation holds, manual Code
   Runs/uploads are denied, quota ENOSPC and existing host/metadata/Internet/
   cross-runtime network probes pass, and all owned resources disappear afterward.
   Internal IPs are operator-only diagnostics, not public API fields. Docker port
   mappings should be null/absent, never a health prerequisite in public mode.
3. In a browser, use two separate cookie jars. Verify Data/Explore/Prepare/Train/
   Evaluate/Runs/Code, source previews, generated code and refresh ownership.
   Inspect Location/error/status responses for internal address leakage.
4. Expire/terminate A during slow headers, download and deliberately stalled browser
   reads; retain B. Confirm A's connections end and only then its network is removed;
   A's cookie cannot access B. Create replacement sessions until Docker naturally
   reuses addresses and repeat the old-cookie/deep-link checks. Do not force new
   addresses or use a fixed container IP.
5. On staging only, restart/replace an owned web container or disconnect/reconnect
   its endpoint under supervision. Verify its old session is revoked; no old request
   reconnects to a replacement. Restart the controller during startup/streaming and
   confirm stale stacks are reconciled. Test failed readiness/seed/cleanup.
6. Repeat the original private smoke with public mode disabled. Verify strict
   loopback publication still works. Check Lambda health/status and idle shutdown
   through the existing acceptance procedures without changing AWS configuration.

The development machine has no Docker engine/CLI; actual Compose rendering,
Linux packet paths, socket behavior across Docker replacement and the full smoke
remain unverified. Full IDs/StartAt/RestartCount/IPAM/Containers fields are checked
against mocked Engine inspection shapes; validate serialization on the reported
Docker29/Compose5 host. IPv4 direct host routing assumes a native local Linux
Docker bridge; remote daemons and Docker Desktop are not supported by this adapter.
The firewall's established-reply rule is expected to allow host-initiated direct
requests exactly as it allowed the confirmed EC2 `/ready` probe. Validate it live.

## Deployment and rollback (operator actions only)

After review and approval, with a clean deployment checkout and fixed-version
rollback reference recorded:

1. Schedule a maintenance window. Stop the idle timer temporarily if supervised
   acceptance needs it; drain/terminate sessions, then stop the controller service.
   Preserve its private state/owner/token and existing images/firewall config.
2. Update only the reviewed deployment files through your normal release process;
   keep root ownership and the existing service user's read permissions. Do not
   rerun host setup or modify sudoers/firewall installation permissions for this fix.
3. Restart the controller and run the Linux acceptance above before reopening the
   public entry point. No product image rebuild, Lambda update, database migration,
   security group or website change is required. Restore the idle timer afterward.
4. If acceptance fails, close anonymous entry, stop the controller and allow owned
   cleanup to complete, restore the recorded code revision, and restart in private
   mode. The old revision still has the confirmed public routing defect: rollback
   does not make public mode usable. Leave public mode off until resolved. Retain
   registry/EBS/images; never prune unrelated stacks or delete state to free slots.

## Suggested commit

`fix(controller): route public runtimes through verified internal endpoints`

## Suggested PR description

Public runtimes now connect directly to their verified Nginx container on the
single internal bridge, fixing healthy Docker29 stacks that do not publish an
internal-only loopback port. Private runtimes retain exact loopback publication.
Public Compose explicitly removes host ports and validates the effective merge.

The shared Docker resolver enforces container/network/subnet ownership, existing
firewall/resource limits and bounded composite readiness. Proxy and synthetic
seeding share it. Session leases, incarnation checks and revocation-aware socket
cleanup prevent managed teardown/IP reuse from routing old requests to a new
visitor. Adds focused routing/lifecycle regressions and Linux smoke evidence.

Local tests/lint/format/whitespace results are reported with the change. Real
Docker29/Compose5 staging acceptance remains required; nothing was deployed.
