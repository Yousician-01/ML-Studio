# Website startup API contract

The separate marketing website needs only an infrastructure API base URL. It must
never receive EC2 credentials, the Lambda infrastructure token, the controller's
private launcher token, a session ID from another visitor or a private workspace
path. No website changes are made by this deployment slice.

## Requests

- `POST {START_API_BASE_URL}/start`: empty body or `{}` (maximum 1024 UTF-8 bytes).
- `GET {START_API_BASE_URL}/status`: no body.
- Browser requests must send their actual `Origin`, exactly listed in
  `MLS_AWS_ALLOWED_ORIGINS`. No wildcard, `null`, scheme-less URL or trailing slash.
- Use `credentials: 'omit'`, `cache: 'no-store'`. No Authorization header/API key.
  Content-Type may be `application/json`. Explicit OPTIONS routes handle preflight.
- There are no visitor-supplied instance IDs, URLs, regions or resource settings.
  Query/body fields never select an instance. Nonempty configuration payloads fail.

Both endpoints return JSON with `Cache-Control: no-store`:

```json
{"state":"starting"}
```

Only a ready response includes the deployment-configured URL:

```json
{"state":"ready","playgroundUrl":"https://play.example.com/__controller"}
```

During startup, POST returns immediately: there is no Lambda waiter or boot loop.
GET checks EC2 state, then (only while running) the actual authenticated HTTPS
controller health endpoint. Running EC2 without healthy Docker/images/firewall or
without enabled public admission is **not ready**. Readiness is a health snapshot,
not a session reservation or capacity promise.

| State | Meaning | Website behavior |
| --- | --- | --- |
| stopped | EC2 stopped | Offer Start; one POST on explicit visitor action |
| starting | EC2 pending/start accepted | Show starting, poll status |
| initializing | EC2 running; HTTPS controller not yet public/healthy | Continue polling, offer retry/support on deadline |
| ready | HTTPS controller ready and admitting | Navigate to playgroundUrl |
| stopping | EC2 stopping or host admission drain closed | Wait until stopped, then offer/retry explicit Start subject to cooldown |
| unavailable | Disabled, unknown instance/state, AWS/configuration error | Explain unavailable, stop automatic retries |

## HTTP status codes

- 200: GET known states; POST already ready.
- 202: POST accepted/already starting, initializing or stopping. Poll GET.
- 204: allowed OPTIONS preflight; no response body.
- 400 / 413: invalid/nonempty start body / start body exceeds limit. Fix client.
- 403: missing/unapproved Origin. Disallowed origins receive no CORS allowance.
- 404 / 405: unknown route / method. Fix API configuration/client.
- 429: cooldown or platform throttle. Cooldown response is
  `{"state":"stopped","retryAfter":123}` with `Retry-After: 123`.
  AWS-generated throttles may have a different/non-JSON body. Respect the header;
  otherwise back off at least 15 seconds. Do not continuously retry POST.
- 503: disabled/unavailable; `{"state":"unavailable"}` without AWS details.
  Transient Gateway/network errors may be non-JSON; show a safe generic message.

Poll GET every **five seconds**, with small jitter, only while waiting and visible.
Stop after ten minutes and offer a manual retry; stop polling on navigation. On
network/5xx errors back off (10/20/30 seconds), never spin. Do not let multiple tabs
start separate polling loops indefinitely. Origin checking is a browser boundary,
not authentication: the public API is protected by its fixed-instance IAM scope,
reserved Lambda concurrency, Gateway throttles and durable EC2 launch cooldown.

POST on an already running host sends a short private launch reservation to the
controller. It cannot extend an existing reservation; status polling never creates
one. An initial boot grace protects first visitors while the instance starts.
Repeated automated Start requests are not a keepalive mechanism.

## Redirect and capacity

Redirect to the exact configured HTTPS `playgroundUrl` only after ready. The
controller's existing launcher creates the anonymous visitor session/cookie and
allocates their runtime; **the website must not create a controller session**.
An ordinary top-level link/navigation works. Do not embed the workspace in an iframe.

The infrastructure API never substitutes for session capacity checks. A healthy
host can be full. The controller launcher displays its existing 429 capacity/rate
message and Retry-After; the website must not start another EC2 instance. If the
host closes admission during handoff, the launcher returns 503; return to the
website and retry only when stopped and cooldown permits. Never pass the private
infrastructure token to the browser to avoid that race.

Website configuration: `START_API_BASE_URL` only, plus an optional configured
playground-origin allowlist for redirect validation. Operator configuration is
listed in lambda.env.example and README; none of its secret values belong in
public website build variables.
