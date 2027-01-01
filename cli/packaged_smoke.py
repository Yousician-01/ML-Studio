"""Exercise a prepared source-free application through the real Rust CLI only.

Run with the backend development Python (psutil is required), supplying a freshly
built --binary and Commit 01's --prepared-runtime. That directory must retain its
probe-owner.json marker, naming an existing work directory below cli/target. The
caller must first install the current non-editable backend wheel into its existing
env and remove Commit 01's env-parent Alembic workaround. No build, pip, npm,
environment relocation, or existing user workspace access occurs here.

All new application assets, workspace, state and evidence live in a newly created
OS temporary directory outside the repository. Evidence is retained on failure.
"""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import psutil

REPO = Path(__file__).resolve().parents[1]
API = "http://127.0.0.1:18000/api/v1"
FRONTEND = "http://127.0.0.1:13000"
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def ports_closed():
    for port in (13000, 18000):
        with socket.socket() as connection:
            connection.settimeout(1)
            require(
                connection.connect_ex(("127.0.0.1", port)) != 0,
                f"Port {port} is occupied; no unrelated process will be stopped",
            )


def request(path, data=None, method=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(
        API + path,
        body,
        headers={"Content-Type": "application/json", "Origin": FRONTEND},
        method=method,
    )
    with HTTP.open(req, timeout=15) as response:
        return json.load(response)


def healthy():
    try:
        if request("/health") != {
            "status": "ok",
            "service": "ml-studio-api",
            "database": "ready",
        }:
            return False
        with HTTP.open(FRONTEND, timeout=2) as response:
            return response.status == 200
    except (OSError, ValueError, urllib.error.URLError):
        return False


def validate_prepared(prepared):
    prepared = prepared.resolve(strict=True)
    require(
        prepared.parent == Path(tempfile.gettempdir()).resolve()
        and prepared.name.startswith("mlstudio-v06-runtime-"),
        "--prepared-runtime must be a Commit 01 generated OS temporary directory",
    )
    marker = json.loads((prepared / "probe-owner.json").read_text(encoding="utf-8"))
    require(isinstance(marker, str), "Invalid Commit 01 ownership marker")
    work = Path(marker).resolve(strict=True)
    require(
        work.is_dir()
        and work.is_relative_to((REPO / "cli/target").resolve())
        and work != (REPO / "cli/target").resolve(),
        "Commit 01 marker must name a work directory below this checkout's cli/target",
    )
    python = prepared / "env" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    require(python.is_file(), "Prepared Python environment is missing")
    require(
        not (prepared / "env/Lib/alembic").exists() and not (prepared / "env/lib/alembic").exists(),
        "Remove the verified Commit 01 env-parent Alembic workaround before testing",
    )
    require(
        (prepared / "application/frontend/server.js").is_file(),
        "Prepared standalone frontend is missing",
    )
    return prepared, python


def manifest():
    operating_system = {"Windows": "windows", "Linux": "linux", "Darwin": "macos"}[
        platform.system()
    ]
    architecture = {
        "amd64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "aarch64",
        "aarch64": "aarch64",
    }[platform.machine().lower()]
    return {
        "schema_version": 1,
        "application_version": "0.6.0",
        "os": operating_system,
        "arch": architecture,
        "python": {
            "executable": "env/Scripts/python.exe" if os.name == "nt" else "env/bin/python",
            "version": "3.14.2",
        },
        "node_major": 24,
        "backend": {
            "version": "0.2.0",
            "factory": "mlstudio.main:create_app",
            "resources": "app/backend",
            "port": 18000,
        },
        "frontend": {
            "version": "0.2.0",
            "entry": "app/frontend/server.js",
            "port": 13000,
            "api_base_url": API,
        },
        "control": {
            "bridge": "app/cli/bridge.py",
            "node_signals": "app/cli/node-signals.cjs",
        },
    }


def stage(prepared, root):
    shutil.copytree(
        REPO / "backend/alembic",
        root / "app/backend/alembic",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copyfile(REPO / "backend/alembic.ini", root / "app/backend/alembic.ini")
    (root / "app/cli").mkdir()
    for name in ("bridge.py", "node-signals.cjs"):
        shutil.copyfile(REPO / "cli" / name, root / "app/cli" / name)
    shutil.copytree(prepared / "application/frontend", root / "app/frontend")
    require(not (root / "app/frontend/src").exists(), "Frontend source was staged")
    (root / "manifest.json").write_text(json.dumps(manifest(), indent=2) + "\n", encoding="utf-8")


class Harness:
    def __init__(self, binary, python, node, directory):
        self.binary, self.python, self.node = binary, python, node
        self.directory = directory
        self.root = directory / "application"
        self.home = directory / "workspace"
        self.state = directory / "state/packaged-v1"
        self.process = None
        self.log = None
        self.owned = {}
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("MLSTUDIO_", "MLS_", "MLFLOW_"))
            and key not in {"PYTHONPATH", "PYTHONHOME", "NEXT_PUBLIC_API_BASE_URL"}
        }
        self.env.update(
            MLS_STATE_HOME=str(directory / "state"),
            MLSTUDIO_HOME=str(self.home),
            MLSTUDIO_DATABASE_URL="sqlite+pysqlite:///" + (self.home / "mlstudio.db").as_posix(),
            MLSTUDIO_CODE_EXECUTION_ENABLED="false",
            MLSTUDIO_ENVIRONMENT="production",
            MLSTUDIO_API_PREFIX="/api/v1",
            MLSTUDIO_CORS_ORIGINS=json.dumps([FRONTEND]),
            NEXT_TELEMETRY_DISABLED="1",
            MLFLOW_DISABLE_TELEMETRY="true",
            MLFLOW_DISABLE_AGENT_HINT="1",
            PYTHONUTF8="1",
        )
        self.command_number = 0

    def command(self, *args, python=None):
        return [
            str(self.binary),
            "--runtime-root",
            str(self.root),
            "--python",
            str(python or self.python),
            "--node",
            str(self.node),
            "--home",
            str(self.home),
            *args,
        ]

    def run(self, *args, succeeds=True, python=None, timeout=120):
        self.command_number += 1
        print("mls " + " ".join(args), flush=True)
        result = subprocess.run(
            self.command(*args, python=python),
            cwd=self.directory,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
            check=False,
        )
        (self.directory / f"command-{self.command_number:02d}-{args[-1]}.log").write_text(
            result.stdout, encoding="utf-8"
        )
        print(result.stdout, end="", flush=True)
        require(
            (result.returncode == 0) == succeeds,
            f"Unexpected exit {result.returncode}: {args}",
        )
        return result.stdout

    def remember(self, process):
        try:
            self.owned[(process.pid, process.create_time())] = process
            for child in process.children(recursive=True):
                self.owned[(child.pid, child.create_time())] = child
        except psutil.NoSuchProcess:
            pass

    def capture_session(self):
        session_path = self.state / "session.json"
        if not session_path.exists():
            return
        session = json.loads(session_path.read_text(encoding="utf-8"))
        (self.directory / "last-session.json").write_text(
            json.dumps(session, indent=2), encoding="utf-8"
        )
        for key in ("supervisor", "backend", "frontend"):
            identity = session.get(key)
            if not identity:
                continue
            try:
                process = psutil.Process(identity["pid"])
                # Rust sysinfo records Unix seconds; psutil retains subsecond time.
                require(
                    int(process.create_time()) == identity["started"],
                    f"Reused {key} PID",
                )
                require(
                    Path(process.exe()).resolve() == Path(identity["exe"]).resolve(),
                    f"Wrong {key} executable",
                )
                self.remember(process)
            except psutil.NoSuchProcess:
                pass

    def start(self, label, timeout=120):
        ports_closed()
        self.log = (self.directory / f"supervisor-{label}.log").open("wb")
        self.process = subprocess.Popen(
            self.command("start"),
            cwd=self.directory,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=self.log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        self.remember(psutil.Process(self.process.pid))
        deadline = time.monotonic() + timeout
        while True:
            self.capture_session()
            require(
                self.process.poll() is None,
                "Rust supervisor exited before readiness; inspect logs",
            )
            if healthy():
                status = self.run("status")
                if "Session: running" in status:
                    require(
                        status.count("owned_alive=true, healthy=true") == 2,
                        "Status did not verify both owned servers",
                    )
                    break
            require(time.monotonic() < deadline, f"Two-server readiness exceeded {timeout} seconds")
            time.sleep(0.25)
        self.capture_session()

    def stopped(self):
        require(self.process.wait(timeout=45) == 0, "Supervisor failed during shutdown")
        if self.log:
            self.log.close()
            self.log = None
        deadline = time.monotonic() + 10
        while True:
            alive = [
                p
                for p in self.owned.values()
                if p.is_running() and p.status() != psutil.STATUS_ZOMBIE
            ]
            if not alive:
                break
            require(
                time.monotonic() < deadline,
                f"Owned processes remain: {[p.pid for p in alive]}",
            )
            time.sleep(0.1)
        ports_closed()
        self.process = None

    def abort(self):
        self.capture_session()
        self.run("abort", timeout=45)
        self.stopped()

    def interrupt(self):
        self.capture_session()
        # CTRL_BREAK targets only this CREATE_NEW_PROCESS_GROUP supervisor. Its
        # children have their own groups and the Rust supervisor owns shutdown.
        self.process.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
        self.stopped()

    def cleanup(self):
        if self.process is None:
            return
        try:
            self.capture_session()
            if self.process.poll() is None:
                self.run("abort", timeout=45)
                self.process.wait(timeout=45)
        finally:
            # Only captured supervisor/session identities and their descendants;
            # psutil Process objects check creation identity before signaling.
            for process in list(self.owned.values()):
                self.remember(process)
            for process in reversed(list(self.owned.values())):
                try:
                    if process.is_running():
                        process.terminate()
                except psutil.NoSuchProcess:
                    pass
            _, alive = psutil.wait_procs(list(self.owned.values()), timeout=5)
            for process in alive:
                try:
                    process.kill()
                except psutil.NoSuchProcess:
                    pass
            _, remaining = psutil.wait_procs(alive, timeout=5)
            if self.log:
                self.log.close()
                self.log = None
            require(not remaining, "Owned descendants survived fallback cleanup")


def assets():
    for endpoint in ("/__controller/presence", "/__controller/infrastructure/idle"):
        try:
            HTTP.open(FRONTEND + endpoint, timeout=5).close()
        except urllib.error.HTTPError as error:
            require(
                error.code == 404, "Local application must not expose playground control routes"
            )
        else:
            raise RuntimeError("Local application exposed a playground control route")

    with HTTP.open(FRONTEND, timeout=15) as response:
        html = response.read().decode()
    paths = re.findall(r'(?:src|href)="([^" ]+\.(?:js|css)(?:\?[^" ]*)?)"', html)
    require(any(".js" in p for p in paths), "No frontend JS assets in HTML")
    require(any(".css" in p for p in paths), "No frontend CSS assets in HTML")
    api_binding_found = False
    for path in paths + ["/monaco/assets/editor.worker.js", "/monaco/LICENSE"]:
        require(
            path.startswith("/") and not path.startswith("//"),
            "Unexpected external asset",
        )
        with HTTP.open(FRONTEND + path, timeout=15) as response:
            content = response.read()
            require(response.status == 200 and content, f"Empty/missing asset {path}")
            if ".js" in path and API.encode() in content:
                api_binding_found = True
    require(api_binding_found, "Standalone frontend lost its local backend API binding")
    return len(paths) + 2


def training(harness):
    project = request(
        "/projects",
        {
            "name": "Packaged CLI smoke",
            "problem_statement": "Synthetic only",
            "ml_objective": "binary_classification",
        },
    )
    base = "/projects/" + project["id"]
    raw = (
        "x,label\n" + "\n".join(f"{i},{'yes' if i % 2 else 'no'}" for i in range(40)) + "\n"
    ).encode()
    boundary = "mlstudio-packaged-smoke"
    body = (
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            'filename="synthetic.csv"\r\nContent-Type: text/csv\r\n\r\n'
        ).encode()
        + raw
        + f"\r\n--{boundary}--\r\n".encode()
    )
    upload = urllib.request.Request(
        API + base + "/dataset",
        body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Origin": FRONTEND,
        },
    )
    with HTTP.open(upload, timeout=15) as response:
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
    require(code["ready"], f"Generated code not ready: {code['issues']}")
    run_id = request(
        base + "/runs",
        {
            "request_id": str(uuid.uuid4()),
            "expected_revision": code["revision"],
            "expected_source_sha256": code["source_sha256"],
            "expected_plan_sha256": code["plan_sha256"],
        },
    )["id"]
    deadline = time.monotonic() + 120
    while True:
        result = request(base + "/runs/" + run_id)
        require(result["state"] != "FAILED", str(result.get("failure")))
        if result["state"] == "SUCCEEDED" and result["tracking_status"] == "SYNCHRONIZED":
            break
        require(time.monotonic() < deadline, "Synthetic Run/MLflow deadline exceeded")
        harness.capture_session()
        time.sleep(0.2)
    directory = harness.home / "projects" / project["id"] / "runs" / run_id
    require(
        (directory / "generated_run.py").read_bytes() == code["source"].encode(),
        "Frozen Run source differs from generated code",
    )
    loader = harness.directory / "inference.py"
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
    with (harness.directory / "inference.log").open("wb") as output:
        subprocess.run(
            [
                str(harness.python),
                "-I",
                "-B",
                str(loader),
                str(directory / "generated_run.py"),
                str(directory / "model.joblib"),
            ],
            cwd=harness.directory,
            env=harness.env,
            stdout=output,
            stderr=subprocess.STDOUT,
            check=True,
            timeout=45,
        )
    return base, directory / "model.joblib", result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--prepared-runtime", type=Path, required=True)
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    prepared, python = validate_prepared(args.prepared_runtime)
    node_name = shutil.which("node")
    require(node_name, "Node 24 is required")
    node = Path(node_name).resolve(strict=True)
    ports_closed()
    directory = Path(tempfile.mkdtemp(prefix="mlstudio-packaged-smoke-")).resolve()
    require(
        not directory.is_relative_to(REPO),
        "Smoke application must be outside the repository",
    )
    print(f"Evidence directory (retained on failure): {directory}", flush=True)
    harness = Harness(binary, python, node, directory)
    report = {
        "platform": platform.platform(),
        "prepared_runtime": str(prepared),
        "external_python": str(python),
    }
    try:
        stage(prepared, harness.root)
        module = subprocess.check_output(
            [str(python), "-I", "-c", "import mlstudio; print(mlstudio.__file__)"],
            cwd=directory,
            env=harness.env,
            text=True,
        ).strip()
        require(
            Path(module).resolve().is_relative_to((prepared / "env").resolve()),
            "Backend is not installed into the prepared environment",
        )
        harness.run("install", python=directory / "missing-python", succeeds=False)
        bridge = harness.root / "app/cli/bridge.py"
        bridge.rename(bridge.with_suffix(".missing"))
        try:
            harness.run("install", succeeds=False)
        finally:
            bridge.with_suffix(".missing").rename(bridge)
        harness.run("install")
        records = {
            name: (harness.state / name).read_bytes()
            for name in ("config.json", "installation.json")
        }
        harness.run("install")
        require(
            all((harness.state / name).read_bytes() == value for name, value in records.items()),
            "Repeated registration unnecessarily rewrote state records",
        )
        harness.run("doctor")
        harness.start("first")
        report["frontend_assets_checked"] = assets()
        harness.run("logs")
        base, model, result = training(harness)
        digest = hashlib.sha256(model.read_bytes()).hexdigest()
        harness.abort()
        harness.run("status")
        harness.run("abort")
        harness.start("restart")
        require(request(base)["id"] == base.rsplit("/", 1)[1], "Project lost after restart")
        harness.interrupt()
        database = harness.home / "mlstudio.db"
        retained = database.with_suffix(".retained")
        database.rename(retained)
        try:
            harness.run("install", succeeds=False)
            require(not database.exists(), "Registration recreated a missing existing database")
        finally:
            retained.rename(database)
        old_root = harness.root
        harness.root = directory / "relocated-application"
        shutil.copytree(old_root, harness.root)
        # Asset relocation only: external Python stays at its final original path.
        require(
            old_root.resolve().parent == directory,
            "Refusing asset removal outside generated smoke directory",
        )
        shutil.rmtree(old_root)
        harness.run("start", succeeds=False)
        harness.run("install")
        require(harness.state.is_dir(), "Relocation changed packaged state identity")
        harness.start("relocated")
        require(
            request(base)["id"] == base.rsplit("/", 1)[1],
            "Project lost after relocation",
        )
        require(
            hashlib.sha256(model.read_bytes()).hexdigest() == digest,
            "Saved model changed after relocation",
        )
        assets()
        harness.abort()
        harness.run("doctor")
        report.update(
            synthetic_run=result["state"],
            mlflow=result["tracking_status"],
            frozen_source_and_fresh_inference=True,
            restart_persistence=True,
            asset_relocation=True,
            ctrl_signal_shutdown=True,
            owned_process_cleanup=True,
        )
        (directory / "results.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )
        print(json.dumps(report, indent=2), flush=True)
    finally:
        harness.cleanup()
    require(
        directory.parent == Path(tempfile.gettempdir()).resolve()
        and directory.name.startswith("mlstudio-packaged-smoke-"),
        "Refusing cleanup outside generated temporary directory",
    )
    shutil.rmtree(directory)
    print(
        "Packaged CLI smoke passed: real Rust lifecycle, HTTP/assets, training/MLflow/inference, "
        "persistence, relocation, abort and foreground signal."
    )


if __name__ == "__main__":
    main()
