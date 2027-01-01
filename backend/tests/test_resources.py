import importlib.util
import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, text

from alembic import command
from mlstudio.core.config import Settings
from mlstudio.db import revision

BACKEND = Path(__file__).resolve().parents[1]


def stage_resources(destination):
    destination.mkdir()
    shutil.copy2(BACKEND / "alembic.ini", destination)
    shutil.copytree(BACKEND / "alembic", destination / "alembic")
    return destination


def test_source_checkout_heads():
    assert revision.required_heads() == ("0009_multiclass",)


def test_explicit_resources_and_revision_cache(tmp_path):
    root = stage_resources(tmp_path / "resources")
    settings = Settings(resource_root=root)
    assert revision.required_heads(settings) == ("0009_multiclass",)
    other = stage_resources(tmp_path / "other")
    (other / "alembic/versions/0010_test.py").write_text(
        "revision = '0010_test'\ndown_revision = '0009_multiclass'\n", encoding="utf-8"
    )
    assert revision.required_heads(Settings(resource_root=other)) == ("0010_test",)


def test_resource_override_requires_absolute_path():
    with pytest.raises(ValidationError, match="absolute"):
        Settings(resource_root=Path("relative"))


@pytest.mark.parametrize("missing", ["alembic.ini", "alembic/env.py", "alembic/versions"])
def test_incomplete_override_never_falls_back(tmp_path, missing):
    root = stage_resources(tmp_path / "resources")
    path = root / missing
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
    with pytest.raises(RuntimeError, match="migration resources"):
        revision.required_heads(Settings(resource_root=root))


def test_invalid_or_empty_revisions_fail_closed(tmp_path):
    root = stage_resources(tmp_path / "resources")
    for path in (root / "alembic/versions").glob("*.py"):
        path.unlink()
    with pytest.raises(RuntimeError, match="migration"):
        revision.required_heads(Settings(resource_root=root))


def test_broken_revision_graph_is_rejected(tmp_path):
    root = stage_resources(tmp_path / "resources")
    (root / "alembic/versions/0010_broken.py").write_text(
        "revision = '0010_broken'\ndown_revision = 'absent_revision'\n", encoding="utf-8"
    )
    with pytest.warns(UserWarning, match="absent_revision"), pytest.raises(KeyError):
        revision.required_heads(Settings(resource_root=root))


def test_missing_wheel_assets_do_not_accept_venv_parent(tmp_path, monkeypatch):
    from mlstudio.db import resources

    installed = tmp_path / "env/Lib/site-packages/mlstudio"
    (installed / "db").mkdir(parents=True)
    stage_resources(tmp_path / "env/Lib/staged")
    shutil.move(tmp_path / "env/Lib/staged/alembic", tmp_path / "env/Lib/alembic")
    monkeypatch.setattr(resources, "files", lambda _package: installed)
    monkeypatch.setattr(resources, "__file__", str(installed / "db/resources.py"))
    with pytest.raises(RuntimeError, match="migration resources"):
        resources.resource_root(Settings())


def test_bundled_resources_without_source_checkout(tmp_path, monkeypatch):
    from mlstudio.db import resources

    package = tmp_path / "mlstudio"
    package.mkdir()
    root = stage_resources(package / "_resources")
    monkeypatch.setattr(resources, "files", lambda _package: package)
    monkeypatch.setattr(resources, "__file__", str(package / "db/resources.py"))
    assert resources.resource_root(Settings()) == root
    assert revision.required_heads() == ("0009_multiclass",)


def test_config_and_readiness_use_selected_tree_with_external_database(tmp_path):
    from mlstudio.db.resources import alembic_config

    root = stage_resources(tmp_path / "resources")
    database = tmp_path / "external.sqlite"
    settings = Settings(resource_root=root, database_url=f"sqlite:///{database.as_posix()}")
    command.upgrade(alembic_config(settings), "head")
    engine = create_engine(settings.resolved_database_url)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE sentinel (value TEXT)"))
        connection.execute(text("INSERT INTO sentinel VALUES ('retained')"))
        assert revision.migration_message(connection, settings) is None
        connection.execute(text("UPDATE alembic_version SET version_num='unknown_newer'"))
        assert "migration required" in revision.migration_message(connection, settings)
        assert connection.execute(text("SELECT value FROM sentinel")).scalar() == "retained"
    engine.dispose()


def test_application_readiness_honors_settings_resource_tree(client, tmp_path):
    root = stage_resources(tmp_path / "resources")
    (root / "alembic/versions/0010_test.py").write_text(
        "revision = '0010_test'\ndown_revision = '0009_multiclass'\n", encoding="utf-8"
    )
    client.app.state.settings.resource_root = root
    response = client.get("/api/v1/projects")
    assert response.status_code == 503
    assert "0010_test" in response.json()["detail"]


def test_external_ini_cannot_select_a_different_tree(tmp_path):
    from mlstudio.db.resources import alembic_config

    root = stage_resources(tmp_path / "resources")
    (root / "alembic.ini").write_text(
        "[alembic]\nscript_location = missing-migrations\n", encoding="utf-8"
    )
    settings = Settings(resource_root=root)
    command.upgrade(alembic_config(settings), "head")
    with sqlite3.connect(settings.resolved_database_url.database) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0009_multiclass",
        )


def load_bridge():
    spec = importlib.util.spec_from_file_location(
        "mlstudio_cli_bridge", BACKEND.parent / "cli/bridge.py"
    )
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    return bridge


def test_bridge_migrates_selected_tree_with_backup(tmp_path, monkeypatch, capsys):
    root = stage_resources(tmp_path / "resources")
    database = tmp_path / "external.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE sentinel (value TEXT)")
        connection.execute("INSERT INTO sentinel VALUES ('retained')")
    monkeypatch.setenv("MLSTUDIO_RESOURCE_ROOT", str(root))
    monkeypatch.setenv("MLSTUDIO_DATABASE_URL", f"sqlite:///{database.as_posix()}")
    bridge = load_bridge()
    monkeypatch.setattr(sys, "argv", ["bridge.py", "migrate"])
    bridge.main()
    result = json.loads(capsys.readouterr().out)
    assert result["ready"]
    saved = Path(result["backup"]) / "external-database.sqlite"
    for path in (database, saved):
        with sqlite3.connect(path) as connection:
            assert connection.execute("SELECT value FROM sentinel").fetchone() == ("retained",)


def test_bridge_does_not_reset_unknown_external_database(tmp_path, monkeypatch):
    root = stage_resources(tmp_path / "resources")
    database = tmp_path / "external.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE alembic_version (version_num VARCHAR(32))")
        connection.execute("INSERT INTO alembic_version VALUES ('newer_revision')")
        connection.execute("CREATE TABLE sentinel (value TEXT)")
        connection.execute("INSERT INTO sentinel VALUES ('retained')")
    monkeypatch.setenv("MLSTUDIO_RESOURCE_ROOT", str(root))
    monkeypatch.setenv("MLSTUDIO_DATABASE_URL", f"sqlite:///{database.as_posix()}")
    monkeypatch.setattr(sys, "argv", ["bridge.py", "migrate"])
    from alembic.script.revision import ResolutionError

    with pytest.raises(ResolutionError, match="newer_revision"):
        load_bridge().main()
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "newer_revision",
        )
        assert connection.execute("SELECT value FROM sentinel").fetchone() == ("retained",)


def test_runtime_metadata_does_not_need_migrations(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MLSTUDIO_RESOURCE_ROOT", str(tmp_path / "missing"))
    monkeypatch.setattr(sys, "argv", ["bridge.py", "runtime"])
    load_bridge().main()
    result = json.loads(capsys.readouterr().out)
    assert set(result) == {
        "python_version",
        "backend_version",
        "editable",
        "module_location",
        "dependencies_ready",
    }
    assert result["python_version"]
    assert isinstance(result["editable"], bool)
    assert Path(result["module_location"]).is_file()


def test_prepared_dependencies_reject_missing_and_incompatible(monkeypatch):
    from types import SimpleNamespace

    bridge = load_bridge()
    installed = SimpleNamespace(requires=["example==2", "dev-only; extra == 'dev'"])
    monkeypatch.setattr(
        bridge.metadata, "distribution", lambda _name: SimpleNamespace(version="2", requires=[])
    )
    assert bridge.dependencies_ready(installed)
    monkeypatch.setattr(
        bridge.metadata, "distribution", lambda _name: SimpleNamespace(version="1", requires=[])
    )
    assert not bridge.dependencies_ready(installed)

    def missing(_name):
        raise bridge.metadata.PackageNotFoundError

    monkeypatch.setattr(bridge.metadata, "distribution", missing)
    assert not bridge.dependencies_ready(installed)


def test_prepared_dependencies_validate_transitive_extras_and_cycles(monkeypatch):
    from types import SimpleNamespace

    bridge = load_bridge()
    installed = SimpleNamespace(requires=["server[http]>=1"])
    distributions = {
        "server": SimpleNamespace(version="1", requires=["parser>=2; extra == 'http'"]),
        "parser": SimpleNamespace(version="2", requires=["server[http]>=1"]),
    }

    def distribution(name):
        if name not in distributions:
            raise bridge.metadata.PackageNotFoundError
        return distributions[name]

    monkeypatch.setattr(bridge.metadata, "distribution", distribution)
    assert bridge.dependencies_ready(installed)
    distributions["parser"].version = "1"
    assert not bridge.dependencies_ready(installed)
    del distributions["parser"]
    assert not bridge.dependencies_ready(installed)


def test_bridge_settings_accepts_declared_frontend_origin(monkeypatch, capsys):
    monkeypatch.setenv("MLSTUDIO_CLI_FRONTEND_ORIGIN", "http://127.0.0.1:13000")
    monkeypatch.setenv("MLSTUDIO_CORS_ORIGINS", '["http://127.0.0.1:13000"]')
    monkeypatch.setattr(sys, "argv", ["bridge.py", "settings"])
    load_bridge().main()
    assert json.loads(capsys.readouterr().out)["api_prefix"] == "/api/v1"


def test_bridge_rejects_missing_declared_frontend_origin(monkeypatch):
    monkeypatch.setenv("MLSTUDIO_CLI_FRONTEND_ORIGIN", "http://127.0.0.1:13000")
    monkeypatch.setattr(sys, "argv", ["bridge.py", "settings"])
    bridge = load_bridge()
    with pytest.raises(bridge.BridgeError, match="CORS"):
        bridge.main()


def test_public_deployment_flags_do_not_change_installed_local_application(monkeypatch, tmp_path):
    from mlstudio.db.resources import alembic_config
    from mlstudio.main import create_app

    root = stage_resources(tmp_path / "wheel-resources")
    monkeypatch.setenv("MLSTUDIO_RESOURCE_ROOT", str(root))
    monkeypatch.setenv("MLS_CONTROLLER_PUBLIC", "1")
    monkeypatch.setenv("MLS_HOST_IDLE_ENABLED", "1")
    settings = Settings(
        environment="test", home=tmp_path / "local-workspace", code_execution_enabled=True
    )
    config = alembic_config(settings)
    command.upgrade(config, "head")
    assert revision.required_heads(settings) == ("0009_multiclass",)
    assert settings.code_execution_enabled is True
    assert settings.max_csv_upload_bytes == 50 * 1024 * 1024
    assert all(
        not getattr(route, "path", "").startswith("/__controller")
        for route in create_app(settings).routes
    )
