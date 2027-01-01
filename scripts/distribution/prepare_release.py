"""Offline production release planning from clean, accepted CI artifacts.

Never creates releases, uploads files, downloads manifests or publishes packages.
Trust comes from reviewed CI outputs at an explicitly approved source commit.
"""

import argparse
import json
import os
import re
import shutil
from pathlib import Path

import artifacts

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "Yousician-01/ML-Studio"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def check_reports(directory, release):
    digest = artifacts.sha256(directory / "release.json")
    requirements = {
        "acceptance.json": ("fresh_inference", "restart_persistence", "owned_cleanup"),
        "managed-acceptance.json": (
            "fresh_inference",
            "restart_persistence",
            "failed_promotion_preserved_selection",
            "real_process_interruption",
            "stale_lock_recovery",
        ),
        "npm-acceptance.json": (
            "first_start_provisioned",
            "cached_restart",
            "owned_console_interruption",
            "npm_removal_retained_data",
            "reinstalled_offline",
        ),
    }
    for filename, required in requirements.items():
        path = directory / filename
        if not path.is_file():
            raise ValueError(f"Missing native acceptance evidence: {filename}")
        evidence = read(path)
        if (
            evidence.get("status") != "passed"
            or evidence.get("release_sha256") != digest
            or evidence.get("source_revision") != release["source_revision"]
            or evidence.get("source_sha256") != release["source_sha256"]
            or evidence.get("platform", evidence.get("target")) != release["target"]
            or evidence.get("training") != "SUCCEEDED"
            or evidence.get("mlflow") != "SYNCHRONIZED"
            or any(evidence.get(key) is not True for key in required)
        ):
            raise ValueError(f"Acceptance evidence does not match this exact release: {filename}")
        if filename == "npm-acceptance.json":
            if evidence.get("resumed_test") is not False:
                raise ValueError("Production requires fresh, non-resumed npm acceptance")
            if (
                release["target"] != "windows-x64"
                and evidence.get("posix_executable_mode_verified") is not True
            ):
                raise ValueError("Native Unix executable permissions have not passed")


def checked_candidate(directory, target, revision, policy=None):
    policy = policy or read(ROOT / "distribution/release-policy.json")
    release = artifacts.verify_release(directory / "release.json")
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Approve an exact 40-character source commit")
    if release["source_dirty"] or release["source_revision"] != revision:
        raise ValueError("Production requires clean artifacts from the approved source commit")
    if release["target"] != target or target not in policy["enabled_targets"]:
        raise ValueError("Target is not release-enabled with reviewed native evidence")
    if release["application_version"] != policy["application_version"]:
        raise ValueError("Release version differs from release policy")
    check_reports(directory, release)
    ci = read(directory / "ci-provenance.json")
    if (
        ci.get("schema_version") != 1
        or ci.get("repository") != policy["repository"]
        or ci.get("source_revision") != revision
        or ci.get("source_sha256") != release["source_sha256"]
        or ci.get("release_sha256") != artifacts.sha256(directory / "release.json")
        or ci.get("target") != target
        or ci.get("event") != "workflow_dispatch"
        or ci.get("workflow_file") != ".github/workflows/cli.yml"
        or ci.get("status") != "native-acceptance-passed"
        or not str(ci.get("run_id", "")).isdigit()
    ):
        raise ValueError("Require reviewed manual native CI provenance for this exact commit")
    return release


def descriptor(directory, release, policy):
    tag = policy["tag_template"].format(
        version=release["application_version"], target=release["target"]
    )
    base = f"https://github.com/{policy['repository']}/releases/download/{tag}/"
    return dict(
        schema_version=1,
        application_version=release["application_version"],
        target=release["target"],
        manifest=dict(
            location=base + "release.json",
            bytes=(directory / "release.json").stat().st_size,
            sha256=artifacts.sha256(directory / "release.json"),
        ),
        artifact_base=base,
        allowed_hosts=policy["allowed_hosts"],
        development=False,
    )


def prepare(output, candidates, revision):
    policy = read(ROOT / "distribution/release-policy.json")
    if output.exists():
        raise ValueError("Use a new output directory; never replace a release plan")
    checked = []
    seen = set()
    for target, location in candidates:
        if target in seen:
            raise ValueError("Duplicate release target")
        seen.add(target)
        directory = Path(location).resolve(strict=True)
        checked.append((directory, checked_candidate(directory, target, revision, policy)))
    if not checked:
        raise ValueError("No accepted candidates supplied")
    plan = dict(
        schema_version=1,
        repository=policy["repository"],
        source_revision=revision,
        publication_enabled=False,
        targets={},
    )
    output.mkdir(parents=True)
    for directory, release in checked:
        trust = descriptor(directory, release, policy)
        target = release["target"]
        destination = output / target
        destination.mkdir()
        names = [
            "release.json",
            *[a["filename"] for a in release["artifacts"]],
            "acceptance.json",
            "managed-acceptance.json",
            "npm-acceptance.json",
            "ci-provenance.json",
        ]
        for name in names:
            shutil.copyfile(directory / name, destination / name)
        write(output / "trust" / f"{target}.json", trust)
        tag = policy["tag_template"].format(version=release["application_version"], target=target)
        plan["targets"][target] = dict(
            tag=tag,
            artifact_base=trust["artifact_base"],
            manifest_sha256=trust["manifest"]["sha256"],
            source_sha256=release["source_sha256"],
            assets=names,
        )
    write(output / "production-plan.json", plan)
    print("Prepared offline release plan; no remote actions:", output)


def record_ci(directory, target):
    import build

    release = artifacts.verify_release(directory / "release.json")
    build.require_native(read(ROOT / "distribution/targets.json")["targets"][target])
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("GITHUB_REPOSITORY") != REPOSITORY
        or os.environ.get("GITHUB_SHA") != release["source_revision"]
        or release["source_dirty"]
        or release["target"] != target
        or not os.environ.get("GITHUB_WORKFLOW_REF", "").startswith(
            REPOSITORY + "/.github/workflows/cli.yml@"
        )
    ):
        raise ValueError("CI provenance requires this repository's clean native workflow")
    check_reports(directory, release)
    write(
        directory / "ci-provenance.json",
        dict(
            schema_version=1,
            repository=REPOSITORY,
            source_revision=release["source_revision"],
            source_sha256=release["source_sha256"],
            release_sha256=artifacts.sha256(directory / "release.json"),
            target=target,
            event=os.environ["GITHUB_EVENT_NAME"],
            workflow_file=".github/workflows/cli.yml",
            workflow_ref=os.environ["GITHUB_WORKFLOW_REF"],
            run_id=os.environ["GITHUB_RUN_ID"],
            run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT"),
            status="native-acceptance-passed",
        ),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--source-revision", required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument(
        "--candidate",
        nargs=2,
        action="append",
        required=True,
        metavar=("TARGET", "ARTIFACT_DIRECTORY"),
    )
    p = sub.add_parser("record-ci")
    p.add_argument("--directory", type=Path, required=True)
    p.add_argument("--target", required=True)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.output, args.candidate, args.source_revision)
    else:
        record_ci(args.directory, args.target)


if __name__ == "__main__":
    main()
