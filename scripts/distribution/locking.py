"""Build-only binary dependency locks. No runtime provisioning.

Bootstrap: python -m pip install --target cli/target/distribution/resolver uv==0.13.10
Resolve: python scripts/distribution/locking.py resolve --target windows-x64 --uv <uv-executable>
Fetch: python scripts/distribution/locking.py download --target windows-x64
Verify: python scripts/distribution/locking.py verify --target windows-x64
Use --build-tools for the independently hash-locked wheel build environment.
Install offline with: python -m pip install --no-index --find-links <wheelhouse> -r <requirements>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UV_VERSION = "0.13.10"
EXCLUDE_NEWER = "2026-11-26T00:00:00Z"
PYTHON_VERSION = json.loads((ROOT / "distribution/targets.json").read_text())["python_version"]
BUILD_PROJECT = {
    "requires-python": ">=3.14,<3.15",
    "dependencies": ["hatchling==1.30.0"],
}


def inputs_digest(project, target):
    payload = {
        "requires-python": project["requires-python"],
        "dependencies": sorted(project["dependencies"]),
        "target": target,
        "python_version": PYTHON_VERSION,
        "resolver": {
            "name": "uv",
            "version": UV_VERSION,
            "exclude_newer": EXCLUDE_NEWER,
        },
        "target_config": json.loads((ROOT / "distribution/targets.json").read_text())["targets"][
            target
        ],
    }
    if "build-system" in project:
        payload["build-system"] = project["build-system"]
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def build_project():
    return {
        **BUILD_PROJECT,
        "build-system": tomllib.loads((ROOT / "backend/pyproject.toml").read_text())[
            "build-system"
        ],
    }


def choose_wheel(wheels):
    return min(wheels, key=lambda w: w["url"].rsplit("/", 1)[1])


def verify_bytes(path, record):
    if path.stat().st_size != record["bytes"]:
        raise ValueError(f"Incorrect byte length: {path.name}")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != record["sha256"]:
        raise ValueError(f"SHA-256 mismatch: {path.name}")


def requirements_text(wheels):
    return "--only-binary=:all:\n--require-hashes\n" + "".join(
        f"{w['name']}=={w['version']} --hash=sha256:{w['sha256']}\n"
        for w in sorted(wheels, key=lambda w: w["name"])
    )


def download_wheel(record, directory):
    filename = record["filename"]
    if (
        not filename.endswith(".whl")
        or any(c in filename for c in "/\\:")
        or filename in (".", "..")
    ):
        raise ValueError("Unsafe wheel filename")
    url = urllib.parse.urlparse(record["url"])
    if url.scheme != "https" or url.hostname != "files.pythonhosted.org":
        raise ValueError("Wheel URL must use the approved HTTPS PyPI file host")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    if not path.exists():
        temporary = path.with_suffix(".whl.part")
        try:
            with (
                urllib.request.urlopen(record["url"], timeout=120) as response,
                temporary.open("wb") as out,
            ):
                while chunk := response.read(1024 * 1024):
                    out.write(chunk)
            verify_bytes(temporary, record)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    verify_bytes(path, record)


def resolve(project, target, uv, output):
    version = subprocess.check_output([uv, "--version"], text=True).strip()
    if not re.fullmatch(r"uv " + re.escape(UV_VERSION) + r"(?: \([^\r\n]*\))?", version):
        raise ValueError(f"Expected uv {UV_VERSION}, found {version}")
    output.mkdir(parents=True, exist_ok=True)
    requirements = output / "input.in"
    requirements.write_text("\n".join(project["dependencies"]) + "\n")
    pylock = output / "pylock.toml"
    platform = json.loads((ROOT / "distribution/targets.json").read_text())["targets"][target][
        "uv_platform"
    ]
    command = [
        uv,
        "--no-config",
        "--no-python-downloads",
        "pip",
        "compile",
        str(requirements),
        "--python-version",
        PYTHON_VERSION,
        "--python-platform",
        platform,
        "--only-binary",
        ":all:",
        "--index-url",
        "https://pypi.org/simple",
        "--format",
        "pylock.toml",
        "--output-file",
        str(pylock),
        "--quiet",
        "--exclude-newer",
        EXCLUDE_NEWER,
    ]
    subprocess.run(
        command,
        check=True,
        env={
            **os.environ,
            "UV_CACHE_DIR": str(ROOT / "cli/target/distribution/uv-cache"),
        },
    )
    data = tomllib.loads(pylock.read_text())
    wheels = []
    for package in data["packages"]:
        if not package.get("wheels"):
            raise ValueError(f"No wheel for {package['name']}")
        # uv filters the package graph and wheel alternatives for the requested
        # marker environment/platform. Pin ONE of its compatible alternatives;
        # lexical URL order is stable and prefers cp314 to generic py3 wheels.
        wheel = choose_wheel(package["wheels"])
        filename = urllib.parse.unquote(urllib.parse.urlparse(wheel["url"]).path.rsplit("/", 1)[1])
        if not filename.endswith(".whl"):
            raise ValueError("Source distributions are forbidden")
        wheels.append(
            {
                "name": package["name"],
                "version": package["version"],
                "filename": filename,
                "sha256": wheel["hashes"]["sha256"],
                "bytes": wheel["size"],
                "url": wheel["url"],
            }
        )
    return {
        "schema_version": 1,
        "target": target,
        "python_version": PYTHON_VERSION,
        "inputs_sha256": inputs_digest(project, target),
        "resolver": {
            "name": "uv",
            "version": UV_VERSION,
            "exclude_newer": EXCLUDE_NEWER,
        },
        "wheels": sorted(wheels, key=lambda w: w["name"]),
    }


def download_lock(lock_path, wheelhouse_dir):
    lock_path, wheelhouse_dir = Path(lock_path), Path(wheelhouse_dir)
    lock = json.loads(lock_path.read_text())
    project = (
        build_project()
        if lock_path.stem.endswith("-build")
        else tomllib.loads((ROOT / "backend/pyproject.toml").read_text())["project"]
    )
    if lock["inputs_sha256"] != inputs_digest(project, lock["target"]):
        raise ValueError("Dependency constraint/target/resolver drift; regenerate approved lock")
    requirements = lock_path.with_suffix(".requirements.txt")
    if requirements.read_text() != requirements_text(lock["wheels"]):
        raise ValueError("Hash-locked requirements differ from approved wheel records")
    for wheel in lock["wheels"]:
        download_wheel(wheel, wheelhouse_dir)
    return lock


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["resolve", "download", "verify"])
    parser.add_argument(
        "--target",
        required=True,
        choices=["windows-x64", "linux-x64", "macos-arm64", "macos-x64"],
    )
    parser.add_argument("--uv", default="uv")
    parser.add_argument("--wheelhouse", type=Path)
    parser.add_argument("--build-tools", action="store_true")
    args = parser.parse_args()
    project = (
        build_project()
        if args.build_tools
        else tomllib.loads((ROOT / "backend/pyproject.toml").read_text())["project"]
    )
    stem = args.target + ("-build" if args.build_tools else "")
    lock_path = ROOT / f"distribution/locks/{stem}.json"
    req_path = ROOT / f"distribution/locks/{stem}.requirements.txt"
    work = ROOT / f"cli/target/distribution/locks/{stem}"
    wheelhouse = args.wheelhouse or work / "wheelhouse"
    if args.command == "resolve":
        lock = resolve(project, args.target, args.uv, work)
        # Download and hash all selected bytes before approving new metadata.
        for wheel in lock["wheels"]:
            download_wheel(wheel, wheelhouse)
        lock_path.write_text(json.dumps(lock, indent=2) + "\n")
        req_path.write_text(requirements_text(lock["wheels"]))
    else:
        lock = json.loads(lock_path.read_text())
        if lock["target"] != args.target or lock["python_version"] != PYTHON_VERSION:
            raise ValueError("Lock target or interpreter mismatch")
        if lock["inputs_sha256"] != inputs_digest(project, args.target):
            raise ValueError(
                "Dependency constraint/target/resolver drift; regenerate approved lock"
            )
        if req_path.read_text() != requirements_text(lock["wheels"]):
            raise ValueError("Hash-locked requirements differ from approved wheel records")
        for wheel in lock["wheels"]:
            if args.command == "download":
                download_wheel(wheel, wheelhouse)
            else:
                verify_bytes(wheelhouse / wheel["filename"], wheel)
    print(f"{args.command}: {stem}: {len(lock['wheels'])} verified binary wheels")


if __name__ == "__main__":
    main()
