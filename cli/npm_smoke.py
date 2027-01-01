"""Native npm tarball acceptance; disposable prefix/state/workspace, real Rust servers.

Build a fresh candidate first, then run:
python cli/npm_smoke.py --artifacts <fresh-candidate> --report <ignored-report.json>
No production descriptors, endpoints or publication are created.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

import packaged_smoke as prior

ROOT = Path(__file__).resolve().parents[1]


def command(argv, cwd, env=None):
    result = subprocess.run(
        [str(a) for a in argv],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            f"Command failed ({result.returncode}): {argv[0]}\n{result.stdout}\n{result.stderr}"
        )
    return result.stdout


class NpmHarness(prior.Harness):
    def __init__(self, node, directory, entry, development=True):
        super().__init__(
            directory / "not-a-direct-binary", directory / "no-system-python", node, directory
        )
        self.entry = entry
        self.development = development
        self.offline = False
        self.env["PATH"] = str(directory / "empty-tools")
        self.env["GIT_PYTHON_REFRESH"] = "quiet"
        for key in ("NODE_OPTIONS", "NODE_PATH"):
            self.env.pop(key, None)
        for tool in ("git", "rustc", "python", "python3", "docker", "npm"):
            prior.require(
                shutil.which(tool, path=self.env["PATH"]) is None,
                f"Developer tool leaked onto PATH: {tool}",
            )

    def command(self, *args, python=None):
        return [
            str(self.node),
            str(self.entry),
            *(["--development"] if self.development else []),
            "--home",
            str(self.home),
            *(["--offline"] if self.offline else []),
            *args,
        ]

    def selection(self):
        selected = json.loads((self.state / "installation.json").read_text(encoding="utf-8"))
        self.root = Path(selected["repo"])
        self.python = (
            self.root / "env" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        )
        return selected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument(
        "--production-trust",
        type=Path,
        help="Post-upload HTTPS acceptance with an independently approved production descriptor",
    )
    parser.add_argument(
        "--resume", type=Path, help="Reuse only this harness's retained disposable evidence"
    )
    args = parser.parse_args()
    prior.ports_closed()
    directory = (
        args.resume.resolve(strict=True)
        if args.resume
        else Path(tempfile.mkdtemp(prefix="mlstudio-npm-smoke- ")).resolve()
    )
    prior.require(
        directory.parent == Path(tempfile.gettempdir()).resolve()
        and directory.name.startswith("mlstudio-npm-smoke-"),
        "Unsafe resume directory",
    )
    print("npm acceptance evidence:", directory, flush=True)
    node = Path(shutil.which("node")).resolve(strict=True)
    spec = importlib.util.spec_from_file_location(
        "artifact_build", ROOT / "scripts/distribution/build.py"
    )
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    npm = [node, build.npm(node)]
    prefix = directory / "npm prefix"
    package = prefix / "node_modules/@ml-studio/cli"
    stage = directory / "package stage"
    release = json.loads((args.artifacts / "release.json").read_text(encoding="utf-8"))
    if args.resume:
        tarballs = list(stage.glob("*.tgz"))
        prior.require(len(tarballs) == 1, "Resume needs one retained tarball")
        tarball = tarballs[0]
    else:
        command(
            [
                os.sys.executable,
                "-B",
                ROOT / "scripts/distribution/npm_package.py",
                "--output",
                stage,
                *([] if args.production_trust else ["--development-fixture"]),
                "--candidate",
                release["target"],
                args.artifacts.resolve(),
                args.production_trust.resolve() if args.production_trust else "-",
            ],
            ROOT,
        )
        packed = json.loads(command([*npm, "pack", "--json"], stage))[0]
        tarball = stage / packed["filename"]
    with tarfile.open(tarball) as bundle:
        files = bundle.getmembers()
        names = [m.name for m in files]
        prior.require(
            all(m.isfile() or m.isdir() for m in files), "Tarball contains links/special files"
        )
        prior.require(
            all(n.startswith("package/") and ".." not in n.split("/") for n in names),
            "Unsafe tarball path",
        )
        forbidden = {"node_modules", "tests", "target", ".git", ".env", "work", ".next"}
        prior.require(
            not any(
                forbidden.intersection(n.split("/")) or n.endswith((".db", ".sqlite", ".pyc"))
                for n in names
            ),
            "Development or application data leaked into tarball",
        )
        entry = bundle.getmember("package/bin/mls.cjs")
        # Windows has no POSIX execute bit. npm creates native .cmd/.ps1 shims;
        # native Unix acceptance must additionally verify tar executable mode.
        prior.require(os.name == "nt" or entry.mode & 0o111, "npm bin is not executable")
        prior.require(
            bundle.extractfile(entry).read().startswith(b"#!/usr/bin/env node\n"),
            "Invalid npm executable shebang",
        )
        metadata = json.load(bundle.extractfile("package/package.json"))
        prior.require(
            metadata["private"]
            and not any(k in metadata["scripts"] for k in ("install", "preinstall", "postinstall")),
            "Package publication/install hooks unsafe",
        )
    command(
        [*npm, "install", "--prefix", prefix, tarball, "--offline", "--no-audit", "--no-fund"],
        directory,
    )
    shim = prefix / "node_modules/.bin" / ("mls.cmd" if os.name == "nt" else "mls")
    prior.require(shim.exists(), "npm did not install the executable shim")
    wrapper = package / "bin/mls.cjs"
    catalog = json.loads((package / "release.json").read_text())
    development = args.production_trust is None
    prior.require(
        catalog["mode"] == ("development" if development else "production"),
        "Acceptance package mode differs from requested mode",
    )
    harness = NpmHarness(node, directory, wrapper, development=development)
    report = dict(
        platform=release["target"],
        mode="development" if development else "production",
        source_revision=release["source_revision"],
        source_dirty=release["source_dirty"],
        source_sha256=release["source_sha256"],
        release_sha256=hashlib.sha256((args.artifacts / "release.json").read_bytes()).hexdigest(),
        developer_tools_required=False,
        tarball_files=len(files),
        tarball_bytes=tarball.stat().st_size,
        tarball_bin_mode=oct(entry.mode),
        posix_executable_mode_verified=os.name != "nt",
    )
    started = time.monotonic()
    try:
        help_text = command([node, wrapper, "--help"], directory, harness.env)
        prior.require("abort" in help_text, "Help missing shutdown command")
        version = command([node, wrapper, "--version"], directory, harness.env)
        prior.require("0.6.0" in version, "Wrong launcher version")
        if not args.resume:
            prior.require(not harness.state.exists(), "npm installation/help provisioned runtime")
        if development:
            rejected = subprocess.run(
                [node, wrapper, "start"],
                cwd=directory,
                env=harness.env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            prior.require(
                rejected.returncode == 1 and "--development" in rejected.stderr,
                "Fixture was silently enabled",
            )
        # Unknown Rust command proves the native Clap exit status survives Node.
        invalid = subprocess.run(
            harness.command("not-a-command"),
            cwd=directory,
            env=harness.env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        prior.require(invalid.returncode == 2, "Native argument-parser exit code was not preserved")
        harness.start("npm-resumed" if args.resume else "npm-first", timeout=900)
        selection = harness.selection()
        prior.require(
            os.path.samefile(selection["node"], node),
            "Rust did not receive launcher's Node executable",
        )
        prior.require(
            not harness.root.resolve().is_relative_to(prefix), "Runtime stored under npm prefix"
        )
        count = prior.assets()
        base, model, result = prior.training(harness)
        digest = hashlib.sha256(model.read_bytes()).hexdigest()
        harness.abort()
        harness.offline = True
        harness.start("npm-offline", timeout=180)
        prior.require(
            prior.request(base)["id"] == base.rsplit("/", 1)[1], "Cached restart lost project"
        )
        prior.require(
            hashlib.sha256(model.read_bytes()).hexdigest() == digest, "Cached restart changed model"
        )
        harness.interrupt()
        command(
            [
                *npm,
                "uninstall",
                "--prefix",
                prefix,
                "@ml-studio/cli",
                "--offline",
                "--no-audit",
                "--no-fund",
            ],
            directory,
        )
        prior.require(not wrapper.exists(), "npm package not removed")
        prior.require(
            model.is_file() and hashlib.sha256(model.read_bytes()).hexdigest() == digest,
            "npm removal deleted application data",
        )
        prior.require(
            harness.root.is_dir() and (harness.state / "installation.json").is_file(),
            "npm removal deleted persistent runtime/state",
        )
        command(
            [*npm, "install", "--prefix", prefix, tarball, "--offline", "--no-audit", "--no-fund"],
            directory,
        )
        harness.start("npm-reinstalled-offline", timeout=180)
        prior.require(
            prior.request(base)["id"] == base.rsplit("/", 1)[1], "Reinstalled launcher lost project"
        )
        harness.abort()
        report.update(
            status="passed",
            training=result["state"],
            mlflow=result["tracking_status"],
            frontend_assets=count,
            first_start_provisioned="Managed runtime ready"
            in (directory / "supervisor-npm-first.log").read_text(
                encoding="utf-8", errors="replace"
            ),
            resumed_test=bool(args.resume),
            cached_restart=True,
            owned_console_interruption=True,
            npm_removal_retained_data=True,
            reinstalled_offline=True,
            seconds=time.monotonic() - started,
        )
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, indent=2), flush=True)
    finally:
        harness.cleanup()
    prior.require(
        directory.parent == Path(tempfile.gettempdir()).resolve()
        and directory.name.startswith("mlstudio-npm-smoke-"),
        "Unsafe cleanup target",
    )
    shutil.rmtree(directory)


if __name__ == "__main__":
    main()
