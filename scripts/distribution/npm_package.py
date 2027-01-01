"""Assemble an unpublished npm launcher from verified native release candidates.

Production trust descriptors are operator-supplied independent inputs. The explicit
fixture switch alone permits locally derived development descriptors.
"""

import argparse
import hashlib
import json
import shutil
from pathlib import Path
from urllib.parse import urlparse

import artifacts

ROOT = Path(__file__).resolve().parents[2]


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def record(root, path):
    data = path.read_bytes()
    return dict(
        path=path.relative_to(root).as_posix(),
        bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def checked_trust(trust, release, manifest, development):
    expected = dict(sha256=artifacts.sha256(manifest), bytes=manifest.stat().st_size)
    if (
        trust.get("schema_version") != 1
        or trust.get("application_version") != release["application_version"]
        or trust.get("target") != release["target"]
        or trust.get("development") is not development
        or any(trust.get("manifest", {}).get(k) != v for k, v in expected.items())
    ):
        raise ValueError("Independent descriptor does not bind this exact release/target/mode")
    if not development:
        if release["source_dirty"]:
            raise ValueError("Dirty candidates cannot be assembled as production releases")
        hosts = trust.get("allowed_hosts", [])
        for url in (trust["manifest"].get("location", ""), trust.get("artifact_base", "")):
            parsed = urlparse(url)
            if (
                parsed.scheme != "https"
                or parsed.hostname not in hosts
                or parsed.username
                or parsed.password
                or parsed.fragment
            ):
                raise ValueError("Production descriptor requires approved HTTPS artifact locations")
    return trust


def assemble(output, candidates, development=False):
    output = output.resolve()
    if output.exists():
        raise ValueError("Use a new output directory; never overwrite a package")
    source = ROOT / "packages/cli"
    config = json.loads((ROOT / "distribution/targets.json").read_text())
    catalog = dict(
        schema_version=1,
        application_version=config["application_version"],
        node_tested=[config["node_version"]],
        mode="development" if development else "production",
        targets={},
    )
    if not development:
        from build import source_identity

        launcher_revision, _, launcher_digest = source_identity(False)
        catalog["launcher_source_revision"] = launcher_revision
        catalog["launcher_source_sha256"] = launcher_digest
    # Validate every candidate before creating any package output.
    checked = []
    for target, directory, descriptor in candidates:
        if (
            target not in config["targets"]
            or target in catalog["targets"]
            or any(item[0] == target for item in checked)
        ):
            raise ValueError("Unsupported or duplicate native target")
        directory = Path(directory).resolve(strict=True)
        manifest = directory / "release.json"
        release = artifacts.verify_release(manifest)
        if (
            release["target"] != target
            or release["application_version"] != catalog["application_version"]
            or release["node"]["tested"] != catalog["node_tested"]
        ):
            raise ValueError(
                "Candidate differs from the approved package platform/version/Node matrix"
            )
        if development:
            if descriptor != "-":
                raise ValueError(
                    "Explicit development fixture candidates use '-' as descriptor input"
                )
            trust = dict(
                schema_version=1,
                application_version=release["application_version"],
                target=target,
                manifest=dict(
                    location=str(manifest),
                    sha256=artifacts.sha256(manifest),
                    bytes=manifest.stat().st_size,
                ),
                artifact_base=str(directory),
                allowed_hosts=[],
                development=True,
            )
        else:
            if descriptor == "-":
                raise ValueError(
                    "Production assembly requires an independently reviewed descriptor"
                )
            trust = json.loads(Path(descriptor).read_text(encoding="utf-8"))
        checked_trust(trust, release, manifest, development)
        if not development:
            if release["source_revision"] != catalog["launcher_source_revision"]:
                raise ValueError("Launcher source commit differs from approved runtime source")
            from prepare_release import checked_candidate, descriptor

            policy = json.loads((ROOT / "distribution/release-policy.json").read_text())
            checked_candidate(directory, target, release["source_revision"], policy)
            if trust != descriptor(directory, release, policy):
                raise ValueError(
                    "Production descriptor must match the reviewed GitHub release plan"
                )
        checked.append((target, directory, release, trust))
    if not checked:
        raise ValueError("At least one verified native candidate is required")
    output.mkdir(parents=True)
    for name in ("bin", "lib"):
        shutil.copytree(source / name, output / name)
    for name in ("LICENSE", "README.md", "package.json"):
        shutil.copyfile(source / name, output / name)
    metadata = json.loads((output / "package.json").read_text())
    systems = {"windows": "win32", "linux": "linux", "macos": "darwin"}
    architectures = {"x86_64": "x64", "aarch64": "arm64"}
    metadata["os"] = sorted({systems[config["targets"][t]["os"]] for t, *_ in checked})
    metadata["cpu"] = sorted({architectures[config["targets"][t]["arch"]] for t, *_ in checked})
    write(output / "package.json", metadata)
    (output / "bin/mls.cjs").chmod(0o755)
    for target, directory, release, trust in checked:
        cli = next(r for r in release["artifacts"] if r["kind"] == "cli")
        vendor = output / "vendor" / target
        vendor.parent.mkdir(exist_ok=True)
        artifacts.extract_archive(directory / cli["filename"], vendor)
        binary = vendor / ("mls.exe" if target == "windows-x64" else "mls")
        binary.chmod(0o755)
        trust_path = output / "trust" / f"{target}.json"
        write(trust_path, trust)
        catalog["targets"][target] = dict(
            cli=record(output, binary),
            trust=record(output, trust_path),
            source_revision=release["source_revision"],
            source_dirty=release["source_dirty"],
            source_sha256=release["source_sha256"],
            release_sha256=trust["manifest"]["sha256"],
        )
    write(output / "release.json", catalog)
    print("Unpublished package staged:", output)
    return catalog


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--candidate",
        nargs=3,
        action="append",
        metavar=("TARGET", "ARTIFACT_DIRECTORY", "TRUST_DESCRIPTOR"),
        required=True,
    )
    parser.add_argument("--development-fixture", action="store_true")
    args = parser.parse_args()
    assemble(args.output, args.candidate, args.development_fixture)


if __name__ == "__main__":
    main()
