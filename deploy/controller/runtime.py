"""Bounded Docker CLI adapter: reuse existing prebuilt Compose deployment only."""

import json
import logging
import os
import re
import shutil
import signal
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

COMPOSE = Path(__file__).resolve().parents[1] / "container/compose.yaml"


class ComposeRuntime:
    def __init__(self, owner, settings=None):
        self.owner = owner
        self.docker = shutil.which("docker")
        if not self.docker:
            raise RuntimeError("Docker CLI is required; use a Docker-enabled host")
        endpoint = Path(os.environ.get("MLS_CONTROLLER_DOCKER_SOCKET", "/var/run/docker.sock"))
        if os.name != "posix" or not endpoint.is_absolute() or not endpoint.is_socket():
            raise RuntimeError(
                "Controller requires a local Linux Docker socket; remote contexts are unsupported"
            )
        self.endpoint = "unix://" + str(endpoint)
        from deploy.controller.public_runtime import PublicProfile
        from deploy.controller.state import Settings

        self.profile = PublicProfile(settings or Settings(), owner)

    def _project(self, row):
        expected = f"mlsrt-{self.owner}-{row['id']}"
        if (
            not re.fullmatch(r"mlsrt-[0-9a-f]{12}-[0-9a-f]{32}", expected)
            or row["project"] != expected
        ):
            raise ValueError("Refusing unowned Docker project")
        return expected

    def environment(self, row):
        allowed = {
            "PATH",
            "HOME",
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "LANG",
            "DOCKER_CONFIG",
            "XDG_RUNTIME_DIR",
        }
        env = {k: v for k, v in os.environ.items() if k in allowed}
        env.update(
            MLSTUDIO_BIND_ADDRESS="127.0.0.1",
            MLSTUDIO_HTTP_PORT=str(row["port"]),
            MLSTUDIO_RUN_TIMEOUT_SECONDS="120",
        )
        if row.get("public"):
            env.update(self.profile.env(row))
        return env

    def _run(self, arguments, row, timeout=15):
        self._project(row)
        process = subprocess.Popen(
            [self.docker, "--host", self.endpoint, *arguments],
            cwd=COMPOSE.parent,
            env=self.environment(row),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name != "nt",
        )
        try:
            out, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            process.communicate()
            raise RuntimeError("Docker operation timed out") from None
        if process.returncode:
            raise RuntimeError("Docker operation failed; inspect the Docker host")
        return out.decode("utf-8").strip()

    def compose(self, row, *arguments, timeout=15, public_overlay=True):
        overlays = []
        if row.get("public") and public_overlay:
            for path in self.profile.compose_files(row):
                overlays.extend(["--file", path])
        return self._run(
            [
                "compose",
                "--env-file",
                os.devnull,
                "--file",
                str(COMPOSE),
                *overlays,
                "--project-name",
                self._project(row),
                *arguments,
            ],
            row,
            timeout,
        )

    def _check_public_host(self, row):
        self.profile.preflight()
        host = json.loads(self._run(["info", "--format", "{{json .}}"], row))
        if (
            host.get("OSType") != "linux"
            or host.get("CgroupVersion") != "2"
            or not all(
                host.get(key) is True
                for key in (
                    "MemoryLimit",
                    "SwapLimit",
                    "PidsLimit",
                    "CpuCfsQuota",
                    "CpuCfsPeriod",
                )
            )
        ):
            raise RuntimeError("Public mode requires working cgroup v2 CPU/memory/swap/PID limits")
        version = self._run(["compose", "version", "--short"], row)
        match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?", version)
        if not match or tuple(map(int, match.groups())) < (2, 24, 4):
            raise RuntimeError("Public mode requires Docker Compose >=2.24.4")

    def available(self):
        """Infrastructure readiness: actual Docker/images/public policy, no stack creation."""
        row = {
            "id": "0" * 32,
            "project": f"mlsrt-{self.owner}-" + "0" * 32,
            "port": 1,
            "public": int(self.profile.settings.public),
            "slot": 0,
        }
        try:
            if row["public"]:
                self._check_public_host(row)
            else:
                self._run(["info", "--format", "{{json .}}"], row)
            self._run(
                [
                    "image",
                    "inspect",
                    "mlstudio-container-backend:local",
                    "mlstudio-container-frontend:local",
                    "mlstudio-container-proxy:local",
                ],
                row,
            )
            return True
        except (OSError, RuntimeError, ValueError, TypeError):
            return False

    def start(self, row):
        if row.get("public"):
            self._check_public_host(row)
        self.compose(
            row,
            "up",
            "--no-build",
            "--pull",
            "never",
            "--detach",
            "--wait",
            "--wait-timeout",
            "180",
            timeout=210,
        )
        cid = self.compose(row, "ps", "--quiet", "web")
        if not re.fullmatch(r"[0-9a-f]{64}", cid):
            raise RuntimeError("Cannot establish runtime container identity")
        if not self.verify({**row, "container_id": cid}):
            raise RuntimeError("Runtime did not establish healthy private routing")
        if row.get("public"):
            from deploy.controller.seed import seed_runtime

            seed_runtime(row)
        return cid

    def verify(self, row):
        cid = row.get("container_id")
        if not isinstance(cid, str) or not re.fullmatch(r"[0-9a-f]{64}", cid):
            return False
        try:
            info = json.loads(self._run(["inspect", cid], row))[0]
            labels = info["Config"]["Labels"]
            bindings = info["NetworkSettings"]["Ports"]["8080/tcp"]
            if row.get("public"):
                self.profile.verify(row, self)

            state = info["State"]
            health = state.get("Health") or {}

            checks = {
                "container_id": info["Id"] == cid,
                "running": state["Running"] is True,
                "healthy": health.get("Status") == "healthy",
                "project_label": labels.get("com.docker.compose.project") == row["project"],
                "service_label": labels.get("com.docker.compose.service") == "web",
                "loopback_port_binding": bindings == [
                    {"HostIp": "127.0.0.1", "HostPort": str(row["port"])}
                ],
            }

            failed = [name for name, passed in checks.items() if not passed]

            if failed:
                logger.warning(
                    "Runtime verification failed: %s",
                    ", ".join(failed),
                )
            return not failed
        except (RuntimeError, KeyError, ValueError, IndexError, TypeError, AttributeError) as error:
            logger.warning(
                "Runtime verification could not complete: %s: %s",                
                type(error).__name__,
                str(error)[:1000],
            )
            return False

    def stop(self, row):
        # Down needs only the original project/service/network names. Avoid
        # parsing a public override on a host rejected for old Compose support;
        # otherwise a failed preflight could reserve a slot forever with no stack.
        self.compose(
            row,
            "down",
            "--volumes",
            "--remove-orphans",
            "--timeout",
            "30",
            timeout=100,
            public_overlay=False,
        )
        selector = f"label=com.docker.compose.project={self._project(row)}"
        for command in (
            ["ps", "--all", "--quiet"],
            ["network", "ls", "--quiet"],
            ["volume", "ls", "--quiet"],
        ):
            if self._run([*command, "--filter", selector], row):
                raise RuntimeError("Owned Docker resources remain; cleanup will be retried")
