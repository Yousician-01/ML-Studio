"""Container-only startup; reuse the product's migration bridge and ASGI factory."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def configure_environment(original):
    env = dict(original)
    supplied = {key.upper(): value for key, value in env.items()}
    home = Path(supplied.get("MLSTUDIO_HOME", "/data/workspace")).expanduser()
    if not home.is_absolute() or home.resolve().is_relative_to(ROOT.resolve()):
        raise ValueError("MLSTUDIO_HOME must be absolute and outside the application directory")
    home = home.resolve()
    if supplied.get("MLSTUDIO_API_PREFIX", "/api/v1") != "/api/v1":
        raise ValueError("Container frontend/proxy require MLSTUDIO_API_PREFIX=/api/v1")
    database = "sqlite+pysqlite:///" + (home / "mlstudio.db").as_posix()
    if supplied.get("MLSTUDIO_DATABASE_URL", database) != database:
        raise ValueError("Container MLSTUDIO_DATABASE_URL must remain inside MLSTUDIO_HOME")
    forced = dict(
        MLSTUDIO_HOME=str(home),
        MLSTUDIO_DATABASE_URL=database,
        MLSTUDIO_ENVIRONMENT="production",
        MLSTUDIO_API_PREFIX="/api/v1",
        # This deployment unit never accepts arbitrary manual Python, even if
        # an operator accidentally passes the community opt-in flag.
        MLSTUDIO_CODE_EXECUTION_ENABLED="false",
        MLFLOW_DISABLE_TELEMETRY="true",
        MLFLOW_DISABLE_AGENT_HINT="1",
        GIT_PYTHON_REFRESH="quiet",
    )
    # Pydantic reads environment names case-insensitively. Remove duplicate-case
    # aliases before setting policy, rather than depending on insertion order.
    env = {key: value for key, value in env.items() if key.upper() not in forced}
    env.update(forced)
    return env


def backend_arguments(python):
    return [
        python,
        "-B",
        "-X",
        "utf8",
        "-m",
        "uvicorn",
        "mlstudio.main:create_app",
        "--factory",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--no-proxy-headers",
        "--timeout-graceful-shutdown",
        "20",
    ]


def main():
    import fcntl  # Linux container only; importing helpers on Windows is harmless.

    env = configure_environment(os.environ)
    home = Path(env["MLSTUDIO_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    # Same lock name as the local launcher. Hold across migrations and exec;
    # do not allow two containers to accidentally share a workspace.
    with (home / ".mls-runtime.lock").open("a+b") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(
                "Another instance owns this workspace; use a separate volume"
            ) from None
        os.set_inheritable(lease.fileno(), True)
        subprocess.run(
            [sys.executable, "-B", str(ROOT / "cli/bridge.py"), "migrate"],
            cwd=ROOT / "backend",
            env=env,
            check=True,
        )
        # No new supervisor: Docker init forwards signals to the real Uvicorn
        # process, whose existing lifespan stops/finalizes workload children.
        os.chdir(ROOT / "backend")
        os.execve(sys.executable, backend_arguments(sys.executable), env)


if __name__ == "__main__":
    main()
