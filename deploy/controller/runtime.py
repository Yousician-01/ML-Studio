"""Bounded Docker CLI adapter: reuse existing prebuilt Compose deployment only."""

import json
import os
import re
import shutil
import signal
import subprocess
from pathlib import Path

COMPOSE = Path(__file__).resolve().parents[1] / "container/compose.yaml"


class ComposeRuntime:
    def __init__(self, owner):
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

    def compose(self, row, *arguments, timeout=15):
        return self._run(
            [
                "compose",
                "--env-file",
                os.devnull,
                "--file",
                str(COMPOSE),
                "--project-name",
                self._project(row),
                *arguments,
            ],
            row,
            timeout,
        )

    def start(self, row):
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
        return cid

    def verify(self, row):
        cid = row.get("container_id")
        if not isinstance(cid, str) or not re.fullmatch(r"[0-9a-f]{64}", cid):
            return False
        try:
            info = json.loads(self._run(["inspect", cid], row))[0]
            labels = info["Config"]["Labels"]
            bindings = info["NetworkSettings"]["Ports"]["8080/tcp"]
            return (
                info["Id"] == cid
                and info["State"]["Running"]
                and info["State"]["Health"]["Status"] == "healthy"
                and labels["com.docker.compose.project"] == row["project"]
                and labels["com.docker.compose.service"] == "web"
                and bindings == [{"HostIp": "127.0.0.1", "HostPort": str(row["port"])}]
            )
        except (RuntimeError, KeyError, ValueError, IndexError, TypeError):
            return False

    def stop(self, row):
        self.compose(row, "down", "--volumes", "--remove-orphans", "--timeout", "30", timeout=100)
        selector = f"label=com.docker.compose.project={self._project(row)}"
        for command in (
            ["ps", "--all", "--quiet"],
            ["network", "ls", "--quiet"],
            ["volume", "ls", "--quiet"],
        ):
            if self._run([*command, "--filter", selector], row):
                raise RuntimeError("Owned Docker resources remain; cleanup will be retried")
