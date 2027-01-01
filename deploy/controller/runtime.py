"""Bounded Docker CLI adapter: reuse existing prebuilt Compose deployment only."""

import json
import logging
import os
import re
import shutil
import signal
import subprocess
from pathlib import Path

import httpx

from deploy.controller.endpoint import RuntimeEndpoint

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

    def _check_public_config(self, row):
        config = json.loads(self.compose(row, "config", "--format", "json"))
        services = config["services"]
        if (
            set(services) != {"backend", "frontend", "web"}
            or set(config["networks"]) != {"application"}
            or config["networks"]["application"].get("internal") is not True
            or any(
                service.get("ports") or set(service.get("networks", {})) != {"application"}
                for service in services.values()
            )
        ):
            raise RuntimeError("Public Compose configuration has unexpected exposure")

    def start(self, row):
        if row.get("public"):
            self._check_public_host(row)
            self._check_public_config(row)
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

            seed_runtime({**row, "container_id": cid}, self.resolve)
        return cid

    @staticmethod
    def _ready(endpoint):
        try:
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=3) as client:
                with client.stream("GET", endpoint.url + "/ready") as response:
                    if response.status_code != 200:
                        raise RuntimeError("Runtime readiness probe failed")
        except httpx.HTTPError:
            raise RuntimeError("Runtime readiness probe failed") from None

    def resolve(self, row):
        """Resolve and verify each use. No addresses from HTTP or global caches."""
        self._project(row)
        cid = row.get("container_id")
        if not isinstance(cid, str) or not re.fullmatch(r"[0-9a-f]{64}", cid):
            raise RuntimeError("Invalid runtime container identity")
        try:
            if row.get("public"):
                endpoint = self.profile.verify(row, self)
                self._ready(endpoint)
                return endpoint
            info = json.loads(self._run(["inspect", cid], row))[0]
            labels = info["Config"]["Labels"]
            if not (
                info["Id"] == cid
                and info["State"]["Running"] is True
                and info["State"].get("Health", {}).get("Status") == "healthy"
                and labels.get("com.docker.compose.project") == row["project"]
                and labels.get("com.docker.compose.service") == "web"
                and info["NetworkSettings"]["Ports"]["8080/tcp"]
                == [{"HostIp": "127.0.0.1", "HostPort": str(row["port"])}]
            ):
                raise RuntimeError("Private runtime identity, health or loopback binding mismatch")
            return RuntimeEndpoint(f"http://127.0.0.1:{row['port']}", cid)
        except (KeyError, ValueError, IndexError, TypeError, AttributeError):
            raise RuntimeError("Runtime endpoint verification failed") from None

    def verify(self, row):
        try:
            self.resolve(row)
            return True
        except (OSError, RuntimeError, ValueError) as error:
            logger.warning("Runtime verification could not complete (%s)", type(error).__name__)
            return False

    def training_active(self, row):
        endpoint = self.resolve(row)
        try:
            with httpx.Client(
                base_url=endpoint.url, trust_env=False, follow_redirects=False, timeout=3
            ) as client:
                projects = client.get("/api/v1/projects")
                projects.raise_for_status()
                for project in projects.json():
                    response = client.get(f"/api/v1/projects/{project['id']}/runs/capacity")
                    response.raise_for_status()
                    value = response.json().get("occupied")
                    if type(value) is not bool:
                        raise ValueError("Invalid execution capacity")
                    if value:
                        return True
                return False
        except httpx.HTTPError:
            raise RuntimeError("Execution capacity unavailable") from None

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
