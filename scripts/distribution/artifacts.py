"""Deterministic build archives and strict local release verification.

These checks establish consistency with declared hashes, not publisher identity.
Extraction is for trusted build workspaces, never a production downloader.
"""

from __future__ import annotations

import base64
import csv
import email
import hashlib
import io
import json
import os
import re
import stat
import tempfile
import zipfile
from pathlib import Path

ARCHIVE_MANIFEST = "ARCHIVE-MANIFEST.json"
HEX = re.compile(r"[0-9a-f]{64}\Z")
TARGETS = {
    "windows-x64": ("windows", "x86_64"),
    "linux-x64": ("linux", "x86_64"),
    "macos-x64": ("macos", "x86_64"),
    "macos-arm64": ("macos", "aarch64"),
}
BLOCKED = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".aws",
    ".ssh",
    ".npmrc",
    ".pypirc",
    ".ds_store",
    "thumbs.db",
}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _keys(value, keys, label):
    _require(
        isinstance(value, dict) and set(value) == set(keys.split()),
        f"invalid {label} fields",
    )


def _json(data):
    def pairs(items):
        result = {}
        for key, value in items:
            _require(key not in result, f"duplicate JSON key: {key}")
            result[key] = value
        return result

    try:
        return json.loads(data, object_pairs_hook=pairs)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid JSON") from exc


def _name(name, allow_ca=False):
    _require(
        isinstance(name, str) and name and not name.startswith("/"),
        "unsafe member path",
    )
    _require(
        not any(c in name for c in '\\:<>"|?*')
        and not any(ord(c) < 32 or ord(c) == 127 for c in name),
        "unsafe member path",
    )
    for part in name.split("/"):
        _require(
            part not in ("", ".", "..") and not part.endswith((".", " ")),
            "unsafe path component",
        )
        folded = part.casefold()
        _require(
            folded not in BLOCKED
            and not folded.startswith(".env")
            and (
                not folded.endswith((".pyc", ".pyo", ".pem", ".key"))
                or (allow_ca and name == "certifi/cacert.pem")
            ),
            "sensitive or development file",
        )
        _require(
            not re.fullmatch(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", folded),
            "Windows device path",
        )
    return name


def _unique(names, directories=(), allow_ca=False):
    seen = set()
    spellings = {}
    for name in names:
        folded = _name(name, allow_ca=allow_ca).casefold()
        _require(folded not in seen, "duplicate or case-conflicting member")
        seen.add(folded)
        parts = name.split("/")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            _require(
                spellings.setdefault(prefix.casefold(), prefix) == prefix,
                "case-conflicting directory prefix",
            )
    files = seen - {name.casefold() for name in directories}
    for name in seen:
        parts = name.split("/")
        _require(
            not any("/".join(parts[:i]) in files for i in range(1, len(parts))),
            "file/directory prefix conflict",
        )


def _regular(path, directory=False):
    info = path.lstat()
    _require(
        not info.st_file_attributes & 0x400 if hasattr(info, "st_file_attributes") else True,
        f"reparse point forbidden: {path}",
    )
    _require(
        stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode),
        f"unexpected link or special file: {path}",
    )
    return info


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inventory(root):
    """Sorted payload file hashes; fail closed on links and excluded files."""
    root = Path(root)
    _regular(root, directory=True)
    result = []
    for parent, directories, files in os.walk(root, followlinks=False):
        for directory in directories:
            child = Path(parent) / directory
            _name(child.relative_to(root).as_posix())
            _regular(child, directory=True)
        for filename in files:
            child = Path(parent) / filename
            name = _name(child.relative_to(root).as_posix())
            _require(
                name.casefold() != ARCHIVE_MANIFEST.casefold(),
                "reserved archive manifest name",
            )
            info = _regular(child)
            result.append({"path": name, "bytes": info.st_size, "sha256": sha256(child)})
    result.sort(key=lambda item: item["path"])
    _unique(item["path"] for item in result)
    return result


def _zip_info(name, mode=0o644):
    info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (stat.S_IFREG | mode) << 16
    return info


def create_archive(root, output):
    root, output = Path(root), Path(output)
    _require(
        not output.resolve().is_relative_to(root.resolve()),
        "archive must be outside payload",
    )
    members = inventory(root)
    manifest = json.dumps(
        {"schema_version": 1, "members": members}, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name in sorted([ARCHIVE_MANIFEST] + [item["path"] for item in members]):
            if name == ARCHIVE_MANIFEST:
                archive.writestr(_zip_info(name), manifest)
            else:
                source = root / name
                mode = 0o755 if _regular(source).st_mode & 0o111 else 0o644
                with (
                    source.open("rb") as src,
                    archive.open(_zip_info(name, mode), "w") as dst,
                ):
                    while chunk := src.read(1024 * 1024):
                        dst.write(chunk)
    verify_archive(output)


def _record(record, field="path"):
    _keys(record, f"{field} bytes sha256", "file record")
    _name(record[field])
    _require(type(record["bytes"]) is int and record["bytes"] >= 0, "invalid byte length")
    _require(
        isinstance(record["sha256"], str) and HEX.fullmatch(record["sha256"]),
        "invalid SHA-256",
    )


def verify_archive(path):
    """Return exact expected payload members after hashing all ZIP contents."""
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            _unique(info.filename for info in infos)
            for info in infos:
                mode = info.external_attr >> 16
                _require(
                    not info.is_dir()
                    and stat.S_IFMT(mode) in (0, stat.S_IFREG)
                    and not info.flag_bits & 1,
                    "archive links/special files/encryption forbidden",
                )
            _require(
                ARCHIVE_MANIFEST in archive.namelist(),
                "missing archive member manifest",
            )
            _require(
                archive.getinfo(ARCHIVE_MANIFEST).file_size <= 16 * 1024 * 1024,
                "archive manifest too large",
            )
            manifest = _json(archive.read(ARCHIVE_MANIFEST))
            _keys(manifest, "schema_version members", "archive manifest")
            _require(
                type(manifest["schema_version"]) is int
                and manifest["schema_version"] == 1
                and isinstance(manifest["members"], list),
                "invalid archive schema",
            )
            members = manifest["members"]
            for record in members:
                _record(record)
            _unique(record["path"] for record in members)
            _require(
                members == sorted(members, key=lambda record: record["path"]),
                "unsorted member manifest",
            )
            _require(
                set(archive.namelist()) == {ARCHIVE_MANIFEST} | {r["path"] for r in members},
                "unexpected or missing archive members",
            )
            for record in members:
                _require(
                    archive.getinfo(record["path"]).file_size == record["bytes"],
                    "member length mismatch",
                )
                digest = hashlib.sha256()
                with archive.open(record["path"]) as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                _require(digest.hexdigest() == record["sha256"], "member digest mismatch")
            return members
    except (zipfile.BadZipFile, RuntimeError, EOFError) as exc:
        raise ValueError("invalid archive") from exc


def extract_archive(path, destination):
    """Verify before creating a fresh destination; existing roots are refused."""
    path, destination = Path(path), Path(destination)
    members = verify_archive(path)
    _require(
        not destination.exists() and not destination.is_symlink(),
        "destination must be fresh",
    )
    for parent in destination.absolute().parents:
        _regular(parent, directory=True)
    destination.mkdir()
    with zipfile.ZipFile(path) as archive:
        for record in members:
            target = destination / record["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(record["path"]) as src, target.open("xb") as dst:
                while chunk := src.read(1024 * 1024):
                    dst.write(chunk)
            target.chmod(
                0o755 if archive.getinfo(record["path"]).external_attr >> 16 & 0o111 else 0o644
            )


def artifact_record(path, kind):
    path = Path(path)
    info = _regular(path)
    _name(path.name)
    return {
        "kind": kind,
        "filename": path.name,
        "content_type": (
            "application/zip"
            if path.suffix in (".zip", ".whl")
            else "application/gzip"
            if path.name.endswith(".tar.gz")
            else "application/json"
        ),
        "bytes": info.st_size,
        "sha256": sha256(path),
    }


def _text(value, label):
    _require(
        isinstance(value, str)
        and value.strip() == value
        and bool(value)
        and not any(ord(c) < 32 for c in value),
        f"invalid {label}",
    )


def _local_file(root, name):
    _name(name)
    _require("/" not in name, "release files must be direct children")
    path = root / name
    _regular(path)
    return path


def verify_release(manifest_path):
    """Validate the strict release contract and local artifact bytes."""
    manifest_path = Path(manifest_path)
    _regular(manifest_path)
    _require(manifest_path.stat().st_size <= 1024 * 1024, "release manifest too large")
    data = _json(manifest_path.read_bytes())
    _keys(
        data,
        "schema_version application_version target source_revision source_dirty source_sha256 "
        "components python node rust runtime_manifest artifacts locks compatibility",
        "release manifest",
    )
    _require(
        type(data["schema_version"]) is int and data["schema_version"] == 1,
        "unsupported release schema",
    )
    _text(data["application_version"], "application version")
    _require(
        isinstance(data["target"], str) and data["target"] in TARGETS,
        "unsupported target",
    )
    _require(
        isinstance(data["source_revision"], str)
        and re.fullmatch(r"[0-9a-f]{40,64}", data["source_revision"]),
        "invalid source revision",
    )
    _require(
        type(data["source_dirty"]) is bool
        and isinstance(data["source_sha256"], str)
        and HEX.fullmatch(data["source_sha256"]),
        "invalid source identity",
    )
    _keys(data["components"], "cli backend frontend", "components")
    for version in data["components"].values():
        _text(version, "component version")
    python = data["python"]
    _keys(python, "version abi distribution", "python")
    _require(
        isinstance(python["version"], str) and re.fullmatch(r"3\.\d+\.\d+", python["version"]),
        "Python must have exact version",
    )
    _require(
        python["abi"] == "cp" + "".join(python["version"].split(".")[:2]),
        "Python ABI mismatch",
    )
    distribution = python["distribution"]
    if isinstance(distribution, dict):
        for key in ("version", "abi"):
            _require(
                key not in distribution or distribution[key] == python[key],
                "conflicting managed Python metadata",
            )
    _require(
        isinstance(distribution, dict)
        and {"url", "sha256", "bytes", "filename"} <= distribution.keys(),
        "invalid managed Python metadata",
    )
    _record({key: distribution[key] for key in ("filename", "bytes", "sha256")}, "filename")
    _require(
        isinstance(distribution["url"], str)
        and distribution["url"].startswith("https://")
        and "/latest/" not in distribution["url"],
        "managed Python source must be pinned HTTPS",
    )
    _keys(data["node"], "version_range tested", "node")
    node_range = data["node"]["version_range"]
    _require(isinstance(node_range, str), "invalid Node range")
    bounds = re.fullmatch(r">=(\d+)\.(\d+)\.(\d+) <(\d+)(?:\.(\d+)\.(\d+))?", node_range)
    _require(bounds is not None, "Node range must have explicit lower and upper bounds")
    lower = tuple(int(value) for value in bounds.groups()[:3])
    upper = tuple(int(value or 0) for value in bounds.groups()[3:])
    _require((22, 13, 0) <= lower < upper, "unsupported Node range")
    _require(
        isinstance(data["node"]["tested"], list) and data["node"]["tested"],
        "missing tested Node versions",
    )
    for version in data["node"]["tested"]:
        _require(
            isinstance(version, str) and re.fullmatch(r"\d+\.\d+\.\d+", version),
            "invalid Node version",
        )
        _require(
            lower <= tuple(map(int, version.split("."))) < upper,
            "tested Node version outside declared range",
        )
    _keys(data["rust"], "compiler target", "rust")
    for value in data["rust"].values():
        _text(value, "Rust metadata")
    _require(
        data["rust"]["target"]
        == {
            "windows-x64": "x86_64-pc-windows-msvc",
            "linux-x64": "x86_64-unknown-linux-gnu",
            "macos-x64": "x86_64-apple-darwin",
            "macos-arm64": "aarch64-apple-darwin",
        }[data["target"]],
        "Rust target mismatch",
    )
    compatibility = data["compatibility"]
    _keys(compatibility, "os arch baseline", "compatibility")
    _require(
        (compatibility["os"], compatibility["arch"]) == TARGETS[data["target"]],
        "target compatibility mismatch",
    )
    _text(compatibility["baseline"], "compatibility baseline")
    _runtime_manifest(data["runtime_manifest"], data)
    artifacts = data["artifacts"]
    _require(isinstance(artifacts, list) and artifacts, "missing artifacts")
    names, kinds = [], []
    archives = {}
    for record in artifacts:
        _keys(record, "kind filename content_type bytes sha256", "artifact")
        _record({key: record[key] for key in ("filename", "bytes", "sha256")}, "filename")
        _text(record["kind"], "artifact kind")
        _require(
            record["content_type"] in ("application/zip", "application/json", "application/gzip"),
            "invalid artifact content type",
        )
        expected_type = {
            "cli": "application/zip",
            "application": "application/zip",
            "wheelhouse": "application/zip",
            "backend-wheel": "application/zip",
            "lock": "application/json",
            "licenses": "application/json",
            "python": "application/gzip",
        }
        _require(
            record["kind"] in expected_type
            and record["content_type"] == expected_type[record["kind"]],
            "artifact kind/content type mismatch",
        )
        expected_suffix = (
            ".whl"
            if record["kind"] == "backend-wheel"
            else {
                "application/zip": ".zip",
                "application/json": ".json",
                "application/gzip": ".tar.gz",
            }[record["content_type"]]
        )
        _require(
            record["filename"].endswith(expected_suffix),
            "artifact filename/content type mismatch",
        )
        path = _local_file(manifest_path.parent, record["filename"])
        _require(
            path.stat().st_size == record["bytes"] and sha256(path) == record["sha256"],
            "artifact byte/digest mismatch",
        )
        if record["content_type"] == "application/zip":
            if path.suffix == ".whl":
                verify_wheel(path)
            else:
                archives[record["kind"]] = verify_archive(path)
                if record["kind"] == "application":
                    with zipfile.ZipFile(path) as archive:
                        _require(
                            "manifest.json" in archive.namelist()
                            and _json(archive.read("manifest.json")) == data["runtime_manifest"],
                            "application runtime manifest mismatch",
                        )
        names.append(record["filename"])
        kinds.append(record["kind"])
    _unique(names)
    _require(len(kinds) == len(set(kinds)), "duplicate artifact kind")
    _require(
        set(kinds)
        == {
            "cli",
            "application",
            "wheelhouse",
            "backend-wheel",
            "lock",
            "licenses",
            "python",
        },
        "missing or unexpected artifact kinds",
    )
    managed = next(record for record in artifacts if record["kind"] == "python")
    _require(
        all(managed[key] == distribution[key] for key in ("filename", "bytes", "sha256")),
        "managed Python artifact differs from pinned distribution",
    )
    _application_resources(archives["application"], data)
    _keys(data["locks"], "filename sha256", "locks")
    lock = _local_file(manifest_path.parent, data["locks"]["filename"])
    _require(
        isinstance(data["locks"]["sha256"], str)
        and HEX.fullmatch(data["locks"]["sha256"])
        and sha256(lock) == data["locks"]["sha256"],
        "lock digest mismatch",
    )
    _require(
        any(
            r["filename"] == lock.name and r["sha256"] == data["locks"]["sha256"] for r in artifacts
        ),
        "lock must be a recorded artifact",
    )
    _wheelhouse_resources(manifest_path.parent, data, lock, archives["wheelhouse"])
    return data


def _wheelhouse_resources(root, release, lock_path, members):
    lock = _json(lock_path.read_bytes())
    _keys(
        lock,
        "schema_version target python_version inputs_sha256 resolver wheels",
        "dependency lock",
    )
    _require(
        type(lock["schema_version"]) is int
        and lock["schema_version"] == 1
        and lock["target"] == release["target"]
        and lock["python_version"] == release["python"]["version"],
        "dependency lock target/Python mismatch",
    )
    _require(isinstance(lock["wheels"], list) and lock["wheels"], "missing locked wheels")
    expected = {}
    package_names = set()
    for wheel in lock["wheels"]:
        _keys(wheel, "name version filename bytes sha256 url", "locked wheel")
        _record({key: wheel[key] for key in ("filename", "bytes", "sha256")}, "filename")
        _require(
            "/" not in wheel["filename"] and wheel["filename"].endswith(".whl"),
            "unsafe locked wheel filename",
        )
        _require(
            isinstance(wheel["name"], str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", wheel["name"]),
            "invalid locked package name",
        )
        _require(
            isinstance(wheel["version"], str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.!+_-]*", wheel["version"]),
            "invalid locked package version",
        )
        canonical = re.sub(r"[-_.]+", "-", wheel["name"]).lower()
        _require(
            canonical not in package_names and wheel["filename"] not in expected,
            "duplicate locked wheel",
        )
        package_names.add(canonical)
        expected[wheel["filename"]] = wheel
    _unique(expected)
    records = {member["path"]: member for member in members}
    _require(
        set(records) == {"lock.json", "requirements.txt"} | {"wheels/" + name for name in expected},
        "wheelhouse members differ from dependency lock",
    )
    _require(
        records["lock.json"]["sha256"] == sha256(lock_path)
        and records["lock.json"]["bytes"] == lock_path.stat().st_size,
        "wheelhouse lock differs from release lock",
    )
    requirements = "--only-binary=:all:\n--require-hashes\n" + "".join(
        f"{wheel['name']}=={wheel['version']} --hash=sha256:{wheel['sha256']}\n"
        for wheel in sorted(lock["wheels"], key=lambda wheel: wheel["name"])
    )
    archive_path = root / next(
        record["filename"] for record in release["artifacts"] if record["kind"] == "wheelhouse"
    )
    with (
        zipfile.ZipFile(archive_path) as archive,
        tempfile.TemporaryDirectory(prefix="mlstudio-wheel-verification-") as temporary,
    ):
        _require(
            archive.read("requirements.txt").decode("utf-8").replace("\r\n", "\n") == requirements,
            "wheelhouse requirements differ from dependency lock",
        )
        for filename, wheel in expected.items():
            member = "wheels/" + filename
            _require(
                all(records[member][key] == wheel[key] for key in ("bytes", "sha256")),
                "wheelhouse wheel differs from dependency lock",
            )
            target = Path(temporary) / filename
            with archive.open(member) as src, target.open("xb") as dst:
                while chunk := src.read(1024 * 1024):
                    dst.write(chunk)
            verify_wheel(target)
            target.unlink()


def _application_resources(members, release):
    records = {record["path"]: record for record in members}
    runtime = release["runtime_manifest"]
    backend = runtime["backend"]["resources"]
    frontend = runtime["frontend"]["entry"].rsplit("/", 1)[0]
    required = [
        backend + "/alembic.ini",
        backend + "/alembic/env.py",
        runtime["frontend"]["entry"],
        *runtime["control"].values(),
    ]
    required += [
        frontend + "/" + suffix
        for suffix in (
            "package.json",
            ".next/BUILD_ID",
            "node_modules/next/package.json",
            "public/monaco/assets/editor.worker.js",
            "public/monaco/LICENSE",
            "public/monaco/ThirdPartyNotices.txt",
        )
    ]
    for name in required:
        _require(
            name in records and records[name]["bytes"] > 0,
            f"missing application resource: {name}",
        )
    for prefix, suffix in [
        (backend + "/alembic/versions/", ".py"),
        (frontend + "/.next/static/", ""),
    ]:
        _require(
            any(
                name.startswith(prefix) and name.endswith(suffix) and record["bytes"] > 0
                for name, record in records.items()
            ),
            f"missing application resource tree: {prefix}",
        )
    wheel = next(record for record in release["artifacts"] if record["kind"] == "backend-wheel")
    embedded = records.get(backend + "/" + wheel["filename"])
    _require(
        embedded is not None and all(embedded[key] == wheel[key] for key in ("bytes", "sha256")),
        "embedded backend wheel differs from release wheel",
    )


def verify_wheel(path):
    """Validate standard wheel RECORD hashes and safe regular-file members."""
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            directories = {info.filename[:-1] for info in infos if info.is_dir()}
            _unique(
                (info.filename[:-1] if info.is_dir() else info.filename for info in infos),
                directories=directories,
                allow_ca=True,
            )
            for info in infos:
                _require(
                    stat.S_IFMT(info.external_attr >> 16)
                    in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG)
                    and not info.flag_bits & 1,
                    "wheel links/special files/encryption forbidden",
                )
                _require(
                    not info.is_dir() or info.file_size == 0,
                    "nonempty wheel directory entry",
                )
            files = {info.filename for info in infos if not info.is_dir()}
            if "certifi/cacert.pem" in files:
                metadata = [name for name in files if name.endswith(".dist-info/METADATA")]
                _require(
                    len(metadata) == 1
                    and email.message_from_bytes(archive.read(metadata[0]))["Name"] == "certifi",
                    "public CA bundle requires certifi wheel identity",
                )
                bundle = archive.read("certifi/cacert.pem")
                _require(
                    b"-----BEGIN CERTIFICATE-----" in bundle
                    and b"-----END CERTIFICATE-----" in bundle
                    and not re.search(rb"-----BEGIN [^-\r\n]*PRIVATE KEY-----", bundle),
                    "invalid public CA bundle or embedded private key",
                )
            records = [i.filename for i in infos if i.filename.endswith(".dist-info/RECORD")]
            _require(len(records) == 1, "wheel requires one RECORD")
            record_name = records[0]
            _require(
                archive.getinfo(record_name).file_size <= 16 * 1024 * 1024,
                "wheel RECORD too large",
            )
            rows = list(csv.reader(io.StringIO(archive.read(record_name).decode("utf-8"))))
            _require(all(len(row) == 3 for row in rows), "invalid wheel RECORD")
            _unique((row[0] for row in rows), allow_ca=True)
            _require({row[0] for row in rows} == files, "wheel RECORD member mismatch")
            for name, digest, size in rows:
                if name == record_name:
                    _require(digest == size == "", "RECORD must not hash itself")
                    continue
                _require(
                    digest.startswith("sha256=") and size.isdecimal(),
                    "wheel RECORD requires SHA-256 and length",
                )
                info = archive.getinfo(name)
                _require(info.file_size == int(size), "wheel member length mismatch")
                hasher = hashlib.sha256()
                with archive.open(name) as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        hasher.update(chunk)
                expected = base64.urlsafe_b64encode(hasher.digest()).decode().rstrip("=")
                _require(digest == "sha256=" + expected, "wheel member digest mismatch")
            return sorted(files)
    except (zipfile.BadZipFile, UnicodeError, csv.Error, RuntimeError, EOFError) as exc:
        raise ValueError("invalid wheel") from exc


def _runtime_manifest(runtime, release):
    _keys(
        runtime,
        "schema_version application_version os arch python node_major backend frontend control",
        "runtime manifest",
    )
    _require(
        type(runtime["schema_version"]) is int and runtime["schema_version"] == 1,
        "invalid runtime schema",
    )
    _require(
        runtime["application_version"] == release["application_version"]
        and (runtime["os"], runtime["arch"]) == TARGETS[release["target"]],
        "runtime release mismatch",
    )
    _keys(runtime["python"], "executable version", "runtime python")
    _name(runtime["python"]["executable"])
    _require(
        runtime["python"]["version"] == release["python"]["version"],
        "runtime Python mismatch",
    )
    _require(
        type(runtime["node_major"]) is int and runtime["node_major"] >= 22,
        "invalid runtime Node major",
    )
    _require(
        any(int(v.split(".")[0]) == runtime["node_major"] for v in release["node"]["tested"]),
        "runtime Node major untested",
    )
    backend, frontend = runtime["backend"], runtime["frontend"]
    _keys(backend, "version factory resources port", "runtime backend")
    _keys(frontend, "version entry port api_base_url", "runtime frontend")
    _keys(runtime["control"], "bridge node_signals", "runtime control")
    _require(
        backend["version"] == release["components"]["backend"]
        and frontend["version"] == release["components"]["frontend"],
        "runtime component mismatch",
    )
    _require(backend["factory"] == "mlstudio.main:create_app", "invalid backend factory")
    for value in (
        backend["resources"],
        frontend["entry"],
        *runtime["control"].values(),
    ):
        _name(value)
    _require(
        all(type(c["port"]) is int and 1 <= c["port"] <= 65535 for c in (backend, frontend))
        and backend["port"] != frontend["port"],
        "invalid runtime ports",
    )
    _require(
        frontend["api_base_url"] == f"http://127.0.0.1:{backend['port']}/api/v1",
        "frontend API mismatch",
    )
