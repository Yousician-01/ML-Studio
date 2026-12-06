# Runtime Controller implementation plan

Use inline execution and focused tests. Do not commit, deploy or change existing
container images/Compose, core product, CLI branch or website.

- [x] Persist hashed session ownership and atomic capacity reservations in private SQLite.
- [x] Invoke only recorded, uniquely named projects through existing Compose, with no build/pull.
- [x] Add private-default cookie-authorized lifecycle API and streaming same-origin routing.
- [x] Reap expiration, retry cleanup failures, reconcile restart state and bound Docker operations.
- [x] Test ownership, capacity, expiry, races, cleanup scope and proxy boundaries.
- [x] Document private Google Cloud Shell testing and outstanding public security gates.

Rulings: reuse the existing three-service stack per runtime. Keep a singleton host
controller, no Docker SDK, Redis, product migrations or tenant columns. Absolute
session TTL revokes access immediately; resource deletion may take bounded Docker
shutdown time. Failed cleanup retains its capacity slot and is retried. Restart
terminates registered nonterminal runtimes conservatively. Default listener and
origin are loopback. Non-loopback origins require explicit HTTPS configuration.
A private operator access token gates creation; opaque HttpOnly cookies authorize
all runtime traffic. Public anonymous admission and abuse controls remain gated.

Validation: 26 focused controller checks and the nine existing container-helper
checks pass locally, plus Ruff and whitespace checks. No Docker engine is available
on this host: real stack/browser/cleanup acceptance remains opt-in on Cloud Shell
through deploy.controller.smoke. No existing deployment or product files changed.
