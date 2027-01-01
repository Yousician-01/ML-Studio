"""One filesystem resource tree for migration execution and revision validation."""

import tomllib
from importlib.resources import files
from pathlib import Path

from alembic.config import Config

from mlstudio.core.config import Settings


def _validated(root: Path) -> Path:
    root = root.resolve()
    if (
        not (root / "alembic.ini").is_file()
        or not (root / "alembic/env.py").is_file()
        or not (root / "alembic/versions").is_dir()
        or not any((root / "alembic/versions").glob("*.py"))
    ):
        raise RuntimeError("Backend migration resources are missing or incomplete")
    return root


def resource_root(settings: Settings | None = None) -> Path:
    settings = settings or Settings()
    if settings.resource_root is not None:
        return _validated(settings.resource_root)

    # Installed wheels are unpacked by Python installers. Do not borrow assets
    # beside a venv, or leave a temporary importlib extraction alive indefinitely.
    bundled = files("mlstudio").joinpath("_resources")
    if bundled.is_dir():
        if not isinstance(bundled, Path):
            raise RuntimeError("Backend migration resources require an unpacked installation")
        return _validated(bundled)

    module = Path(__file__).resolve()
    backend = module.parents[3]
    # Fallback is only the actual src-layout development package, with matching
    # project metadata, never the similarly positioned parent of site-packages.
    if module == backend / "src/mlstudio/db/resources.py":
        try:
            project = tomllib.loads((backend / "pyproject.toml").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            project = {}
        if project.get("project", {}).get("name") == "mlstudio":
            return _validated(backend)
    raise RuntimeError(
        "Backend migration resources are unavailable; install the complete wheel "
        "or set MLSTUDIO_RESOURCE_ROOT to an absolute resource directory"
    )


def alembic_config(settings: Settings | None = None) -> Config:
    settings = settings or Settings()
    root = resource_root(settings)
    config = Config(str(root / "alembic.ini"))
    # Always use this tree even when an external ini names a different location.
    config.set_main_option("script_location", str(root / "alembic").replace("%", "%%"))
    config.attributes["settings"] = settings
    return config
