"""Install reviewed privileged artifacts. Run with /usr/bin/python3 -I as root."""

import argparse
import ast
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import zipfile
from pathlib import Path

ROOT = Path("/opt/mlstudio-trusted")
UNITS = ("mlstudio-firewall.service", "mlstudio-idle.service")
OVERRIDE = Path("mlstudio-firewall.service.d/10-trusted-execution.conf")


def protected(path, executable=False):
    """Check every parent, allowing only root-controlled interpreter symlinks."""
    path = Path(path)
    for part in [path, *path.parents]:
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("Unprotected trusted path: " + str(part))
    if executable and not os.access(path, os.X_OK):
        raise ValueError("Trusted executable is not executable")


def interpreter():
    link = Path("/usr/bin/python3")
    # The Ubuntu interpreter itself is normally a symlink. Validate its parents
    # and the complete resolved executable separately from regular bundle files.
    protected(link.parent)
    info = link.lstat()
    if info.st_uid != 0:
        raise ValueError("Untrusted interpreter link")
    protected(link.resolve(strict=True), executable=True)
    for command in ("/usr/bin/bash", "/usr/bin/systemctl", "/usr/sbin/nft"):
        protected(Path(command).resolve(strict=True), executable=True)
    return str(link)


def archive(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as bundle:
        for name, data in sorted(files.items()):
            ast.parse(data.decode("utf-8"), filename=name)
            entry = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            bundle.writestr(entry, data)
    return output.getvalue()


def payload(source):
    source = Path(source)
    # Snapshot the reviewed source bytes before any activation. Runtime bundles
    # never import the application checkout, venv or its third-party packages.
    policy = (source / "deploy/controller/firewall_policy.py").read_bytes()
    firewall = (source / "deploy/aws/firewall_runner.py").read_bytes()
    idle = (source / "deploy/aws/idle_monitor.py").read_bytes()
    firewall_main = b"""import sys
from firewall_runner import main
from firewall_policy import firewall_policy, policy_matches
if sys.argv[1:] == ['--check']:
    policy = firewall_policy('a'*12)
    assert policy_matches(policy, policy)
elif sys.argv[1:]:
    raise SystemExit('Unexpected arguments')
else:
    main()
"""
    idle_main = b"""import sys
from idle_monitor import check, main
if sys.argv[1:] == ['--check']:
    assert check({}) is False
elif sys.argv[1:]:
    raise SystemExit('Unexpected arguments')
else:
    main()
"""
    result = {
        "firewall.pyz": archive(
            {
                "__main__.py": firewall_main,
                "firewall_runner.py": firewall,
                "firewall_policy.py": policy,
            }
        ),
        "idle.pyz": archive({"__main__.py": idle_main, "idle_monitor.py": idle}),
        "install-firewall.sh": (source / "deploy/aws/install-firewall.sh").read_bytes(),
    }
    for name in UNITS:
        result[name] = (source / "deploy/aws" / name).read_bytes()
    for name, data in result.items():
        if name.endswith((".sh", ".service")):
            if data.startswith(b"\xef\xbb\xbf") or b"\r" in data or not data.endswith(b"\n"):
                raise ValueError("Invalid Linux artifact encoding")
    return result


def atomic_file(path, data, mode=0o644):
    fd, temporary = tempfile.mkstemp(prefix=".mlstudio-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def activate(root, release):
    link = root / ".current-next"
    if link.exists() or link.is_symlink():
        raise ValueError("Another activation is pending")
    link.symlink_to(release.relative_to(root), target_is_directory=True)
    try:
        os.replace(link, root / "current")
    finally:
        if link.is_symlink():
            link.unlink()


def current_release(root):
    current = root / "current"
    if current.is_symlink():
        previous = current.resolve(strict=True)
        if previous.parent != root / "releases":
            raise ValueError("Unexpected trusted current target")
        protected(previous)
        return previous
    if current.exists():
        raise ValueError("Trusted current must be a managed link")
    return None


def verify_services(root, run):
    commands = {
        "mlstudio-firewall.service": (
            str(root / "current/install-firewall.sh"),
            str(root / "current/install-firewall.sh"),
        ),
        "mlstudio-idle.service": (
            "/usr/bin/python3",
            "/usr/bin/python3 -I -S " + str(root / "current/idle.pyz"),
        ),
    }
    for name, (executable, arguments) in commands.items():
        result = run(
            ["/usr/bin/systemctl", "show", name, "--property=ExecStart", "--value"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        if (
            f"path={executable} ;" not in result.stdout
            or f"argv[]={arguments} ;" not in result.stdout
        ):
            raise ValueError("Effective service override selects an unexpected command")
        auxiliary = run(
            [
                "/usr/bin/systemctl",
                "show",
                name,
                "--property=ExecStartPre",
                "--property=ExecStartPost",
                "--property=ExecCondition",
                "--property=ExecStop",
                "--property=ExecStopPost",
                "--property=ExecReload",
                "--value",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        if auxiliary.stdout.strip():
            raise ValueError("Unexpected privileged service auxiliary command")


def install(source, root=ROOT, systemd=Path("/etc/systemd/system"), run=subprocess.run):
    if os.geteuid() != 0:
        raise ValueError("Root required")
    python = interpreter()
    protected(root.parent)
    protected(systemd)
    root.mkdir(mode=0o755, exist_ok=True)
    protected(root)
    releases = root / "releases"
    releases.mkdir(mode=0o755, exist_ok=True)
    protected(releases)
    files = payload(source)
    digest = hashlib.sha256()
    for name, data in sorted(files.items()):
        digest.update(name.encode() + b"\0" + data + b"\0")
    release = releases / digest.hexdigest()
    if not release.exists():
        stage = Path(tempfile.mkdtemp(prefix=".candidate-", dir=releases))
        try:
            os.chmod(stage, 0o755)
            for name, data in files.items():
                atomic_file(stage / name, data, 0o755 if name.endswith(".sh") else 0o644)
            for name in ("firewall.pyz", "idle.pyz"):
                run(
                    [python, "-I", "-S", str(stage / name), "--check"],
                    check=True,
                    timeout=15,
                    cwd="/",
                    env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
                )
            run(["/usr/bin/bash", "-n", str(stage / "install-firewall.sh")], check=True, timeout=10)
            os.rename(stage, release)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    for name, data in files.items():
        path = release / name
        protected(path, executable=name.endswith(".sh"))
        if path.read_bytes() != data:
            raise ValueError("Trusted release contents differ")
    # Verify imports again on idempotent installation, including interpreter updates.
    for name in ("firewall.pyz", "idle.pyz"):
        run(
            [python, "-I", "-S", str(release / name), "--check"],
            check=True,
            timeout=15,
            cwd="/",
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
        )
    for name in ("mlstudio-controller.service", "mlstudio-idle.timer", "mlstudio-idle.service"):
        status = run(["/usr/bin/systemctl", "is-active", "--quiet", name], check=False, timeout=10)
        if status.returncode not in (3, 4):
            raise ValueError("Stop controller and idle timer/service before privileged upgrade")
    current = root / "current"
    previous = current_release(root)
    override = systemd / OVERRIDE
    backups = {}
    targets = [systemd / name for name in UNITS] + [override]
    for target in targets:
        if target.exists() or target.is_symlink():
            protected(target)
            backups[str(target.relative_to(systemd))] = target.read_bytes().decode("utf-8")
    if override.exists():
        text = override.read_text()
        if "/opt/mlstudio-firewall-trusted/" not in text or any(
            line.strip()
            and not line.lstrip().startswith(("#", "[Service]", "ExecStart=", "WorkingDirectory="))
            for line in text.splitlines()
        ):
            raise ValueError("Unknown override requires operator review")
    if (
        previous == release
        and not override.exists()
        and all((systemd / name).read_bytes() == files[name] for name in UNITS)
    ):
        verify_services(root, run)
        return release
    # Persist rollback material before changing any active path or unit.
    record = {
        "previous": str(previous) if previous else None,
        "files": backups,
        "absent": [str(t.relative_to(systemd)) for t in targets if not t.exists()],
    }
    atomic_file(root / "rollback.json", json.dumps(record).encode(), 0o600)
    try:
        activate(root, release)
        for name in UNITS:
            atomic_file(systemd / name, files[name])
        if override.exists():
            override.unlink()
        run(["/usr/bin/systemctl", "daemon-reload"], check=True, timeout=20)
        verify_services(root, run)
    except BaseException:
        for name in UNITS:
            target = systemd / name
            if name in backups:
                atomic_file(target, backups[name].encode())
            elif target.exists():
                target.unlink()
        if str(OVERRIDE) in backups:
            atomic_file(override, backups[str(OVERRIDE)].encode())
        if previous:
            activate(root, previous)
        elif current.exists() or current.is_symlink():
            current.unlink()
        run(["/usr/bin/systemctl", "daemon-reload"], check=False, timeout=20)
        raise
    return release


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Root required")
    import fcntl

    protected(ROOT.parent)
    ROOT.mkdir(mode=0o755, exist_ok=True)
    protected(ROOT)
    descriptor = os.open(ROOT / "install.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print(install(args.source))


if __name__ == "__main__":
    main()
