# On-demand single-EC2 playground

This adds deployment files around the existing application, images and Runtime
Controller. It creates no AWS resources automatically. Use one EBS-backed Ubuntu
24.04 amd64 EC2 instance, existing image builds, Caddy for HTTPS, one Lambda and
one API Gateway HTTP API. No database/service tier, NAT gateway or load balancer.
Anonymous access and idle shutdown default off until configuration and acceptance.

## 1. Create the host manually

1. Choose your AWS Region and create one Ubuntu 24.04 **x86_64** EC2 instance with
   cgroup v2, encrypted 40-GiB gp3 root EBS, termination protection and IMDSv2
   required/hop-limit one. Do not use instance-store root, hibernation or Spot for
   this initial deployment. No host IAM role or AWS keys are required.
2. Start with capacity **one** and a 2-vCPU/8-GiB host, then measure. Two runtimes
   need the previously documented 4-vCPU/8-GiB budget and live load acceptance.
   If choosing burstable instances, review CPU credit mode/cost; do not assume
   unlimited credits are free. Choose the exact type using current regional prices.
3. Use a public subnet/Internet gateway (e.g. the default VPC). Security group:
   inbound TCP80/443 from visitors, SSH22 only from your administrator IP. Do not
   open 3000/8000/8080/8090, Docker or MLflow. Preserve required outbound host
   access for apt, registry, DNS and ACME; public runtime egress is separately denied.
4. Allocate one Elastic IP, associate it with this instance, and create an A record
   such as `play.example.com` at your existing DNS provider. No new hosted zone is
   required. Do not publish AAAA without live IPv6 firewall acceptance.
5. **Explicitly set instance-initiated shutdown behavior to Stop**, never Terminate.
   AWS console: Instance settings > Change shutdown behavior. Verify before enabling
   the timer. With AWS CLI (manual operator action):

   ```bash
   aws ec2 modify-instance-attribute --instance-id "$INSTANCE_ID" \
     --instance-initiated-shutdown-behavior Value=stop
   aws ec2 describe-instance-attribute --instance-id "$INSTANCE_ID" \
     --attribute instanceInitiatedShutdownBehavior
   ```

Ordinary OS poweroff then performs a graceful EC2 stop; the host script never
terminates an instance. Keep the root EBS volume and Elastic IP attached across
stops. `/opt/mlstudio`, `/opt/mlstudio-venv`, `/etc/mlstudio`, `/var/lib/docker`,
`/var/lib/mlstudio-controller` and `/var/lib/caddy` must remain on EBS. Docker
images, controller ownership and TLS certificates persist; public session tmpfs
data deliberately does not. Root volume Delete-on-Termination is separate from
Stop; disable it if you want an additional guard against accidental termination.

## 2. Install once, not every boot

Upload/clone the reviewed `feature/public-playground` code at `/opt/mlstudio`.
Use a dedicated code-only checkout: no developer .env files, credentials, datasets
or uncommitted secrets. Inspect scripts before executing them. Run:

```bash
sudo bash /opt/mlstudio/deploy/aws/setup-host.sh play.example.com
```

This manually run installer installs Docker/Compose from Docker's signed Ubuntu
repository, controller Python dependencies in a root-owned venv, Caddy, nftables,
restricted services and a root-only environment file. It starts the existing
controller privately; it does **not** build/pull application images. Reruns retain
secrets and Caddy edits and require a stopped controller. Do not run it on every
boot. The trusted controller user belongs to the Docker group (host-level powers).
No Docker socket or infrastructure credentials enter visitor containers.

Build the existing three images **once**, after checkout/installation:

```bash
cd /opt/mlstudio
sudo docker compose -f deploy/container/compose.yaml build
sudo docker image inspect mlstudio-container-backend:local \
  mlstudio-container-frontend:local mlstudio-container-proxy:local >/dev/null
```

Alternatively transfer already accepted **linux/amd64** images using `docker save`
and `docker load -i reviewed-images.tar`; verify provenance/checksums via your
trusted release channel. There is no assumed published registry/release tag.
Neither systemd nor Lambda rebuilds or pulls images at boot. Refresh images only
for an explicit reviewed application update, and rerun security acceptance.

Inspect `/etc/mlstudio/controller.env` with sudoedit. Defaults are public mode=0,
idle monitor=0, two runtime slots; set capacity=1 for the smaller initial host.
Setup generates `MLS_CONTROLLER_INFRA_TOKEN` once. Copy that secret only through
an administrator channel into Lambda's encrypted environment. It is separate
from the private launcher access token; never put either in website variables.
Service HOME is /var/lib/mlstudio, separate from the private state directory.
Controller state is mlstudio-owned mode 0700, configuration root-owned mode 0600. Caddy
obtains/renews HTTPS certificates for the configured hostname. Check:

```bash
sudo systemctl status docker mlstudio-firewall mlstudio-controller caddy
sudo journalctl -u mlstudio-controller -u caddy --since '10 minutes ago'
sudo -u mlstudio cat /var/lib/mlstudio-controller/access-token # private operator only
```

The root firewall service installs the existing owner-specific nft table before
the controller starts, atomically replacing only that table. Exact-table read-only
sudo access lets the nonroot controller verify rules. Setup never flushes host or
Docker rules. Do not replace it with `nft flush ruleset`, UFW-only forwarding
assumptions or a writable marker file. Restrictive configuration is in the existing
[public profile](../controller/PUBLIC.md); core app/network behavior is reused.

Public runtime routing uses the verified internal Nginx container endpoint; no
public runtime host port is published. See [routing fix acceptance and rollback](../controller/ROUTING.md).
The controller's own loopback listener and HTTPS edge are unchanged. This fix needs
no application image rebuild, Lambda/security-group/website change or separate
firewall deployment permission fix.

## 3. Pass existing public acceptance, then enable

Keep anonymous access off during setup. Use the original private launcher/smoke
for private checks. The previous private two-runtime test does not cover the
new public firewall/resource profile. On this **actual target host**:

1. Configure the exact HTTPS controller origin and validate DNS/TLS.
2. Set `MLS_CONTROLLER_PUBLIC=1` only for supervised public-profile acceptance;
   change Caddy `request_body max_size` to **64KiB** for public operation (the shipped
   51MiB permits private CSV acceptance). Restart controller/reload Caddy.
3. Follow [PUBLIC.md](../controller/PUBLIC.md): real two-runtime training/isolation,
   ENOSPC storage enforcement, network/metadata/cross-runtime denial, manual code
   and upload denial, resource limits, expiry/restart/cleanup and browser cookie
   checks. Run the one/two-runtime resource measurements. Validate IPv6 if enabled.
4. Do not expose/announce anonymous use until those checks pass. Close the security
   group's public443 rule if necessary while doing acceptance from your IP.

Caddy blocks the host-only idle endpoint. Health/reservation endpoints still require
an independent private token in the controller; ordinary visitors cannot use them.
All visitor routing/session creation remains the existing controller's responsibility.

## 4. Deploy the small startup Lambda/API manually

Create one Lambda execution role using `iam-trust.json`. Replace REGION,
ACCOUNT_ID and INSTANCE_ID in `iam-lambda.json` with the **one existing instance**,
then attach that policy. DescribeInstances requires Resource `*`; the policy
limits it to the configured Region. StartInstances is scoped to the exact ARN.
No Create/RunInstances, StopInstances, TerminateInstances, EBS or IAM permission.
For operational logs, precreate `/aws/lambda/mlstudio-start` with seven-day retention
and grant only logs:CreateLogStream/logs:PutLogEvents on that group's streams.
Do not log request bodies, Authorization headers or environment values.

Zip only `start_api.py` (no product/backend dependencies):

```bash
cd /opt/mlstudio/deploy/aws
zip /tmp/mlstudio-start.zip start_api.py
```

Create a Python3.12+ Lambda named `mlstudio-start`, handler **start_api.handler**,
128MiB, timeout **20 seconds**, outside a VPC (no NAT required), using that role.
The managed Python runtime supplies boto3. Upload the zip. Set environment from
`lambda.env.example`, still `MLS_AWS_ENABLED=0`. Set **reserved concurrency=1**.
Only this function may start the instance: all routes/versions/aliases must share
that one reservation. Do not configure a second starter function.

Create an **API Gateway HTTP API**, AWS_PROXY integration to this Lambda, payload
format **2.0**, integration timeout20s, with four explicit routes:

- POST /start
- GET /status
- OPTIONS /start
- OPTIONS /status

Use `$default` auto-deploy stage (no /prod prefix). Set stage default throttle to
**2 requests/second, burst4** for all routes. `api-stage.json` is the exact stage
configuration; after creating the API/integration/routes you can manually run:

```bash
cd /opt/mlstudio
aws apigatewayv2 create-stage --api-id "$API_ID" \
  --cli-input-json file://deploy/aws/api-stage.json
```

Use update-stage instead if the stage already exists. Grant API Gateway permission
to invoke **only this function** from this API's execution ARN in this account.
Do not enable a Lambda Function URL or a `$default` catch-all route. Leave Gateway
CORS auto-configuration **off**: explicit OPTIONS and Lambda enforce the same exact
origin list. Use the managed execute-api HTTPS URL; no separate API domain needed.
An example invoke SourceArn is
`arn:aws:execute-api:REGION:ACCOUNT_ID:API_ID/*/*/*` (not every API/account).

Once public host acceptance is done, set `MLS_AWS_ENABLED=1`. Website needs only
this API's base URL; implement [WEBSITE.md](WEBSITE.md). No visitor credentials.

### Abuse controls and limits

Anonymous calls are not authorized by Origin alone. The application enforces a
fixed instance, durable minimum **1800 seconds between starts**, an operator disable
switch, one Lambda concurrency slot and configured Gateway throttles. Cooldown
compares EC2 LaunchTime, which updates on stop/start and survives Lambda cold starts.
Change `MLS_AWS_START_COOLDOWN_SECONDS` (300?86400) to suit cost tolerance. Running/
pending requests are idempotent; no new instances are ever created. Request bodies
cannot select instance settings. API throttles are best-effort, not a hard billing
cap. Attackers can spoof Origin outside browsers and consume the allowed budget.

The host also refuses to extend a pending launch hold via repeated Start calls:
one 120s hold per 900s, not a polling keepalive. Continuous real sessions can keep EC2
running, so cooldown is **not a daily spend limit**. Disable the API/public admission
when unattended traffic exceeds your budget. No claim of Internet-scale DoS defense.

## 5. Enable and test automatic stop

Only after confirming EC2 shutdown behavior=stop, enable
`MLS_HOST_IDLE_ENABLED=1` in the host environment, restart controller, and restart
the idle timer. The timer ticks every 15s. The controller checks authoritative
sessions, worker jobs, boot grace and launch reservations; it does not use CPU.
Defaults: boot grace 600s, no-work idle grace 300s, launch hold 120s, reservation
cooldown 900s. Settings are in controller.env.example.

The controller closes admission atomically with its idle decision. Session creation
then returns503, so a new runtime cannot race host poweroff. Starting/ready/stopping
sessions all block stopping, including active training and cleanup retry. The drain
survives controller restart and clears only on a new OS boot. Monitor failure or
invalid responses never trigger poweroff; failed poweroff is retried by the timer.
Do not manually clear the drain or delete registry rows to fake readiness.

Acceptance sequence (supervised, on actual EC2; not performed locally):

1. Stop EC2 manually. POST /start returns202 immediately. Repeated POST while
   pending does not add instances. GET transitions starting -> initializing -> ready;
   DNS/TLS failure or Docker down must prevent ready. Redirect only at ready.
2. Start a controller session from its launcher. Verify no shutdown after five idle
   minutes while a session, model execution, provisioning or cleanup remains active.
3. End all sessions and verify Docker cleanup completed. After the idle grace,
   admission returns503 and EC2 transitions stopping -> stopped (not terminated).
4. Race a session create with the shutdown tick: either its reservation wins and
   blocks stop, or drain wins and create is rejected. A launch hold also blocks stop;
   repeated GET/status must not reset idle time.
5. Verify EBS data/images/certificates survive. Start again after the global cooldown
   and confirm the controller/HTTPS/firewall boot without image rebuilds. Test
   controller crash/restart, cleanup failure, stopped Docker and monitor HTTP errors.
6. Verify Origin errors, cooldown429/Retry-After, exact-instance IAM denial, Gateway
   throttles, disable switch and absence of tokens in browser responses/logs.

If poweroff fails, admission intentionally remains closed. Inspect journal and fix
shutdown permissions/configuration; an operator may perform a supervised EC2
stop/start. Do not reopen admission during a pending poweroff. If you disable the
idle monitor, you become responsible for stopping the instance manually.

## Costs and credit safety

$100 over approximately 120 days is only about **$0.83/day**. Stopping saves compute,
not EBS or reserved public IPv4 cost. At the currently documented $0.005/IP/hour,
one Elastic IP alone costs roughly **$14.40 over 120 days**, before storage, compute,
API/Lambda requests, transfer and logs. Review current regional instance/EBS prices
and your credit eligibility/expiry in Billing; do not assume free-tier coverage.
Do not run a 4-vCPU host continuously for this budget.

Create AWS Budget alerts for gross actual/forecast usage (exclude credits from
that budget so credits do not hide consumption), and separate credit/expiry reminders
(e.g. $10/$25/$50/$75/$90 total and low daily cost). Budgets/alerts are notifications,
not automatic hard caps. Keep short log retention, one EIP/instance, no orphaned
volumes/snapshots, no NAT/load balancer and no unused services. Disable startup API
when credits are low; separately stop running EC2. API disabling does not stop an
already running host. Release the EIP/delete unneeded resources after the demo
ends (manual review; never this script). No guaranteed 120-day cost projection is
possible without measured traffic/runtime durations.

## Local validation / remaining gates

```bash
PYTHONPATH=backend/src python -B -m pytest deploy/aws/tests deploy/controller/tests -q
python -m ruff check --no-cache --config backend/pyproject.toml deploy/aws deploy/controller
python -m ruff format --check --no-cache --config backend/pyproject.toml deploy/aws deploy/controller
bash -n deploy/aws/setup-host.sh
bash -n deploy/aws/install-firewall.sh
git diff --check
```

Tests use temporary SQLite state, fake Docker/HTTPS/EC2 and mocked poweroff; they
never contact AWS or shut down this machine. An optional existing seeding test
uses a temporary migrated backend when its dependencies are available. Linux apt,
Caddy/systemd installation, actual EC2 start/stop/IAM/API Gateway behavior and the
new public Docker/kernel profile require the supervised acceptance above. No AWS
resources, website edits, deployment, commits or CLI branch changes accompany this.

Official references:
[EC2 shutdown behavior](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/Using_ChangingInstanceInitiatedShutdownBehavior.html),
[EC2 stop/start and LaunchTime](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/Stop_Start.html),
[HTTP API throttle semantics](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-throttling.html),
[public IPv4 pricing](https://aws.amazon.com/vpc/pricing/),
[Docker Ubuntu installation](https://docs.docker.com/engine/install/ubuntu/),
[Caddy installation](https://caddyserver.com/docs/install#debian-ubuntu-raspbian).

Local results for this change: **215 AWS/controller tests passed** (including the
optional real-backend seed contract test), **9 existing container packaging tests
passed**, Ruff lint/format, both Bash syntax checks and whitespace checks passed.
AWS EC2/Lambda/HTTPS calls and poweroff are mocked in automated tests; no actual
provisioning, host installation or shutdown was performed. The existing upstream
Starlette TestClient deprecation warning remains.

Privileged firewall and idle services now use protected versioned artifacts.
See [trusted installation, recovery migration and rollback](TRUSTED.md) before
upgrading an existing recovered host. The deployment checkout may stay owned by
ubuntu. Session recycling settings and the two independent secrets are described
in [the recycling handoff](../controller/RECYCLING.md).
