"""Real Rust-only managed provisioning/recovery acceptance using Commit03 artifacts.

The Python harness orchestrates tests; the provisioner gets no Python/Git/Cargo/npm
on PATH and never imports these build scripts. Disposable state/data only.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import packaged_smoke as prior


def descriptor(artifacts, destination, manifest=None, development=True):
    source = manifest or artifacts / "release.json"
    data = source.read_bytes()
    release = json.loads(data)
    value = {
        "schema_version": 1,
        "application_version": release["application_version"],
        "target": release["target"],
        "manifest": {
            "location": str(source),
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        },
        "artifact_base": str(artifacts),
        "allowed_hosts": [],
        "development": development,
    }
    destination.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    return value


class ManagedHarness(prior.Harness):
    def __init__(self, binary, node, directory, trust):
        super().__init__(binary, directory / "unused-system-python", node, directory)
        self.trust = trust
        self.offline = False
        self.env["PATH"] = str(directory / "tools")
        self.env["GIT_PYTHON_REFRESH"] = "quiet"
        for key in ("NODE_OPTIONS", "NODE_PATH"):
            self.env.pop(key, None)
        for tool in ("python", "python3", "git", "cargo", "npm"):
            prior.require(
                shutil.which(tool, path=self.env["PATH"]) is None,
                f"Unexpected developer prerequisite on restricted PATH: {tool}",
            )

    def command(self, *args, python=None):
        return [
            str(self.binary),
            "--managed",
            "0.6.0",
            "--trust-file",
            str(self.trust),
            "--development",
            "--node",
            str(self.node),
            "--home",
            str(self.home),
            *(["--offline"] if self.offline else []),
            *args,
        ]

    def selection(self):
        record = json.loads((self.state / "installation.json").read_text(encoding="utf-8"))
        self.root = Path(record["repo"])
        self.python = (
            self.root / "env" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        )
        return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--keep", action="store_true")
    parser.add_argument(
        "--resume", type=Path, help="Reuse a retained successful smoke installation"
    )
    args = parser.parse_args()
    source = args.artifacts.resolve(strict=True)
    release = json.loads((source / "release.json").read_text(encoding="utf-8"))
    prior.ports_closed()
    node = Path(shutil.which("node")).resolve(strict=True)
    directory = (
        args.resume.resolve(strict=True)
        if args.resume
        else Path(tempfile.mkdtemp(prefix="mlstudio-managed-smoke-")).resolve()
    )
    prior.require(
        directory.parent == Path(tempfile.gettempdir()).resolve()
        and directory.name.startswith("mlstudio-managed-smoke-"),
        "Unsafe smoke directory",
    )
    if args.resume:
        prior.require(
            (directory / "cold-metrics.json").is_file()
            and (directory / "state/packaged-v1/installation.json").is_file(),
            "Resume requires retained successful provisioning evidence",
        )
        hidden = directory / "artifacts-unavailable"
        if hidden.exists() and not (directory / "artifacts").exists():
            hidden.rename(directory / "artifacts")
        prior.require(
            (directory / "artifacts/release.json").read_bytes()
            == (source / "release.json").read_bytes(),
            "Resume artifact identity differs",
        )
    print("Managed acceptance evidence:", directory, flush=True)
    tools = directory / "tools"
    tools.mkdir(exist_ok=True)
    binary = tools / ("mls.exe" if os.name == "nt" else "mls")
    shutil.copyfile(args.binary.resolve(strict=True), binary)
    binary.chmod(0o755)
    artifacts = directory / "artifacts"
    artifacts.mkdir(exist_ok=True)
    if not args.resume:
        for name in ["release.json", *(r["filename"] for r in release["artifacts"])]:
            shutil.copyfile(source / name, artifacts / name)
    trust = directory / "trust.json"
    descriptor(artifacts, trust)
    harness = ManagedHarness(binary, node, directory, trust)
    report = {
        "target": release["target"],
        "source_revision": release["source_revision"],
        "source_sha256": release["source_sha256"],
        "release_sha256": hashlib.sha256((source / "release.json").read_bytes()).hexdigest(),
        "host": os.name,
        "developer_tools_on_production_path": False,
        "source_kind": "local artifacts (not network performance)",
    }
    started = time.monotonic()
    try:
        registry = harness.state / "installation.json"
        before_rejection = registry.read_bytes() if registry.exists() else None
        # Dirty candidates cannot cross the production path even with their correct digest.
        production = directory / "production-trust.json"
        negative = dict(release)
        negative["source_dirty"] = True
        negative_path = directory / "negative-dirty-release.json"
        negative_path.write_text(json.dumps(negative) + "\n", encoding="utf-8")
        descriptor(artifacts, production, manifest=negative_path, development=False)
        command = harness.command("install")
        command.remove("--development")
        command[command.index("--trust-file") + 1] = str(production)
        result = subprocess.run(
            command,
            cwd=directory,
            env=harness.env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        prior.require(result.returncode != 0, "Production accepted dirty development candidate")
        prior.require(
            (registry.read_bytes() if registry.exists() else None) == before_rejection,
            "Rejected candidate selected runtime",
        )
        begin = time.monotonic()
        if not args.resume:
            harness.run("install", timeout=900)
            (directory / "cold-metrics.json").write_bytes(
                (directory / "state/managed-dev-v1/last-operation.json").read_bytes()
            )
            report["first_local_provision_seconds"] = time.monotonic() - begin
        first = harness.selection()
        report["cold_metrics"] = json.loads((directory / "cold-metrics.json").read_text())
        if args.resume:
            report["resumed_after_cold_install"] = True
            report["first_local_provision_seconds"] = report["cold_metrics"]["timings"][
                "total_seconds"
            ]
        original_root = harness.root
        original_ready = (original_root / "ready.json").read_bytes()
        registry = harness.state / "installation.json"
        original_selection = registry.read_bytes()
        begin = time.monotonic()
        harness.run("install", timeout=300)
        report["cached_install_seconds"] = time.monotonic() - begin
        prior.require(
            registry.read_bytes() == original_selection,
            "Idempotent install changed selection",
        )
        report["provision_metrics"] = json.loads(
            (directory / "state/managed-dev-v1/last-operation.json").read_text()
        )
        harness.run("doctor", timeout=300)
        begin = time.monotonic()
        harness.start("managed", timeout=300)
        report["first_application_readiness_seconds"] = time.monotonic() - begin
        harness.run("install", succeeds=False)
        report["frontend_assets"] = prior.assets()
        base, model, result = prior.training(harness)
        digest = hashlib.sha256(model.read_bytes()).hexdigest()
        harness.abort()
        prior.require(
            (original_root / "ready.json").read_bytes() == original_ready,
            "Ready metadata mutated by execution",
        )
        hidden = directory / "artifacts-unavailable"
        artifacts.rename(hidden)
        harness.offline = True
        begin = time.monotonic()
        harness.start("offline", timeout=300)
        report["offline_application_readiness_seconds"] = time.monotonic() - begin
        prior.require(prior.request(base)["id"] == base.rsplit("/", 1)[1], "Project lost offline")
        prior.require(
            hashlib.sha256(model.read_bytes()).hexdigest() == digest,
            "Model changed offline",
        )
        harness.interrupt()
        hidden.rename(artifacts)
        # New trusted development content identity exercises failed replacement without
        # altering original archived artifacts, code or immutable Run evidence.
        variant = dict(release)
        variant["source_sha256"] = hashlib.sha256(b"recovery-test-content-identity").hexdigest()
        variant_path = directory / "recovery-release.json"
        variant_path.write_text(json.dumps(variant, indent=2) + "\n", encoding="utf-8")
        descriptor(artifacts, trust, manifest=variant_path)
        harness.env["MLS_PROVISION_FAIL_STAGE"] = "promoting"
        harness.run("install", succeeds=False, timeout=900)
        harness.env.pop("MLS_PROVISION_FAIL_STAGE")
        prior.require(
            registry.read_bytes() == original_selection,
            "Failed replacement changed previous selection",
        )
        prior.require(original_root.is_dir(), "Previous runtime removed")
        prior.require(
            hashlib.sha256(model.read_bytes()).hexdigest() == digest,
            "Failed replacement changed model",
        )
        # A real killed process, not just an error return, verifies stale OS lock recovery.
        harness.env["MLS_PROVISION_PAUSE_STAGE"] = "preparing_env"
        with (directory / "interrupted-install.log").open("wb") as output:
            process = subprocess.Popen(
                harness.command("install"),
                cwd=directory,
                env=harness.env,
                stdout=output,
                stderr=subprocess.STDOUT,
            )
            try:
                root = directory / "state/managed-dev-v1/releases/0.6.0" / release["target"]
                variant_id = hashlib.sha256(variant_path.read_bytes()).hexdigest()
                deadline = time.monotonic() + 180
                paused = None
                while paused is None:
                    prior.require(
                        process.poll() is None,
                        "Interrupted-install fixture exited too early",
                    )
                    for path in (root / variant_id[:20]).glob("*/journal.json"):
                        journal = json.loads(path.read_text())
                        if journal["phase"] == "preparing_env":
                            paused = path.parent
                            break
                    prior.require(
                        time.monotonic() < deadline,
                        "Provisioning pause deadline exceeded",
                    )
                    time.sleep(0.1)
                harness.run("install", succeeds=False)
                process.kill()  # Exact owned Popen handle, paused before Python child creation.
                process.wait(timeout=15)
                prior.require(
                    not (paused / "ready.json").exists(),
                    "Interrupted attempt became ready",
                )
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=15)
        harness.env.pop("MLS_PROVISION_PAUSE_STAGE")
        prior.require(
            registry.read_bytes() == original_selection,
            "Interrupted install changed selection",
        )
        begin = time.monotonic()
        harness.run("install", timeout=900)
        report["interrupted_retry_seconds"] = time.monotonic() - begin
        replacement = harness.selection()
        prior.require(
            replacement["repo"] != first["repo"],
            "Recovery did not use a new final environment path",
        )
        prior.require(original_root.exists(), "Recovery deleted historical runtime")
        harness.start("recovered-offline", timeout=300)
        prior.require(
            prior.request(base)["id"] == base.rsplit("/", 1)[1],
            "Recovered runtime lost Project",
        )
        prior.require(
            hashlib.sha256(model.read_bytes()).hexdigest() == digest,
            "Recovery changed historical model",
        )
        harness.abort()
        report.update(
            status="passed",
            training=result["state"],
            mlflow=result["tracking_status"],
            fresh_inference=True,
            restart_persistence=True,
            production_rejection=True,
            idempotency=True,
            failed_promotion_preserved_selection=True,
            real_process_interruption=True,
            stale_lock_recovery=True,
            historical_runtime_preserved=True,
            total_seconds=time.monotonic() - started,
            runtime_logical_bytes=sum(
                p.stat().st_size for p in harness.root.rglob("*") if p.is_file()
            ),
            cache_logical_bytes=sum(
                p.stat().st_size
                for p in (directory / "state/managed-dev-v1/downloads").rglob("*")
                if p.is_file()
            ),
        )
        print(json.dumps(report, indent=2), flush=True)
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    finally:
        harness.cleanup()
    if not args.keep:
        prior.require(
            directory.parent == Path(tempfile.gettempdir()).resolve()
            and directory.name.startswith("mlstudio-managed-smoke-"),
            "Unsafe cleanup target",
        )
        shutil.rmtree(directory)


if __name__ == "__main__":
    main()
