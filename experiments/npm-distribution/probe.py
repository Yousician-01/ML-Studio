"""Bounded, unpublished distribution spike. Creates only NEW disposable locations.

Run with the existing backend development Python. Network is used only by pip.
No existing CLI installation, workspace, frontend build or global npm prefix changes.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

import psutil

REPO = Path(__file__).resolve().parents[2]


def run(args, cwd, env):
    started = time.perf_counter()
    subprocess.run(
        [str(arg) for arg in args], cwd=cwd, env=env, check=True, timeout=600
    )
    return round(time.perf_counter() - started, 3)


def size(directory):
    return sum(p.stat().st_size for p in directory.rglob("*") if p.is_file())


def archive(directory, destination):
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as output:
        for path in directory.rglob("*"):
            if path.is_file():
                output.write(path, path.relative_to(directory))
    return destination.stat().st_size


def stop_owned(processes):
    """Stop only captured children/descendants; psutil checks PID creation identity."""
    descendants = []
    try:
        for _child, owner in processes:
            if owner is not None and owner.is_running():
                descendants.extend(owner.children(recursive=True))
        for child in reversed(descendants):
            try:
                child.terminate()
            except psutil.NoSuchProcess:
                pass
    finally:
        for process, _owner in reversed(processes):
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        _, alive = psutil.wait_procs(descendants, timeout=5)
        for child in alive:
            try:
                child.kill()
            except psutil.NoSuchProcess:
                pass
        _, remaining = psutil.wait_procs(alive, timeout=5)
        if remaining:
            raise RuntimeError(
                "Owned probe descendants remain; inspect retained evidence"
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument(
        "--prepared-runtime",
        type=Path,
        help="Reuse only this spike's marked disposable runtime after a failed probe",
    )
    args = parser.parse_args()
    work = args.work.resolve()
    work.relative_to((REPO / "cli/target").resolve())
    work.mkdir(parents=True, exist_ok=bool(args.prepared_runtime))
    # The actual relocated application is OUTSIDE the checkout. Retained for inspection.
    if args.prepared_runtime:
        outside = args.prepared_runtime.resolve(strict=True)
        outside.relative_to(Path(tempfile.gettempdir()).resolve())
        assert outside.name.startswith("mlstudio-v06-runtime-")
        assert json.loads((outside / "probe-owner.json").read_text()) == str(work)
    else:
        outside = Path(tempfile.mkdtemp(prefix="mlstudio-v06-runtime-"))
        (outside / "probe-owner.json").write_text(
            json.dumps(str(work)), encoding="utf-8"
        )
    app = outside / "application"
    home = outside / "user-data"
    app.mkdir(exist_ok=bool(args.prepared_runtime))
    report = {"platform": sys.platform, "python": sys.version, "outside": str(outside)}
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("MLSTUDIO_", "MLS_", "MLFLOW_"))
        and key not in {"PYTHONPATH", "PYTHONHOME"}
    }
    env.update(
        MLSTUDIO_HOME=str(home),
        MLS_STATE_HOME=str(outside / "cli-state"),
        MLSTUDIO_CODE_EXECUTION_ENABLED="false",
        MLSTUDIO_ENVIRONMENT="production",
        MLSTUDIO_CORS_ORIGINS='["http://127.0.0.1:13000"]',
        NEXT_TELEMETRY_DISABLED="1",
        MLFLOW_DISABLE_TELEMETRY="true",
        MLFLOW_DISABLE_AGENT_HINT="1",
        PYTHONUTF8="1",
    )
    node = Path(shutil.which("node") or "missing-node").resolve(strict=True)
    npm = next(
        (
            p
            for p in [
                node.parent / "node_modules/npm/bin/npm-cli.js",
                node.parent / "../lib/node_modules/npm/bin/npm-cli.js",
                Path("/usr/share/nodejs/npm/bin/npm-cli.js"),
            ]
            if p.is_file()
        ),
        None,
    )
    if npm is None:
        raise RuntimeError("Use Node with the official npm layout for this spike")
    for port in (13000, 18000):
        with socket.socket() as check:
            check.bind(
                ("127.0.0.1", port)
            )  # Refuse conflicts; never stop a user server.

    if not args.prepared_runtime:
        print("Preparing isolated standalone frontend build", flush=True)
        build = work / "frontend-build"
        shutil.copytree(
            REPO / "frontend",
            build,
            ignore=shutil.ignore_patterns(
                "node_modules", ".next", ".env*", "*.tsbuildinfo"
            ),
        )
        shutil.copytree(REPO / "frontend/node_modules", build / "node_modules")
        (build / "next.config.ts").write_text(
            "export default { agentRules: false, output: 'standalone', "
            "outputFileTracingRoot: process.cwd() };\n",
            encoding="utf-8",
        )
        build_env = {**env, "NEXT_PUBLIC_API_BASE_URL": "http://127.0.0.1:18000/api/v1"}
        report["frontend_build_seconds"] = run(
            [node, npm, "run", "build"], build, build_env
        )
        shutil.copytree(build / ".next/standalone", app / "frontend")
        shutil.copytree(build / "public", app / "frontend/public", dirs_exist_ok=True)
        shutil.copytree(
            build / ".next/static", app / "frontend/.next/static", dirs_exist_ok=True
        )
        assert (app / "frontend/server.js").is_file()
        assert not (app / "frontend/src").exists()

        print("Building and installing a non-editable backend wheel", flush=True)
        wheels = work / "wheels"
        run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--wheel-dir",
                wheels,
                REPO / "backend",
            ],
            outside,
            env,
        )
        wheel = next(wheels.glob("mlstudio-*.whl"))
        with zipfile.ZipFile(wheel) as package:
            report["wheel_contains_migrations"] = any(
                "alembic/versions/" in n for n in package.namelist()
            )
        shutil.copytree(
            REPO / "backend/alembic",
            app / "backend/alembic",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        shutil.copyfile(REPO / "backend/alembic.ini", app / "backend/alembic.ini")
        constraints = work / "constraints.txt"
        packages = json.loads(
            subprocess.check_output(
                [sys.executable, "-m", "pip", "list", "--format=json"], env=env
            )
        )
        constraints.write_text(
            "\n".join(
                f"{p['name']}=={p['version']}"
                for p in packages
                if p["name"].lower().replace("_", "-") != "mlstudio"
            )
            + "\n"
        )
        started = time.perf_counter()
        run([sys.executable, "-m", "venv", outside / "env"], outside, env)
        python = (
            outside
            / "env"
            / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        )
        run(
            [
                python,
                "-m",
                "pip",
                "install",
                "--only-binary=:all:",
                "-c",
                constraints,
                wheel,
            ],
            outside,
            env,
        )
        run([python, "-m", "pip", "check"], outside, env)
        report["backend_env_install_seconds"] = round(time.perf_counter() - started, 3)
        module_path = (
            subprocess.check_output(
                [python, "-I", "-c", "import mlstudio;print(mlstudio.__file__)"],
                cwd=outside,
                env=env,
            )
            .decode()
            .strip()
        )
        assert Path(module_path).is_relative_to(outside / "env")
        report["backend_module"] = module_path
        run(
            [
                python,
                "-I",
                "-m",
                "alembic",
                "-c",
                app / "backend/alembic.ini",
                "upgrade",
                "head",
            ],
            outside,
            env,
        )

    else:
        python = (
            outside
            / "env"
            / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        )
        wheel = next((work / "wheels").glob("mlstudio-*.whl"))
        assert python.is_file() and (app / "frontend/server.js").is_file()
        report["prepared_runtime_reused"] = True
        report["backend_module"] = (
            subprocess.check_output(
                [python, "-I", "-c", "import mlstudio;print(mlstudio.__file__)"],
                cwd=outside,
                env=env,
            )
            .decode()
            .strip()
        )
        assert Path(report["backend_module"]).is_relative_to(outside / "env")
    # Current wheel resolver still derives Alembic assets from its installed path.
    # Stage REAL migration files there for this experiment only, not fake source trees.
    required = Path(
        subprocess.check_output(
            [
                python,
                "-I",
                "-c",
                "from pathlib import Path;from mlstudio.db import revision;print(Path(revision.__file__).resolve().parents[3]/'alembic')",
            ],
            cwd=outside,
            env=env,
        )
        .decode()
        .strip()
    )
    required.relative_to(outside / "env")
    if not required.exists():
        shutil.copytree(app / "backend/alembic", required)
    report["migration_compatibility_path"] = str(required)

    print("Packing and installing local npm -> Rust delegation spike", flush=True)
    binary = REPO / "cli/target/release" / ("mls.exe" if os.name == "nt" else "mls")
    stage = work / "npm-stage"
    if not stage.exists():
        run(
            [node, REPO / "experiments/npm-distribution/pack.mjs", binary, stage],
            outside,
            env,
        )
    if not list(work.glob("*.tgz")):
        run(
            [node, npm, "pack", stage, "--ignore-scripts", "--pack-destination", work],
            outside,
            env,
        )
    tarball = next(work.glob("*.tgz"))
    consumer = outside / ("npm-consumer-" + uuid.uuid4().hex[:8])
    npm_install = [
        node,
        npm,
        "install",
        "--prefix",
        consumer,
        "--offline",
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
        tarball,
    ]
    report["npm_first_install_seconds"] = run(npm_install, outside, env)
    report["npm_reinstall_seconds"] = run(npm_install, outside, env)
    run(
        [
            node,
            npm,
            "exec",
            "--prefix",
            consumer,
            "--offline",
            "--",
            "mls",
            "--version",
        ],
        outside,
        env,
    )
    installed = consumer / "node_modules/@ml-studio/distribution-poc"
    wrapper = installed / "bin/mls.cjs"
    run([node, wrapper, "--version"], outside, env)
    run([node, wrapper, "--help"], outside, env)
    # Package root cannot satisfy the current checkout-only CLI's application contract.
    unsupported = subprocess.run(
        [node, wrapper, "--repo", app, "status"],
        cwd=outside,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert (
        unsupported.returncode != 0
        and "Not an ML Studio checkout" in unsupported.stderr
    )
    report["current_cli_accepts_source_free_root"] = False
    manifest = json.loads((installed / "runtime.json").read_text())
    executable = installed / manifest["cli"]["path"]
    original = executable.read_bytes()
    executable.write_bytes(original + b"corrupt")
    corrupt = subprocess.run(
        [node, wrapper, "--version"],
        cwd=outside,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert corrupt.returncode != 0 and "integrity check failed" in corrupt.stderr
    executable.write_bytes(original)
    report["corrupted_cli_rejected"] = True

    def request(path, data=None, method=None):
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(
            "http://127.0.0.1:18000/api/v1" + path,
            body,
            headers={
                "Content-Type": "application/json",
                "Origin": "http://127.0.0.1:13000",
            },
            method=method,
        )
        with urllib.request.urlopen(req, timeout=15) as response:
            return json.load(response)

    def wait(url):
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if any(child.poll() is not None for child, _owner in processes):
                raise RuntimeError("Disposable server exited; inspect retained logs")
            try:
                with urllib.request.urlopen(url, timeout=1) as response:
                    if response.status == 200:
                        return
            except (OSError, urllib.error.URLError):
                time.sleep(0.1)
        raise RuntimeError(
            "Disposable server did not become ready; inspect retained logs"
        )

    processes = []
    logs = []

    def start():
        started = time.perf_counter()
        for name, command, cwd, settings in [
            (
                "backend",
                [
                    python,
                    "-I",
                    "-m",
                    "uvicorn",
                    "mlstudio.main:create_app",
                    "--factory",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "18000",
                ],
                outside,
                env,
            ),
            (
                "frontend",
                [node, app / "frontend/server.js"],
                outside,
                {**env, "PORT": "13000", "HOSTNAME": "127.0.0.1"},
            ),
        ]:
            log = (work / f"{name}.log").open("ab")
            logs.append(log)
            child = subprocess.Popen(
                [str(p) for p in command],
                cwd=cwd,
                env=settings,
                stdout=log,
                stderr=log,
                stdin=subprocess.DEVNULL,
            )
            try:
                owner = psutil.Process(child.pid)
            except psutil.NoSuchProcess:
                owner = None
            processes.append((child, owner))
        wait("http://127.0.0.1:18000/api/v1/health")
        wait("http://127.0.0.1:13000")
        return round(time.perf_counter() - started, 3)

    def stop():
        stop_owned(processes)
        processes.clear()
        for log in logs:
            log.close()
        logs.clear()

    try:
        print("Starting relocated application and synthetic Run", flush=True)
        report["first_process_start_seconds"] = start()
        with urllib.request.urlopen("http://127.0.0.1:13000") as response:
            html = response.read().decode()
        assets = re.findall(r'(?:src|href)="([^" ]+\.(?:js|css)(?:\?[^" ]*)?)"', html)
        for path in assets + ["/monaco/assets/editor.worker.js"]:
            with urllib.request.urlopen("http://127.0.0.1:13000" + path) as response:
                assert response.status == 200 and response.read(1)
        report["frontend_assets_checked"] = len(assets) + 1
        project = request(
            "/projects",
            {
                "name": "Distribution spike",
                "problem_statement": "Synthetic only",
                "ml_objective": "binary_classification",
            },
        )
        base = "/projects/" + project["id"]
        raw = (
            "x,label\n"
            + "\n".join(f"{i},{'yes' if i % 2 else 'no'}" for i in range(40))
            + "\n"
        ).encode()
        boundary = "mlstudio-spike-boundary"
        body = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="synthetic.csv"\r\nContent-Type: text/csv\r\n\r\n'.encode()
            + raw
            + f"\r\n--{boundary}--\r\n".encode()
        )
        req = urllib.request.Request(
            "http://127.0.0.1:18000/api/v1" + base + "/dataset",
            body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Origin": "http://127.0.0.1:13000",
            },
        )
        with urllib.request.urlopen(req) as response:
            dataset = json.load(response)
        request(
            base + "/dataset",
            {
                "dataset_id": dataset["id"],
                "revision": dataset["revision"],
                "target_column": "label",
                "semantic_overrides": {"x": "continuous"},
            },
            "PATCH",
        )
        state = request(base + "/pipeline")
        ir = state["ir"]
        ir["target"]["positive_class"] = {"value_type": "string", "value": "yes"}
        ir.update(model={"type": "logistic_regression"}, split={})
        request(base + "/pipeline", {"revision": state["revision"], "ir": ir}, "PATCH")
        code = request(base + "/code")
        assert code["ready"], code["issues"]
        run_id = request(
            base + "/runs",
            {
                "request_id": str(uuid.uuid4()),
                "expected_revision": code["revision"],
                "expected_source_sha256": code["source_sha256"],
                "expected_plan_sha256": code["plan_sha256"],
            },
        )["id"]
        deadline = time.monotonic() + 90
        while True:
            result = request(base + "/runs/" + run_id)
            assert result["state"] != "FAILED", result.get("failure")
            if (
                result["state"] == "SUCCEEDED"
                and result["tracking_status"] == "SYNCHRONIZED"
            ):
                break
            assert time.monotonic() < deadline, "Synthetic Run/tracking deadline"
            time.sleep(0.2)
        directory = home / "projects" / project["id"] / "runs" / run_id
        assert (directory / "generated_run.py").read_bytes() == code["source"].encode()
        loader = outside / "inference.py"
        loader.write_text(
            "import importlib.util,sys,joblib,pandas as pd\n"
            "class BlockBackend:\n"
            " def find_spec(self,fullname,path=None,target=None):\n"
            "  if fullname.startswith('mlstudio'):raise ImportError('backend imports disabled')\n"
            "sys.meta_path.insert(0,BlockBackend())\n"
            "spec=importlib.util.spec_from_file_location('frozen',sys.argv[1]);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)\n"
            "model=joblib.load(sys.argv[2]);assert len(model.predict(pd.DataFrame({'x':[1,2]})))==2\n",
            encoding="utf-8",
        )
        run(
            [
                python,
                "-I",
                loader,
                directory / "generated_run.py",
                directory / "model.joblib",
            ],
            outside,
            env,
        )
        report["synthetic_run"] = {
            "state": result["state"],
            "tracking": result["tracking_status"],
            "source_sha256": code["source_sha256"],
        }
        stop()
        report["warm_process_start_seconds"] = start()
        assert request(base)["id"] == project["id"]
    finally:
        stop()
    sentinel = hashlib.sha256((directory / "model.joblib").read_bytes()).hexdigest()
    run(
        [
            node,
            npm,
            "uninstall",
            "--prefix",
            consumer,
            "--offline",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            "@ml-studio/distribution-poc",
        ],
        outside,
        env,
    )
    assert (
        hashlib.sha256((directory / "model.joblib").read_bytes()).hexdigest()
        == sentinel
    )
    report.update(
        npm_package_bytes=tarball.stat().st_size,
        npm_staged_bytes=size(stage),
        frontend_bytes=size(app / "frontend"),
        frontend_zip_bytes=archive(app / "frontend", work / "frontend.zip"),
        backend_env_bytes=size(outside / "env"),
        backend_wheel_bytes=wheel.stat().st_size,
        user_data_outside_package=True,
        uninstall_preserves_data=True,
        inference_backend_imports_disabled=True,
        npm_bin_shim_verified=True,
        backend_env_zip_bytes=archive(
            outside / "env", work / "backend-env-footprint.zip"
        ),
    )
    (work / "results.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, indent=2), flush=True)


if __name__ == "__main__":
    main()
