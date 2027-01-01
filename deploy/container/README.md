# ML Studio container runtime

This milestone packages the existing product, not a separate demo or a gateway.
Run from the repository root using Docker Desktop in **Linux containers** mode,
Docker Engine with Compose v2.20+, or a compatible Docker context. No AWS resources
are created. Container/browser acceptance is to be performed locally by the maintainer;
these instructions are not a claim that Docker validation has already passed.

## Architecture and reused mechanisms

One Compose project is one instance: the real FastAPI backend, the real standalone
Next.js frontend, and an unprivileged Nginx same-origin proxy. The container runtime
supplies init/signal forwarding, resource limits and lifecycle management. A single
container would need another supervisor or changes to the source CLI's fixed
ports/installation records. Keeping independent services avoids both.

The backend keeps the existing source-installed layout as immutable image content.
It reuses cli/bridge.py for schema checks, migrations and existing backup behavior,
and execs the existing Uvicorn app factory. This intentionally uses an editable
installation against read-only image source: the separate CLI integration branch
owns non-editable source-free wheel/resource packaging. No CLI files are modified.

The frontend opts into MLSTUDIO_STANDALONE_BUILD=1 using the same configuration
already present on the CLI integration branch. Normal builds remain unchanged.
Next's standalone server, static files and locally prepared Monaco assets are copied
into the runtime image. No npm, pip or build command runs at instance startup.

The browser uses /api/v1 on the same origin; Nginx routes it to the private backend.
The API prefix and internal ports are fixed at /api/v1, 8000 and 3000 inside each
private network. The externally published address/port is configurable, without
rebuilding the frontend. Neither application server is reimplemented or merged.

## Build and launch

```powershell
docker compose -f deploy/container/compose.yaml config
docker compose -p mls-a -f deploy/container/compose.yaml build
docker compose -p mls-a -f deploy/container/compose.yaml up -d --wait --wait-timeout 240
```

Open http://127.0.0.1:8080. The default binding is loopback, not public internet.
Backend/frontend healthchecks probe the real applications. GET /ready on the proxy
requires both a successful frontend response and the existing backend database/schema
health response. The proxy starts after both application healthchecks pass.

```powershell
Invoke-RestMethod http://127.0.0.1:8080/ready
Invoke-RestMethod http://127.0.0.1:8080/api/v1/health
docker compose -p mls-a -f deploy/container/compose.yaml logs --tail 100
docker compose -p mls-a -f deploy/container/compose.yaml exec -T web nginx -t
```

The three local image names are shared between projects; data and networks are not.
Base images follow Python 3.14 and Node 24 patch tags and the unprivileged Nginx stable
tag. Python/Node bases can be overridden with PYTHON_IMAGE/NODE_IMAGE build arguments.
Builds install the existing manifests and npm lockfile; backend dependencies are not
fully hash-locked in this branch. Pin reviewed image digests and Linux dependency
versions, scan them and run compatibility gates before public release. No security
or fully reproducible build claim is made merely by providing these Dockerfiles.

## Two independent instances

After building once, start another instance on a different host port:

```powershell
$env:MLSTUDIO_HTTP_PORT = "8081"
docker compose -p mls-b -f deploy/container/compose.yaml up -d --wait --wait-timeout 240
Remove-Item Env:MLSTUDIO_HTTP_PORT
```

Open http://127.0.0.1:8081. Do not use the same Compose project name for independent
instances. Compose creates separate mls-a_workspace and mls-b_workspace volumes and
project-scoped private application networks. There are no fixed container names,
external shared volumes or shared host data mounts.

MLSTUDIO_HOME defaults to /data/workspace, with its SQLite file derived from that
location. The whole /data volume also retains existing migration backups. The backend
refuses an external database URL and holds the existing .mls-runtime.lock for its
lifetime, so accidentally sharing a live workspace fails instead of silently sharing
state. To choose another in-container workspace, override MLSTUDIO_HOME in an explicit
Compose override and keep it within the writable /data mount. Never mount real local
community workspaces into this deployment unit.

MLSTUDIO_BIND_ADDRESS and MLSTUDIO_HTTP_PORT control the published listener.
MLSTUDIO_RUN_TIMEOUT_SECONDS defaults to 120 in this Compose deployment; source/local
application defaults are unchanged. Each backend has a 2 GiB memory limit and one CPU;
frontend/proxy have separate smaller bounds. Writable /tmp and Next data caches are
bounded tmpfs mounts. All services are non-root, have read-only roots, dropped
capabilities and no-new-privileges. The internal application network is not public.
These are operational guardrails, not proof of hostile-code containment or complete
network isolation. Allow adequate Docker Desktop VM memory for two application groups.

## Manual acceptance checklist

Use synthetic/example data only:

1. Confirm both /ready URLs return actual backend readiness.
2. In A, create a Project, upload an example CSV, configure semantics and target,
   inspect Studio, save preparation, select a model and execute a real visual Run.
3. Confirm Train reaches SUCCEEDED, tracking reaches SYNCHRONIZED, Evaluate shows
   frozen results, and Show Code displays the generated/historical Python.
4. In B, confirm A's Project is absent. Request A's Project ID through B's API and
   expect 404. Create a different Project/Dataset/Run in B; verify independent
   lists, source previews and experiment histories in both instances.
5. Verify manual Code Runs are denied. The backend startup wrapper forces the flag
   false even when an operator supplies true; Nginx also denies Code Run routes.
   Edited-code UI is not redesigned here; those controls may report unavailability.
6. Stop A, including during an active visual Run, and confirm all its containers
   terminate while B stays healthy. Start A again and check its Project/Run evidence.
7. Stop B and confirm no application containers from either project remain running.

```powershell
docker compose -p mls-a -f deploy/container/compose.yaml down --timeout 60
docker compose -p mls-b -f deploy/container/compose.yaml down --timeout 60
```

Normal down preserves named volumes and workspace history. Only when you intentionally
want to erase a disposable instance, use down --volumes for that exact project.
Do not purge volumes or real data to work around migration/recovery failures.
The existing application performs workload shutdown/finalization; Docker's stop
budget provides an outer termination bound, not a promise against every native hang.

## Lightweight checks and resource measurements

```powershell
python -B -m unittest discover -s deploy/container/tests -p "test_*.py"
```

These host tests cover configuration, workspace-derived database paths, argument
construction and manual-execution denial. They do not demonstrate Docker networking,
volume permissions, healthchecks, browser functionality or graceful container shutdown.

After building, time up --wait separately from build time. Record idle docker stats
before training and sample it while a representative Run executes:

```powershell
docker stats --no-stream
docker compose -p mls-a -f deploy/container/compose.yaml exec -T backend cat /sys/fs/cgroup/memory.peak
```

memory.peak is the cgroup-v2 lifetime peak, including startup/API/subprocess memory;
it is not automatically a training-only measurement. No startup/RSS/training memory
measurements were taken while writing these files.

## Before public exposure / next gateway milestone

An instance URL still exposes that instance's entire trusted workspace to whoever
can reach it. Storage separation between instances is not visitor authentication.
This milestone has no anonymous session routing, admission service or expiration.
Do not change the listener to a public address and treat it as a secure public demo.

The next thin gateway can provide POST /sessions, GET /sessions/current and
DELETE /sessions/current. A server-issued HttpOnly/Secure cookie should select a
server-owned instance registry entry; proxy the instance root and /api/v1 together
so the existing application keeps root-relative routes. Never accept arbitrary
client-selected upstream addresses, Docker arguments or filesystem paths.

Required before public access: TLS, session-bound routing/authorization, CSRF and
rate controls, global/per-session admission, upload/shape/model/storage quotas,
expiration and verified full cleanup, egress/cross-instance/metadata restrictions,
controlled Docker lifecycle privileges, dependency review and Linux security/load
acceptance. No Docker socket may be exposed to an application instance. Keep manual
Python disabled: ordinary containers alone are not a sandbox for arbitrary code.
There is no public MLflow service, new ML engine, account system or AWS integration.
