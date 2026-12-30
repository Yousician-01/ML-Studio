# Trusted privileged deployment artifacts

The firewall and idle monitor services execute a root-owned release under
`/opt/mlstudio-trusted/releases/<content-sha256>`. A protected atomic `current`
link selects that release. The application checkout can remain owned by ubuntu.
No recursive checkout ownership change is required.

`install-firewall.sh` is Git mode `100755` with LF and an absolute Bash interpreter.
Its installed copy executes `/usr/bin/python3 -I -S` against `firewall.pyz`.
That archive contains only a small runner and the shared standard-library-only
`deploy/controller/firewall_policy.py`. The controller imports the same module,
so policy generation, normalization and validation have one maintained source.
The routing endpoint, application package, venv and ML dependencies are absent
from privileged imports. The runner validates root-owned, non-writable policy
parents and replaces only the owner's existing nft table in a checked transaction.
Existing mandatory controller/firewall dependencies and scoped sudo remain.

`mlstudio-idle.service` executes `/usr/bin/python3 -I -S` against `idle.pyz`.
The archive contains the existing idle monitor with its authenticated loopback
request, strict idle decision and `systemctl poweroff`. Disabled mode exits without
network or shutdown calls. The timer retains 15-second checks. No session recycling
logic, instance credentials or additional IAM permissions are introduced here.

## Installation and upgrades

This is a local repository implementation. No EC2 commands were executed.
Use a supervised maintenance window on the target Ubuntu host after review.

1. Drain sessions, stop the controller, then stop `mlstudio-idle.timer` and ensure
   `mlstudio-idle.service` is inactive. Preserve controller registry/state ownership,
   tokens, certificates, Docker images and existing firewall policy.
2. Review the checkout revision and installer. An administrator invokes the reviewed
   installer once using the system interpreter. Do not run an unattended root
   installer from an unreviewed or concurrently edited checkout.

   ```bash
   sudo /usr/bin/python3 -I -S /opt/mlstudio/deploy/aws/install_trusted.py \
     --source /opt/mlstudio
   ```

3. The installer checks root-owned protected parent directories, executable paths,
   interpreter and release files. It snapshots source bytes, builds deterministic
   archives, checks imports with isolated Python/site disabled and checks Bash
   syntax. Failed candidate checks leave active artifacts and units intact.
4. Activation journals the previous link and exact unit/override contents in
   root-only `/opt/mlstudio-trusted/rollback.json`, switches the link atomically,
   installs the two service units and reloads systemd. Effective ExecStart executable
   and arguments must match the trusted paths. On failure it restores the link,
   units and known recovery override. Repeating the same installation validates
   imports/commands and keeps the previous rollback record.
5. The known temporary override
   `/etc/systemd/system/mlstudio-firewall.service.d/10-trusted-execution.conf`
   is migrated only when it references `/opt/mlstudio-firewall-trusted/` and
   contains the supported ExecStart/WorkingDirectory directives. Its exact contents
   are journaled before removal. An unexpected override causes a review error.
   Other overrides are preserved; conflicting effective commands fail activation.
   The old recovery bundle is retained for rollback.
6. Inspect `systemctl cat` and `systemctl show -p ExecStart` for both services.
   Run `sudo systemctl restart mlstudio-firewall.service` under supervision and
   verify the controller user can perform its existing exact-table nft read.
   Start the controller, verify HTTPS/readiness and public security smoke, then
   restore the idle timer only with the operator's intended configuration.

Initial host setup invokes this installer before service startup. On existing
recovered hosts use the dedicated installer above, avoiding full package setup.
It installs no packages, changes no state ownership and never restarts services
or applies nft rules itself. The administrator explicitly starts the validated
service. Do not delete old releases or the recovery bundle before acceptance.
A sudden host loss during activation requires inspection/re-running the installer;
archives are validated before any live pointer change. EBS rollback records persist.

## Rollback

Stop controller and idle timer/service first. Review root-only rollback.json.
For a previous versioned release, restore `current` to the recorded release using
a temporary symlink and atomic rename. Restore each journaled file under
`/etc/systemd/system` with root ownership and mode `0644`, including the recorded
recovery override if present. Remove only files explicitly recorded in `absent`.
Run `systemctl daemon-reload`, inspect effective commands, then start the firewall
and controller under supervision before re-enabling the timer. Do not edit or
remove unrelated units/drop-ins. Keep the current release for investigation.

For a first migration from the temporary bundle, restore the saved original units
and override first. The previous bundle remains at its original path. There is no
previous managed link in that rollback record. A rollback to that bundle may
require its older compatible Python module set, so retain its accepted contents.
Do not replace only public_runtime.py from the new checkout: it imports routing
code. The new firewall-only bundle removes that dependency for future upgrades.

## Independent configuration

- Caddy proxy secret authenticates the client-address handoff. Configure the same
  random secret in Caddy's private environment and controller settings. It is not
  included in either trusted archive.
- Lambda/controller infrastructure token authenticates private readiness,
  reservation and loopback idle decisions. Keep it independent of the proxy secret.
- `/etc/mlstudio/controller.env` retains controller/session/recycling settings and
  disabled-by-default automatic shutdown. Services read it through systemd.
- `/etc/mlstudio/public-firewall.json` and existing scoped sudo permissions retain
  their current ownership and policy. The installer does not rewrite them.
- The frontend image must be rebuilt for the consolidated session presence change.
  Trusted execution updates need no additional frontend/backend/proxy image build.

Neither root installer nor archives contain real credentials. Python isolated
mode and disabled site initialization avoid CWD, PYTHONPATH, venv and site .pth
imports. Root and the Ubuntu system Python/standard library remain trusted.
The source revision must be administrator-reviewed before privileged installation.

## Validation and remaining target-host acceptance

Run controller/AWS tests, existing container deployment tests, scoped Ruff,
Bash syntax and git diff --check. Trusted installer tests use isolated temporary
files and mocked systemd/ownership checks on Windows. Atomic symlink activation
is modelled because Windows lacks the required symlink privilege. Archive checks
execute real isolated Python imports and disabled idle behavior. Firewall AST
comparison verifies unchanged policy semantics, and existing packet-policy tests
continue covering isolation.

On Ubuntu verify actual ownership/modes of every release parent and interpreter,
real symlink activation, `systemd-analyze verify`, effective drop-ins, nft syntax
and table preservation, reboot startup, repeated installation and a deliberately
failed candidate with the accepted bundle retained. Verify controller startup
and the existing idle stop/disabled behavior with authenticated loopback decisions.
No live Linux/systemd/nft/EC2 acceptance is claimed from Windows tests.

Local verification completed with **284 controller/AWS tests** and **9 existing
container packaging tests** passing. Ruff lint/format, both Bash syntax checks,
Git whitespace checks and new-file BOM/EOF/trailing-whitespace checks passed.
The existing Starlette TestClient deprecation warning remains. No Linux or EC2
installation was performed. The firewall script alone is staged to record its
required executable Git mode; no commit or push was made.
