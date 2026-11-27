# Private ML Studio Runtime Controller

This host API orchestrates the existing deploy/container/compose.yaml and its three
prebuilt local images. It does not build/pull images, replace Nginx, implement ML,
change the core application or modify CLI distribution. Existing manual stacks,
including your stack on port 8080, are not adopted, stopped or deleted.

## Runtime contract

- One uniquely named Compose project, private network set and temporary workspace
  volume per session. Names include a persisted controller owner and random UUID.
- Docker Compose runs with --no-build --pull never and an empty env file. Only
  approved host environment keys are inherited; controller credentials and ambient
  Compose/Docker-context overrides are not passed to instances.
- A private operator token gates session creation. A separate random HttpOnly,
  SameSite=Strict cookie authorizes each visitor's status, termination and product
  traffic. Only the cookie hash is persisted. HTTPS origins produce Secure cookies.
- Every product request is proxied to the recorded loopback endpoint after checking
  the exact Docker container ID, project/service labels, health and port binding.
  The existing Nginx /ready healthcheck still establishes both application servers.
- Controller cookies/Authorization and forwarded headers are stripped before
  forwarding. Upstream Set-Cookie is not relayed; the current product needs no server
  cookies. Streams remain bounded-memory; request bodies are capped at 51 MiB.
- Default capacity is two stacks, including starting/stopping/cleanup-failed stacks.
  Default lifetime is 1800 seconds, absolute from creation, not an idle timeout.
- Expiration revokes access immediately. A background sweep terminates the exact
  recorded project and removes its containers, networks and volumes. Failed cleanup
  holds its capacity slot and is retried. No global Docker prune is used.
- Starts and teardown for one session cannot overlap. Startup has a bounded Compose
  readiness wait; expiry during startup can take up to the in-flight startup deadline
  plus teardown time to finish deleting resources. No expired stack is published ready.
- Controller restart conservatively terminates all recorded nonterminal sessions,
  including partially created stacks. It does not silently resume or duplicate them.
  Graceful controller shutdown also tears down its sessions. Retain its state directory
  after a crash or Docker failure so the next start can finish cleanup.

The trusted controller process has Docker-host privileges. Application containers
never receive the Docker socket. Use a Linux host and local Unix Docker socket;
remote Docker contexts are intentionally unsupported because their loopback ports
would be on a different machine. Core manual Python execution remains disabled by
its existing container entrypoint and Nginx restriction; neither is changed here.

## Google Cloud Shell: use your existing images

From the application repository root, verify the images are already on this local
Docker engine. Do not run build or pull as part of controller setup:

```bash
docker --host unix:///var/run/docker.sock image inspect \
  mlstudio-container-backend:local mlstudio-container-frontend:local \
  mlstudio-container-proxy:local >/dev/null

python3 -m venv "$HOME/.venvs/mlstudio-controller"
source "$HOME/.venvs/mlstudio-controller/bin/activate"
python -m pip install -r deploy/controller/requirements.txt
```

Only the controller needs host Python (3.11+), FastAPI, Uvicorn and HTTPX. Product
Python/Node and ML dependencies remain in the already-built images. No Docker SDK,
Redis, database server, new controller image or separate gateway service is needed.

For browser testing through Cloud Shell's Web Preview:

```bash
export MLS_CONTROLLER_ORIGIN="https://8090-${WEB_HOST}"
export MLS_CONTROLLER_STATE="$HOME/.mlstudio-controller"
export MLS_CONTROLLER_CAPACITY=2
export MLS_CONTROLLER_TTL_SECONDS=1800
python -m uvicorn deploy.controller.app:create_app --factory \
  --host 127.0.0.1 --port 8090 --workers 1 --no-proxy-headers \
  --no-access-log --timeout-graceful-shutdown 120
```

Open Web Preview on port **8090**, in a new browser window/tab. Verify the origin
exactly matches MLS_CONTROLLER_ORIGIN, with no path or trailing slash. Google
[documents this preview URL format and account-restricted HTTPS proxy](https://docs.cloud.google.com/shell/docs/using-web-preview).
The controller validates Host and unsafe-request Origin against that explicit origin;
it does not trust arbitrary forwarded-host/proto headers. Do not disable those checks
if preview configuration is wrong.

In a second terminal, obtain the private creation token:

```bash
cat "$HOME/.mlstudio-controller/access-token"
```

Enter it on the launcher page. The token is not stored by browser JavaScript; a
separate session cookie is issued. The page polls readiness and opens the actual
ML Studio workspace. Return to /__controller for status/open/stop controls. A separate
browser profile/incognito context can create another session; tabs in one profile
share one session cookie. Sessions are anonymous capabilities, not login accounts.

For terminal-only testing, omit MLS_CONTROLLER_ORIGIN to use the private default
http://127.0.0.1:8090. All mutating REST requests must include the exact Origin header,
even curl requests. Do not use --reload or multiple Uvicorn workers: a state-directory
lease enforces one lifecycle controller. Existing product servers on 8080 are untouched.

## API

| Method/path | Authorization | Behavior |
| --- | --- | --- |
| GET /__controller | None, validated Host | Private launcher/status utility |
| GET /__controller/health | None, validated Host | Controller liveness only |
| POST /__controller/sessions | Bearer operator token + Origin | Reserve capacity; return 202 and owner cookie |
| GET /__controller/session | Owner cookie | Current session and fresh readiness |
| GET /__controller/sessions/{id} | Matching owner cookie | Same, with explicit identity |
| DELETE either session path | Matching owner cookie + Origin | Revoke routing; schedule teardown; return 202 |
| / and existing product paths | Owner cookie; Origin on mutations | Forward to that runtime's existing proxy |

POST accepts no runtime configuration (empty body or {}). Clients cannot choose
images, volumes, commands, ports, upstream URLs or Compose files. Session responses
contain id, status, reason, expires_at and root URL, not ports or Docker credentials.
States: starting, ready, stopping, terminated. Unknown/foreign session IDs return 404;
capacity returns 429; expired/unavailable product sessions return 410/503. Terminal
registry tombstones are retained for private diagnostics; they contain no Project,
Dataset or Run data. Ports are not reassigned within a registry, avoiding stale
connections reaching a later visitor. A very long-lived deployment must plan safe
ledger retirement after draining; public metadata-retention policy remains a release decision.

## Configuration

| Variable | Default |
| --- | --- |
| MLS_CONTROLLER_ORIGIN | http://127.0.0.1:8090 |
| MLS_CONTROLLER_STATE | ~/.mlstudio-controller, outside the checkout |
| MLS_CONTROLLER_CAPACITY | 2 (maximum 8) |
| MLS_CONTROLLER_TTL_SECONDS | 1800 (maximum 86400) |
| MLS_CONTROLLER_REAP_SECONDS | 5 |
| MLS_CONTROLLER_ACCESS_TOKEN | Generated private access-token file; optional explicit secret >=32 characters |
| MLS_CONTROLLER_DOCKER_SOCKET | /var/run/docker.sock (absolute local Unix socket) |

A changed listener port also needs a matching origin. Non-loopback origins require
HTTPS; binding stays an explicit Uvicorn operator choice. Keep the listener private.
The state directory must be mode 700 on Linux. Do not delete it to free capacity:
that loses cleanup ownership. The controller never loads Docker state into a visitor
workspace. Never share the state directory between live controllers.

## Real local acceptance (opt-in; no image rebuild)

With the controller running and two free slots, activate the host controller venv in
another terminal, retain the same MLS_CONTROLLER_ORIGIN/STATE settings, then run:

```bash
python -m deploy.controller.smoke
```

This diagnostic connects directly over loopback, with the configured preview Host
and Origin. It deliberately sends its owned cookie on that trusted loopback connection
rather than pretending an HTTP cookie jar validates HTTPS browser-cookie behavior.
It creates two actual stacks, waits for readiness, creates a synthetic Project in A,
checks B cannot see it or inspect A's session, checks Code Run denial, and terminates
both owned sessions. The controller only reports terminated after Docker confirms
no project containers, networks or volumes remain. Existing non-controller stacks
are never removed. The smoke command has not been run on a Docker host in this coding
session; its real acceptance results must be recorded after you run it.

Also verify in two browser profiles: upload different synthetic CSVs, inspect/prepare,
train, Evaluate and inspect Runs/Show Code. Confirm Project/Dataset/experiment histories
stay independent and Code Runs stay unavailable. Stop one session during training;
check the other remains usable. For automatic-expiry acceptance, start the controller
with a short TTL, do not send DELETE, and verify routing revocation and removal of
all three resource kinds. Do not delete volumes or registry rows to fake success.

Host regression checks (do not require Docker):

```bash
python -m pip install -r deploy/controller/requirements-dev.txt
python -m pytest deploy/controller/tests -q
python -m unittest discover -s deploy/container/tests -p 'test_*.py'
python -m ruff check --config backend/pyproject.toml deploy/controller
python -m ruff format --check --config backend/pyproject.toml deploy/controller
```

These use fake Docker operations and real HTTP ASGI/controller state. They test two
valid owners, private creation, Host/Origin/CSRF rejection, atomic capacity, hashed
ownership, streaming body bounds, endpoint identity, no-build/no-pull argv, scoped
cleanup, deletion failure, startup/termination races, monitoring and expiry/restart.
They are not a substitute for real Docker, Linux signal, volume-deletion or browser
acceptance. There are no measured resource/capacity claims for this new controller.

## Public exposure gates (not implemented or certified here)

- Keep the private creation secret private. Anonymous public admission still needs
  abuse/rate/connection controls and a reviewed admission policy; a shared key is
  not a public account system. Add TLS and tested security headers/CSP at ingress.
- Prove only the authorized gateway can reach runtime endpoints. Loopback is a
  trusted-host boundary, not protection from other host users or the Cloud Shell
  account owner, who can access Docker and preview other local ports directly.
- Validate egress, cloud metadata and cross-session restrictions. Existing Compose
  networks/resource limits are not a hostile-code sandbox or complete firewall.
- Add/test dataset shape, preprocessing/model cost, artifact/storage and global
  training budgets. Session capacity is not a training scheduler or disk quota.
- Test floods, slow clients, streaming cancellation, memory/disk exhaustion, Docker
  failure, SIGKILL/restart and expiry under actual load. Keep headroom for the host.
- Review/pin/scan the existing images and dependencies. Do not treat hash checking,
  Docker labels or successful local operation as publisher authentication.
- Approve data/log/tombstone retention, operator access and backup policy. Registry
  cleanup cannot erase external snapshots/log aggregation. Session expiry deletes
  the live temporary workspace; it is not a cryptographic secure-erase promise.

No AWS resources, website changes, image rewrites, core API/schema/ML changes or CLI
integration changes accompany this controller.
