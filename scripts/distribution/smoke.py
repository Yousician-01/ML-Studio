"""Native acceptance of release artifacts in disposable, final-path environments."""

import argparse
import hashlib
import importlib.util
import json
import os
import posixpath
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

import artifacts
from build import ROOT, require_native, run, write


def fetch_python(target, output):
    config = json.loads((ROOT / "distribution/targets.json").read_text())
    metadata = config["targets"][target]["python"]
    if output.exists():
        if (
            output.stat().st_size == metadata["bytes"]
            and artifacts.sha256(output) == metadata["sha256"]
        ):
            return
        raise ValueError("Existing interpreter archive differs from pinned metadata")
    if not metadata["url"].startswith(
        "https://github.com/astral-sh/python-build-standalone/releases/download/"
    ):
        raise ValueError("Unexpected managed Python source")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".part")
    with (
        urllib.request.urlopen(metadata["url"], timeout=120) as response,
        temporary.open("xb") as stream,
    ):
        if not response.url.startswith("https://"):
            raise ValueError("Insecure archive redirect")
        total = 0
        while chunk := response.read(1024 * 1024):
            total += len(chunk)
            if total > metadata["bytes"]:
                raise ValueError("Interpreter archive exceeds declared size")
            stream.write(chunk)
    if (
        temporary.stat().st_size != metadata["bytes"]
        or artifacts.sha256(temporary) != metadata["sha256"]
    ):
        raise ValueError("Interpreter archive hash/length mismatch")
    temporary.rename(output)


def extract_python(archive, destination):
    """Allow upstream internal Python links only; reject escape/special members first."""
    if destination.exists():
        raise ValueError("Python extraction requires a new directory")
    with tarfile.open(archive, "r:gz") as bundle:
        members = bundle.getmembers()
        seen = set()
        for member in members:
            name = member.name.rstrip("/")
            parts = name.split("/")
            if (
                not name
                or parts[0] != "python"
                or any(p in ("", ".", "..") for p in parts)
                or any(c in name for c in '\\:<>"|?*')
                or any(ord(c) < 32 for c in name)
                or any(p.endswith((".", " ")) for p in parts)
                or any(
                    re.fullmatch(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", p.casefold())
                    for p in parts
                )
            ):
                raise ValueError("Unsafe interpreter archive path")
            # The pinned Linux archive contains valid case-distinct terminfo aliases.
            # Match the Rust extractor: Linux is case-sensitive; Windows/macOS are
            # conservatively collision-checked without relaxing exact duplicates.
            key = name if sys.platform == "linux" else name.casefold()
            if key in seen:
                raise ValueError("Duplicate interpreter member")
            seen.add(key)
            if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
                raise ValueError("Special interpreter member")
            if member.issym() or member.islnk():
                link = member.linkname
                resolved = posixpath.normpath(
                    posixpath.join(posixpath.dirname(name), link) if member.issym() else link
                )
                if (
                    "\\" in link
                    or ":" in link
                    or link.startswith("/")
                    or not resolved.startswith("python/")
                ):
                    raise ValueError("Interpreter link escapes Python root")
        destination.mkdir(parents=True)
        # Python data filter additionally checks resolved destinations on each write.
        bundle.extractall(destination, members=members, filter="data")


def smoke(manifest_path, keep=False):
    release = artifacts.verify_release(manifest_path)
    require_native(release["compatibility"])
    source = manifest_path.resolve().parent
    records = {record["kind"]: record for record in release["artifacts"]}
    directory = Path(tempfile.mkdtemp(prefix="mlstudio-artifact-smoke-")).resolve()
    if directory.is_relative_to(ROOT):
        raise ValueError("Native smoke must be outside checkout")
    print("Native smoke evidence:", directory, flush=True)
    harness = None
    report = {
        "target": release["target"],
        "source_revision": release["source_revision"],
        "source_sha256": release["source_sha256"],
        "application_version": release["application_version"],
        "release_sha256": artifacts.sha256(manifest_path),
        "evidence_directory": str(directory),
    }
    try:
        extract_python(source / records["python"]["filename"], directory / "interpreter")
        managed = directory / "interpreter" / release["python"]["distribution"]["executable"]
        actual = run(
            [
                managed,
                "-I",
                "-c",
                "import platform,ssl,sqlite3,venv,ctypes; print(platform.python_version())",
            ],
            cwd=directory,
            capture=True,
        ).strip()
        if actual != release["python"]["version"]:
            raise ValueError("Managed interpreter version mismatch")
        run([managed, "-I", "-m", "venv", directory / "env"], cwd=directory)
        python = directory / "env" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        artifacts.extract_archive(
            source / records["application"]["filename"], directory / "application"
        )
        artifacts.extract_archive(
            source / records["wheelhouse"]["filename"], directory / "wheelhouse"
        )
        artifacts.extract_archive(source / records["cli"]["filename"], directory / "cli")
        wheelhouse = directory / "wheelhouse"
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("PIP_", "MLSTUDIO_", "MLS_", "MLFLOW_"))
            and key not in {"PYTHONPATH", "PYTHONHOME"}
        }
        env.update(PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX="1", PYTHONUTF8="1")
        run(
            [
                python,
                "-I",
                "-m",
                "pip",
                "install",
                "--no-index",
                "--find-links",
                wheelhouse / "wheels",
                "--only-binary=:all:",
                "--require-hashes",
                "-r",
                wheelhouse / "requirements.txt",
            ],
            cwd=directory,
            env=env,
        )
        wheel = directory / "application/app/backend" / records["backend-wheel"]["filename"]
        run(
            [python, "-I", "-m", "pip", "install", "--no-index", "--no-deps", wheel],
            cwd=directory,
            env=env,
        )
        run([python, "-I", "-m", "pip", "check"], cwd=directory, env=env)
        identity = json.loads(
            run(
                [
                    python,
                    "-I",
                    "-c",
                    "import json,mlstudio; from importlib import metadata; "
                    "from mlstudio.db.resources import resource_root; "
                    "from mlstudio.db.revision import required_heads; "
                    "print(json.dumps({'module':mlstudio.__file__,"
                    "'resources':str(resource_root()),'heads':required_heads(),"
                    "'editable':json.loads(metadata.distribution('mlstudio')"
                    ".read_text('direct_url.json') or '{}')"
                    ".get('dir_info',{}).get('editable',False)}))",
                ],
                cwd=directory,
                env=env,
                capture=True,
            )
        )
        if identity["editable"] or not Path(identity["module"]).resolve().is_relative_to(
            directory / "env"
        ):
            raise ValueError("Backend is not a non-editable final-path installation")
        if "_resources" not in identity["resources"] or not identity["heads"]:
            raise ValueError("Wheel migration resources are not independently resolvable")
        spec = importlib.util.spec_from_file_location(
            "packaged_smoke", ROOT / "cli/packaged_smoke.py"
        )
        prior = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(prior)
        prior.ports_closed()
        executable = "mls.exe" if os.name == "nt" else "mls"
        binary = directory / "cli" / executable
        binary.chmod(0o755)
        node = Path(shutil.which("node") or "").resolve(strict=True)
        node_version = run([node, "--version"], capture=True).strip().lstrip("v")
        if node_version not in release["node"]["tested"]:
            raise ValueError("Acceptance requires a declared tested Node version")
        harness = prior.Harness(binary, python, node, directory)
        harness.run("install")
        harness.run("doctor")
        harness.start("artifact")
        count = prior.assets()
        for path in (directory / "application/app/frontend").rglob("package.json"):
            package = json.loads(path.read_text(encoding="utf-8"))
            if "eslint" in package.get("name", "") or package.get("name") == "minimatch":
                raise ValueError("Audited development-only tooling leaked into standalone")
        base, model, result = prior.training(harness)
        digest = hashlib.sha256(model.read_bytes()).hexdigest()
        harness.abort()
        harness.run("status")
        harness.run("logs")
        harness.start("restart")
        if prior.request(base)["id"] != base.rsplit("/", 1)[1]:
            raise ValueError("Project lost after restart")
        if hashlib.sha256(model.read_bytes()).hexdigest() != digest:
            raise ValueError("Frozen model changed")
        harness.interrupt()
        report.update(
            status="passed",
            managed_python=True,
            offline_install=True,
            noneditable=True,
            frontend_assets=count,
            training=result["state"],
            mlflow=result["tracking_status"],
            fresh_inference=True,
            restart_persistence=True,
            foreground_signal=True,
            owned_cleanup=True,
            node=node_version,
        )
        write(source / "acceptance.json", report)
        print(json.dumps(report, indent=2), flush=True)
    finally:
        if harness:
            harness.cleanup()
    if not keep:
        if directory.parent != Path(
            tempfile.gettempdir()
        ).resolve() or not directory.name.startswith("mlstudio-artifact-smoke-"):
            raise ValueError("Refusing unsafe smoke cleanup")
        shutil.rmtree(directory)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("fetch-python")
    fetch.add_argument("--target", required=True)
    fetch.add_argument("--output", type=Path, required=True)
    test = sub.add_parser("run")
    test.add_argument("manifest", type=Path)
    test.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    if args.command == "fetch-python":
        fetch_python(args.target, args.output)
    else:
        smoke(args.manifest, args.keep)


if __name__ == "__main__":
    main()
