# Public session recycling

Public sessions retain their absolute 1800-second deadline. Readiness initializes
last_seen_at. Only the owner-cookie, same-Origin POST /__controller/session/heartbeat
renews presence. Updates are coalesced over five seconds. GET /__controller/presence
describes public mode without creating a session. The root frontend component
probes once, then sends heartbeats every30 seconds only in public mode, retrying on
focus, visibility and online events. Private launcher polling retains its original
behavior. Multiple tabs share ownership; closing one tab does not delete a session.
A browser suspended longer than180 seconds can lose its session. On return after
revocation an alert links to /__controller. Refreshes do not change absolute expiry.

Abandonment checks run through lifecycle workers. Admission is paused briefly while
execution capacity is queried through the verified internal endpoint. Routing leases
prevent revocation during an admitted request. An already running model receives
at most public_run_seconds+30 seconds of additional abandonment protection. Both
busy and unavailable capacity responses are bounded by that deadline. Explicit
termination and absolute expiry take precedence. Cleanup holds the slot until
Docker confirms removal and upstream connections close. Restart reconciliation
continues to revoke and remove previous nonterminal sessions.

SQLite upgrade adds nullable last_seen_at using the existing additive registry
upgrade. Existing rows, owner identity, rate counters and artifacts are retained.
Ready transitions initialize presence. No product database migration is needed.

Idle time accrues concurrently with boot and launch holds. Shutdown requires the
idle90-second grace and both protections to have elapsed, with no sessions/jobs/
routing leases. Allocation consumes its reservation and clears stale idle state.
The existing atomic drain/admission gate remains authoritative. A successfully
allocated session marks its launch hold consumed. Once that session is fully
removed, one new hold can protect the next visitor even within the900-second
cooldown. Repeated starts without successful session allocation cannot extend a
hold. Global attempt, success and request budgets persist unchanged.

## Separate deployment changes

The examples recommend capacity1, lifetime1800, reap5, idle90, boot300, launchhold120,
reservation cooldown900 and Lambda startup cooldown300. Idle shutdown remains off
by default. Apply reviewed configuration on the host separately. No live host or
AWS resource was changed. This branch does not alter root-owned firewall or idle
monitor installation permissions.

Trusted client handoff is opt-in with MLS_CONTROLLER_PROXY_SECRET, at least32 random
characters. Caddy must receive the same secret in its service environment and
needs restart/reload after configuration. It overwrites X-MLStudio-Client from
its actual remote peer and X-MLStudio-Proxy-Secret from that environment. The
controller requires loopback transport plus the secret and validates the address.
Direct callers lacking the secret cannot select an admission identity. Authenticated
loopback infrastructure requests retain their private token path. No general
forwarded-header trust is enabled; proxy identity headers are stripped upstream.
Do not commit the secret or place it in browser/frontend build configuration.
Do not enable controller trust before configuring Caddy. A CDN would require a
separately verified client-address trust boundary. NAT peers still share an IP.

Creation attempts have independent per-peer10/min and global30/min limits.
Successful allocations retain per-identity2/600s and global6/min budgets.
Full capacity charges attempt limits, not successful allocation budgets. Global
request and creation limits remain independent. Different verified clients have
independent success allowances. Same-IP clients can share their allowance.

Rebuild the frontend Docker image once for the root presence component. Existing
backend/proxy application images need no product changes. Validate actual Caddy
identity forwarding, two cookie jars/multiple tabs, background throttling, network
loss, real training during abandonment, cleanup/re-admission, expiry and real EC2
idle stop/start on Linux. Windows unit tests do not establish this acceptance.

## Operator configuration handoff

Keep deployment example changes separate when reviewing/staging application code.
On the host, set MLS_CONTROLLER_CAPACITY=1, MLS_CONTROLLER_TTL_SECONDS=1800,
MLS_CONTROLLER_REAP_SECONDS=5, MLS_HOST_IDLE_SECONDS=90,
MLS_HOST_BOOT_GRACE_SECONDS=300, MLS_HOST_LAUNCH_HOLD_SECONDS=120 and
MLS_HOST_RESERVATION_COOLDOWN_SECONDS=900. Set the Lambda environment
MLS_AWS_START_COOLDOWN_SECONDS=300 separately. Automatic shutdown stays disabled
until the operator explicitly enables MLS_HOST_IDLE_ENABLED=1 after acceptance.

For Caddy, create a private root-owned mode0600 /etc/mlstudio/caddy.env containing
only MLS_CONTROLLER_PROXY_SECRET=<random secret>. Add an operator-reviewed Caddy
systemd drop-in with [Service] and EnvironmentFile=/etc/mlstudio/caddy.env. Put the
same secret in /etc/mlstudio/controller.env. Restart Caddy to load its environment
and apply the reviewed Caddyfile, then restart the controller with trust enabled.
Verify forged identity headers are overwritten at the edge and that direct requests
without the secret fail. Administrative loopback monitor calls continue using the
infrastructure token. This does not change firewall/idle installation ownership.

Verification completed locally:273 controller/AWS tests,98 frontend tests and9
existing container packaging tests passed. Ruff lint/format, frontend typecheck,
ESLint and production build passed. Existing Starlette TestClient and Node module
type warnings remain. New text files were checked for whitespace, BOM and EOF.
No Docker engine, live Caddy, AWS stop/start or real training-abandonment acceptance
was executed on this development machine. Those target-host checks remain required.

Suggested commit: feat(controller): recycle abandoned public playground sessions
