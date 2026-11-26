"""Build-only artifact assembly. No end-user provisioning or application server."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def require_native(target, system=None, machine=None):
    system = system or platform.system()
    machine = (machine or platform.machine()).lower()
    operating_system = {"Windows": "windows", "Darwin": "macos", "Linux": "linux"}.get(system)
    arch = {
        "amd64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "aarch64",
        "aarch64": "aarch64",
    }.get(machine)
    if (operating_system, arch) != (target["os"], target["arch"]):
        raise ValueError("Native runtime target differs from actual host architecture")


def frontend_env(config):
    if (config["backend_port"], config["frontend_port"]) != (18000, 13000):
        raise ValueError("Commit 03 artifact port contract is fixed to backend18000/frontend13000")
    return dict(
        MLSTUDIO_STANDALONE_BUILD="1",
        NEXT_PUBLIC_API_BASE_URL="http://127.0.0.1:18000/api/v1",
        NEXT_TELEMETRY_DISABLED="1",
        NODE_ENV="production",
    )


def runtime_manifest(config, target, components):
    frontend_env(config)
    spec = config["targets"][target]
    return dict(
        schema_version=1,
        application_version=config["application_version"],
        os=spec["os"],
        arch=spec["arch"],
        python=dict(
            executable="env/Scripts/python.exe" if spec["os"] == "windows" else "env/bin/python",
            version=config["python_version"],
        ),
        node_major=int(config["node_version"].split(".")[0]),
        backend=dict(
            version=components["backend"],
            factory="mlstudio.main:create_app",
            resources="app/backend",
            port=config["backend_port"],
        ),
        frontend=dict(
            version=components["frontend"],
            entry="app/frontend/server.js",
            port=config["frontend_port"],
            api_base_url=frontend_env(config)["NEXT_PUBLIC_API_BASE_URL"],
        ),
        control=dict(bridge="app/cli/bridge.py", node_signals="app/cli/node-signals.cjs"),
    )


def run(command, cwd=ROOT, env=None, capture=False):
    print("+", " ".join(map(str, command)), flush=True)
    return subprocess.run(
        list(map(str, command)),
        cwd=cwd,
        env=env,
        check=True,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        timeout=1800,
    ).stdout


def rust_tool(tool):
    version = subprocess.check_output([tool, "--version"], text=True).strip()
    if version.startswith(tool + " 1.99.1 "):
        return [tool]
    pinned = [tool, "+1.99.1"]
    version = subprocess.check_output(pinned + ["--version"], text=True).strip()
    if not version.startswith(tool + " 1.99.1 "):
        raise ValueError("Pinned Rust compiler/toolchain 1.99.1 required")
    return pinned


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def source_identity(allow_dirty):
    revision = run(["git", "rev-parse", "HEAD"], capture=True).strip()
    status = run(["git", "status", "--porcelain"], capture=True)
    dirty = any(line[3:] != "frontend/next-env.d.ts" for line in status.splitlines())
    if dirty and not allow_dirty:
        raise ValueError(
            "Dirty source checkout: use --allow-dirty only for marked developer candidates"
        )
    names = run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        capture=True,
    ).split("\0")
    digest = hashlib.sha256()
    for name in sorted(set(filter(None, names))):
        if name == "frontend/next-env.d.ts":
            continue  # Next regenerates this build output.
        path = ROOT / name
        if path.is_file():
            digest.update(name.encode() + b"\0" + path.read_bytes() + b"\0")
    return revision, dirty, digest.hexdigest()


def npm(node):
    for path in (
        node.parent / "node_modules/npm/bin/npm-cli.js",
        node.parent.parent / "lib/node_modules/npm/bin/npm-cli.js",
        node.parent.parent / "share/nodejs/npm/bin/npm-cli.js",
    ):
        if path.is_file():
            return path
    raise ValueError("Official Node/npm layout required for artifact build")


def copy_source(component, destination):
    names = run(
        [
            "git",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
            component,
        ],
        capture=True,
    )
    for name in filter(None, names.split("\0")):
        relative = Path(name).relative_to(component)
        if any(part.startswith(".env") for part in relative.parts):
            continue
        source = ROOT / name
        if source.is_symlink() or source.is_junction():
            raise ValueError("Source links must not escape into build inputs")
        if source.is_file():
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)


def notice_files(directory, destination):
    retained = []
    for source in directory.iterdir():
        if source.is_file() and source.name.lower().startswith(
            ("license", "copying", "notice", "thirdpartynotice", "readme")
        ):
            destination.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination / source.name)
            retained.append(source.name)
    return retained


def browser_manifests(frontend):
    """Resolve the installed browser editor closure using Node's directory lookup."""
    pending = [(frontend, name) for name in ("monaco-editor", "@monaco-editor/react")]
    seen = set()
    while pending:
        start, name = pending.pop()
        for directory in (start, *start.parents):
            candidate = directory / "node_modules" / name / "package.json"
            if candidate.is_file():
                if candidate not in seen:
                    seen.add(candidate)
                    info = json.loads(candidate.read_text(encoding="utf-8"))
                    dependencies = {
                        **info.get("dependencies", {}),
                        **info.get("peerDependencies", {}),
                    }
                    pending.extend((candidate.parent, dependency) for dependency in dependencies)
                break
            if directory == frontend:
                break
    return sorted(seen)


def licenses(frontend, app, wheels, cli_stage, rust_target):
    import email
    import zipfile

    records = []
    for wheel in sorted(wheels.glob("*.whl")):
        with zipfile.ZipFile(wheel) as archive:
            metadata = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
            if len(metadata) != 1:
                raise ValueError("Wheel metadata missing/ambiguous")
            info = email.message_from_bytes(archive.read(metadata[0]))
            texts = [
                n
                for n in archive.namelist()
                if any(token in n.lower() for token in ("license", "copying", "notice"))
            ]
            records.append(
                dict(
                    ecosystem="python",
                    name=info["Name"],
                    version=info["Version"],
                    license=info["License-Expression"] or info["License"] or "REVIEW REQUIRED",
                    notices=texts,
                    source=f"https://pypi.org/project/{info['Name']}/{info['Version']}/",
                )
            )
    browser = browser_manifests(frontend)
    manifests = sorted((app / "app/frontend").rglob("package.json"))
    manifests += browser
    seen = set()
    for manifest in manifests:
        info = json.loads(manifest.read_text(encoding="utf-8"))
        if not info.get("name") or not info.get("version"):
            continue
        name, version = info["name"], info["version"]
        if (name, version) in seen:
            continue
        seen.add((name, version))
        original = frontend / "node_modules" / name
        if manifest in browser:
            original = manifest.parent
        else:
            relative = manifest.parent.relative_to(app / "app/frontend")
            nested = frontend / relative
            if nested.is_dir():
                original = nested
        notices = []
        if original.is_dir():
            notices = notice_files(original, app / "THIRD_PARTY/node" / name / version)
        if manifest.parent != original:
            notices += notice_files(manifest.parent, app / "THIRD_PARTY/node" / name / version)
        records.append(
            dict(
                ecosystem="node",
                name=name,
                version=version,
                license=info.get("license", "REVIEW REQUIRED"),
                notices=notices,
                source=f"https://www.npmjs.com/package/{name}/v/{version}",
            )
        )
    metadata = json.loads(
        run(
            [
                *rust_tool("cargo"),
                "metadata",
                "--manifest-path",
                ROOT / "cli/Cargo.toml",
                "--locked",
                "--format-version",
                "1",
                "--filter-platform",
                rust_target,
            ],
            capture=True,
        )
    )
    selected = {node["id"] for node in metadata["resolve"]["nodes"]}
    for package in metadata["packages"]:
        if package["id"] not in selected:
            continue
        directory = Path(package["manifest_path"]).parent
        notices = notice_files(
            directory, cli_stage / "THIRD_PARTY" / package["name"] / package["version"]
        )
        records.append(
            dict(
                ecosystem="rust",
                name=package["name"],
                version=package["version"],
                license=package.get("license") or "REVIEW REQUIRED",
                notices=notices,
                source=f"https://crates.io/api/v1/crates/{package['name']}/{package['version']}/download",
            )
        )
    return sorted(records, key=lambda r: (r["ecosystem"], r["name"], r["version"]))


def assemble(args):
    import artifacts
    import locking

    config = json.loads((ROOT / "distribution/targets.json").read_text())
    spec = config["targets"][args.target]
    require_native(spec)
    if platform.python_version() != config["python_version"]:
        raise ValueError("Build Python must match the pinned CPython version")
    node = Path(shutil.which("node") or "").resolve(strict=True)
    if run([node, "--version"], capture=True).strip() != "v" + config["node_version"]:
        raise ValueError("Build requires pinned Node version")
    node_arch = run([node, "-p", "process.arch"], capture=True).strip()
    if node_arch != {"x86_64": "x64", "aarch64": "arm64"}[spec["arch"]]:
        raise ValueError("Node architecture differs from native artifact target")
    revision, dirty, source_hash = source_identity(args.allow_dirty)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    work = output / "work"
    work.mkdir()
    application = work / "application"
    application.mkdir()
    cli_stage = work / "cli"
    cli_stage.mkdir()
    components = dict(
        cli=tomllib.loads((ROOT / "cli/Cargo.toml").read_text())["package"]["version"],
        backend=tomllib.loads((ROOT / "backend/pyproject.toml").read_text())["project"]["version"],
        frontend=json.loads((ROOT / "frontend/package.json").read_text())["version"],
    )
    manifest = runtime_manifest(config, args.target, components)
    write(application / "manifest.json", manifest)
    lock_path = ROOT / "distribution/locks" / f"{args.target}.json"
    # Lock verification/download is separate from resolution: no floating resolver here.
    wheelhouse = work / "wheelhouse"
    wheelhouse.mkdir()
    cache = ROOT / "cli/target/distribution/locks" / args.target / "wheelhouse"
    locked = locking.download_lock(lock_path, cache)
    (wheelhouse / "wheels").mkdir()
    for item in locked["wheels"]:
        artifacts.verify_wheel(cache / item["filename"])
        shutil.copyfile(cache / item["filename"], wheelhouse / "wheels" / item["filename"])
    shutil.copyfile(lock_path, wheelhouse / "lock.json")
    shutil.copyfile(lock_path.with_suffix(".requirements.txt"), wheelhouse / "requirements.txt")
    # Exact build backend dependencies are installed only into an isolated build env.
    tools = work / "build-env"
    run([sys.executable, "-m", "venv", tools])
    tools_python = tools / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    build_lock = ROOT / "distribution/locks" / f"{args.target}-build.json"
    build_wheels = ROOT / "cli/target/distribution/locks" / f"{args.target}-build/wheelhouse"
    locking.download_lock(build_lock, build_wheels)
    run(
        [
            tools_python,
            "-m",
            "pip",
            "install",
            "--no-index",
            "--find-links",
            build_wheels,
            "--only-binary=:all:",
            "--require-hashes",
            "-r",
            build_lock.with_suffix(".requirements.txt"),
        ]
    )
    backend_copy = work / "backend-source"
    copy_source("backend", backend_copy)
    shutil.copyfile(ROOT / "LICENSE", work / "LICENSE")
    run(
        [
            tools_python,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "--wheel-dir",
            work / "backend-wheel",
            backend_copy,
        ]
    )
    wheel = next((work / "backend-wheel").glob("*.whl"))
    with __import__("zipfile").ZipFile(wheel) as bundle:
        members = bundle.namelist()
        if not any(n.startswith("mlstudio/_resources/alembic/versions/") for n in members):
            raise ValueError("Backend wheel migration resources missing")
        if any("__pycache__" in n or n.endswith(".pyc") for n in members):
            raise ValueError("Backend wheel contains development caches")
    backend = application / "app/backend"
    backend.mkdir(parents=True)
    shutil.copyfile(wheel, backend / wheel.name)
    shutil.copyfile(backend_copy / "alembic.ini", backend / "alembic.ini")
    shutil.copytree(backend_copy / "alembic", backend / "alembic")
    control = application / "app/cli"
    control.mkdir()
    for name in ("bridge.py", "node-signals.cjs"):
        shutil.copyfile(ROOT / "cli" / name, control / name)
    frontend = work / "frontend-source"
    copy_source("frontend", frontend)
    env = dict(os.environ)
    env.update(frontend_env(config))
    run([node, npm(node), "ci", "--include=dev"], cwd=frontend, env=env)
    run([node, npm(node), "run", "build"], cwd=frontend, env=env)
    standalone = frontend / ".next/standalone"
    if not (standalone / "server.js").is_file():
        raise ValueError("Standalone server missing")
    target = application / "app/frontend"
    shutil.copytree(standalone, target, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(frontend / ".next/static", target / ".next/static")
    shutil.copytree(frontend / "public", target / "public")
    if (target / "src").exists():
        raise ValueError("Frontend source leaked into runtime")
    compiled_api = frontend_env(config)["NEXT_PUBLIC_API_BASE_URL"].encode()
    if not any(
        compiled_api in path.read_bytes() for path in (target / ".next/static").rglob("*.js")
    ):
        raise ValueError("Compiled frontend API contract was not found in emitted JavaScript")
    env = dict(os.environ)
    cargo_target = Path(os.environ.get("CARGO_TARGET_DIR", str(work / "rust-target"))).resolve()
    env["CARGO_TARGET_DIR"] = str(cargo_target)
    env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(
        [
            "--remap-path-prefix=" + str(ROOT) + "=/mlstudio",
            "--remap-path-prefix="
            + str(Path(os.environ.get("CARGO_HOME", str(Path.home() / ".cargo"))))
            + "=/cargo",
        ]
    )
    run(
        [
            *rust_tool("cargo"),
            "build",
            "--manifest-path",
            ROOT / "cli/Cargo.toml",
            "--release",
            "--locked",
            "--target",
            spec["rust_target"],
        ],
        env=env,
    )
    executable = "mls.exe" if os.name == "nt" else "mls"
    binary = cargo_target / spec["rust_target"] / "release" / executable
    binary_bytes = binary.read_bytes()
    if any(path.encode() in binary_bytes for path in (str(ROOT), ROOT.as_posix())):
        raise ValueError("Developer checkout path leaked into CLI binary")
    shutil.copyfile(binary, cli_stage / executable)
    (cli_stage / executable).chmod(0o755)
    if (
        run([cli_stage / executable, "--version"], capture=True).strip()
        != "mls " + components["cli"]
    ):
        raise ValueError("CLI version mismatch")
    if "--runtime-root" not in run([cli_stage / executable, "--help"], capture=True):
        raise ValueError("CLI lacks packaged runtime support")
    for stage in (application, cli_stage):
        shutil.copyfile(ROOT / "LICENSE", stage / "LICENSE")
    reports = licenses(frontend, application, wheelhouse / "wheels", cli_stage, spec["rust_target"])
    write(output / "THIRD_PARTY.json", reports)
    shutil.copyfile(output / "THIRD_PARTY.json", application / "THIRD_PARTY.json")
    records = []
    for kind, folder in [
        ("cli", cli_stage),
        ("application", application),
        ("wheelhouse", wheelhouse),
    ]:
        archive = output / f"mlstudio-{config['application_version']}-{args.target}-{kind}.zip"
        artifacts.create_archive(folder, archive)
        records.append(artifacts.artifact_record(archive, kind))
    shutil.copyfile(wheel, output / wheel.name)
    records.append(artifacts.artifact_record(output / wheel.name, "backend-wheel"))
    shutil.copyfile(lock_path, output / lock_path.name)
    records.append(artifacts.artifact_record(output / lock_path.name, "lock"))
    records.append(artifacts.artifact_record(output / "THIRD_PARTY.json", "licenses"))
    python_archive = args.python_archive.resolve(strict=True)
    expected = spec["python"]
    if (
        python_archive.stat().st_size != expected["bytes"]
        or artifacts.sha256(python_archive) != expected["sha256"]
    ):
        raise ValueError("Managed CPython archive bytes do not match pinned metadata")
    shutil.copyfile(python_archive, output / expected["filename"])
    records.append(artifacts.artifact_record(output / expected["filename"], "python"))
    release = dict(
        schema_version=1,
        application_version=config["application_version"],
        target=args.target,
        source_revision=revision,
        source_dirty=dirty,
        source_sha256=source_hash,
        components=components,
        python=dict(
            version=config["python_version"],
            abi=config["python_abi"],
            distribution=expected,
        ),
        node=dict(version_range=">=24.13.0 <25", tested=[config["node_version"]]),
        rust=dict(
            compiler=run([*rust_tool("rustc"), "--version"], capture=True).strip(),
            target=spec["rust_target"],
        ),
        runtime_manifest=manifest,
        artifacts=records,
        locks=dict(filename=lock_path.name, sha256=artifacts.sha256(lock_path)),
        compatibility=dict(
            os=spec["os"],
            arch=spec["arch"],
            baseline=spec.get("baseline", "Native acceptance required"),
        ),
    )
    write(output / "release.json", release)
    artifacts.verify_release(output / "release.json")
    print("Verified candidate:", output / "release.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build")
    build.add_argument("--target", required=True)
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--allow-dirty", action="store_true")
    build.add_argument("--python-archive", type=Path, required=True)
    verify = sub.add_parser("verify")
    verify.add_argument("manifest", type=Path)
    args = parser.parse_args()
    if args.command == "build":
        assemble(args)
    else:
        import artifacts

        artifacts.verify_release(args.manifest)
        print("Artifact verification passed")


if __name__ == "__main__":
    main()
