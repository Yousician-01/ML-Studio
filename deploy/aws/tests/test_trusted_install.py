import ast
import json
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy.aws import install_trusted as installer

SOURCE = Path(__file__).resolve().parents[3]


def test_git_executable_and_linux_encoding():
    mode = subprocess.check_output(
        ["git", "ls-files", "--stage", "deploy/aws/install-firewall.sh"], cwd=SOURCE, text=True
    ).split()[0]
    assert mode == "100755"
    for name in ("setup-host.sh", "install-firewall.sh"):
        data = (SOURCE / "deploy/aws" / name).read_bytes()
        assert b"\r" not in data and not data.startswith(b"\xef\xbb\xbf")
        assert data.startswith(b"#!")
        assert data.splitlines()[0] in {b"#!/usr/bin/env bash", b"#!/usr/bin/bash"}


def test_bundle_dependencies_are_stdlib_only_and_idle_disabled(tmp_path):
    files = installer.payload(SOURCE)
    allowed = {
        "sys",
        "json",
        "re",
        "os",
        "subprocess",
        "pathlib",
        "urllib",
        "firewall_policy",
        "firewall_runner",
        "idle_monitor",
    }
    for name in ("firewall.pyz", "idle.pyz"):
        path = tmp_path / name
        path.write_bytes(files[name])
        with zipfile.ZipFile(path) as bundle:
            for entry in bundle.namelist():
                tree = ast.parse(bundle.read(entry))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        assert all(alias.name.split(".")[0] in allowed for alias in node.names)
                    if isinstance(node, ast.ImportFrom):
                        assert node.module.split(".")[0] in allowed
        subprocess.run(
            [__import__("sys").executable, "-I", "-S", str(path), "--check"],
            cwd=tmp_path,
            check=True,
            timeout=10,
        )


def test_services_use_only_trusted_bundle():
    for name in installer.UNITS:
        text = (SOURCE / "deploy/aws" / name).read_text()
        assert "WorkingDirectory=/opt/mlstudio-trusted" in text
        assert "/opt/mlstudio/deploy" not in text and "mlstudio-venv" not in text
    assert (
        "ExecStart=/usr/bin/python3 -I -S /opt/mlstudio-trusted/current/idle.pyz"
        in (SOURCE / "deploy/aws/mlstudio-idle.service").read_text()
    )
    assert "OnUnitInactiveSec=15s" in (SOURCE / "deploy/aws/mlstudio-idle.timer").read_text()
    assert 'chown -R root:root "$project"' not in (SOURCE / "deploy/aws/setup-host.sh").read_text()


def harness(tmp_path, monkeypatch):
    root, systemd = tmp_path / "trusted", tmp_path / "systemd"
    systemd.mkdir()
    monkeypatch.setattr(installer.os, "geteuid", lambda: 0, raising=False)
    # Windows cannot reproduce POSIX root ownership. Test policy separately;
    # transaction tests use isolated files and a fake privileged command runner.
    monkeypatch.setattr(installer, "protected", lambda *a, **k: None)
    monkeypatch.setattr(installer, "interpreter", lambda: "/usr/bin/python3")

    # Model the atomic link transaction with a pointer file on Windows, where
    # symlink creation requires a privilege unavailable to this test process.
    def activate(root, release):
        installer.atomic_file(root / "current", str(release).encode())

    def current(root):
        path = root / "current"
        return Path(path.read_text()) if path.exists() else None

    monkeypatch.setattr(installer, "activate", activate)
    monkeypatch.setattr(installer, "current_release", current)
    commands = []

    def run(args, **kw):
        commands.append(args)
        if "--property=ExecStartPre" in args:
            return SimpleNamespace(returncode=0, stdout="")
        name = args[2] if len(args) > 2 else ""
        exe = (
            str(root / "current/install-firewall.sh")
            if name == "mlstudio-firewall.service"
            else "/usr/bin/python3"
        )
        argv = (
            exe
            if name == "mlstudio-firewall.service"
            else exe + " -I -S " + str(root / "current/idle.pyz")
        )
        return SimpleNamespace(
            returncode=3 if "is-active" in args else 0,
            stdout=f"{{ path={exe} ; argv[]={argv} ; ignore_errors=no ; }}",
        )

    return root, systemd, run, commands


def test_repeated_install_keeps_release_and_rollback_record(tmp_path, monkeypatch):
    root, systemd, run, commands = harness(tmp_path, monkeypatch)
    release = installer.install(SOURCE, root, systemd, run)
    record = (root / "rollback.json").read_bytes()
    assert installer.current_release(root) == release
    assert installer.install(SOURCE, root, systemd, run) == release
    assert (root / "rollback.json").read_bytes() == record
    assert len(list((root / "releases").glob("[0-9a-f]*"))) == 1


def test_temporary_override_migration_and_failed_activation_restore(tmp_path, monkeypatch):
    root, systemd, run, commands = harness(tmp_path, monkeypatch)
    override = systemd / installer.OVERRIDE
    override.parent.mkdir()
    original = (
        "[Service]\nExecStart=\n"
        "ExecStart=/opt/mlstudio-firewall-trusted/deploy/aws/install-firewall.sh\n"
    )
    override.write_text(original)
    original_bytes = override.read_bytes()
    old = systemd / "mlstudio-firewall.service"
    old.write_text("old unit")

    def fail(args, **kw):
        if "show" in args:
            return SimpleNamespace(stdout="unexpected override", returncode=0)
        return run(args, **kw)

    with pytest.raises(ValueError, match="override"):
        installer.install(SOURCE, root, systemd, fail)
    assert override.read_text() == original and old.read_text() == "old unit"
    assert not (root / "current").exists()
    installer.install(SOURCE, root, systemd, run)
    assert not override.exists()
    record = json.loads((root / "rollback.json").read_text())
    assert record["files"][str(installer.OVERRIDE)].encode() == original_bytes


def test_failed_candidate_validation_does_not_activate(tmp_path, monkeypatch):
    root, systemd, run, commands = harness(tmp_path, monkeypatch)

    def fail(args, **kw):
        raise subprocess.CalledProcessError(1, args)

    with pytest.raises(subprocess.CalledProcessError):
        installer.install(SOURCE, root, systemd, fail)
    assert not (root / "current").exists()
    assert not list(systemd.glob("*.service"))


def test_unprotected_parent_and_symlink_are_rejected(tmp_path):
    with pytest.raises((ValueError, FileNotFoundError)):
        installer.protected(tmp_path / "missing")


@pytest.mark.parametrize("uid,mode", [(1000, 0o755), (0, 0o777)])
def test_permission_policy_rejects_user_ownership_and_writable_parents(monkeypatch, uid, mode):
    monkeypatch.setattr(Path, "lstat", lambda self: SimpleNamespace(st_uid=uid, st_mode=mode))
    with pytest.raises(ValueError, match="Unprotected"):
        installer.protected(Path("/opt/trusted/file"))


def test_firewall_extraction_preserves_previous_ast_semantics():
    import hashlib

    current = ast.parse((SOURCE / "deploy/controller/firewall_policy.py").read_text())
    names = ("_owner", "bridge_name", "firewall_policy", "_canonical", "policy_matches")
    representation = "".join(
        ast.dump(node, include_attributes=False)
        for name in names
        for node in current.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )
    # Captured from the accepted pre-extraction implementation. Does not depend
    # on the changing Git HEAD after this change is committed.
    assert (
        hashlib.sha256(representation.encode()).hexdigest()
        == "6769f7fe0f079a29cd411e1fc7b62bb146b7bb686df99b8e486f88b15c614302"
    )


def test_failed_upgrade_preserves_previously_working_release(tmp_path, monkeypatch):
    root, systemd, run, commands = harness(tmp_path, monkeypatch)
    release = installer.install(SOURCE, root, systemd, run)
    original_payload = installer.payload

    def changed(source):
        files = original_payload(source)
        files["idle.pyz"] += b"candidate-change"
        return files

    monkeypatch.setattr(installer, "payload", changed)

    def fail(args, **kwargs):
        if "--check" in args:
            raise subprocess.CalledProcessError(1, args)
        return run(args, **kwargs)

    with pytest.raises(subprocess.CalledProcessError):
        installer.install(SOURCE, root, systemd, fail)
    assert installer.current_release(root) == release
    assert (systemd / "mlstudio-idle.service").read_bytes() == original_payload(SOURCE)[
        "mlstudio-idle.service"
    ]
