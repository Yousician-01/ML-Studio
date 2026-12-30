"""Optional real-backend contract check; no Docker, execution or real workspace."""

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from deploy.controller import seed
from deploy.controller.endpoint import RuntimeEndpoint
from deploy.controller.public_policy import validate_request


def test_curated_seed_uses_actual_backend_contract_and_ready_models(tmp_path, monkeypatch):
    pytest.importorskip(
        "mlstudio.main", reason="Requires the existing backend development environment"
    )
    from alembic import command
    from alembic.config import Config
    from fastapi.testclient import TestClient
    from mlstudio.core.config import Settings
    from mlstudio.main import create_app

    settings = Settings(
        _env_file=None,
        environment="test",
        home=tmp_path / "workspace",
        database_url=None,
        api_prefix="/api/v1",
        code_execution_enabled=False,
    )
    migration = Config(str(Path(__file__).resolve().parents[3] / "backend/alembic.ini"))
    migration.attributes["settings"] = settings
    command.upgrade(migration, "head")
    with TestClient(create_app(settings), base_url="http://172.21.0.4:8080/api/v1/") as backend:

        @contextmanager
        def local_client(**kwargs):
            assert kwargs["base_url"] == "http://172.21.0.4:8080/api/v1"
            assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
            yield backend

        monkeypatch.setattr(seed.httpx, "Client", local_client)
        seed.seed_runtime(
            {"port": 20000}, lambda row: RuntimeEndpoint("http://172.21.0.4:8080", "a" * 64)
        )
        projects = backend.get("/projects").json()
        assert {p["ml_objective"] for p in projects} == set(seed.OBJECTIVES)
        for project in projects:
            path = "/projects/" + project["id"]
            dataset = backend.get(path + "/dataset").json()
            assert dataset["row_count"] == 120 and dataset["column_count"] == 4
            pipeline = backend.get(path + "/pipeline").json()
            assert pipeline["configuration_ready"]
            body = json.dumps({"revision": pipeline["revision"], "ir": pipeline["ir"]}).encode()
            assert validate_request("PATCH", "/api/v1" + path + "/pipeline", body) is None
            assert backend.get(path + "/code").json()["ready"]
        with pytest.raises(RuntimeError, match="empty"):
            seed.seed_runtime(
                {"port": 20000}, lambda row: RuntimeEndpoint("http://172.21.0.4:8080", "a" * 64)
            )


def test_seed_rejects_endpoint_change_before_sending_synthetic_data(monkeypatch):
    from unittest.mock import Mock

    client = Mock()
    client.return_value.__enter__ = Mock(return_value=Mock())
    client.return_value.__exit__ = Mock(return_value=None)
    monkeypatch.setattr(seed.httpx, "Client", client)
    endpoint = RuntimeEndpoint("http://172.21.0.4:8080", "a" * 64, "b" * 64)
    resolve = Mock(side_effect=[endpoint, RuntimeEndpoint(endpoint.url, "c" * 64, "d" * 64)])
    with pytest.raises(RuntimeError, match="changed"):
        seed.seed_runtime({"id": "fixture"}, resolve)
    client.return_value.__enter__.return_value.request.assert_not_called()
    assert client.call_args.kwargs["base_url"] == endpoint.url + "/api/v1"


def test_seed_does_not_connect_before_endpoint_verification(monkeypatch):
    from unittest.mock import Mock

    client = Mock()
    monkeypatch.setattr(seed.httpx, "Client", client)

    def failed(row):
        raise RuntimeError("Readiness failed")

    with pytest.raises(RuntimeError, match="Readiness"):
        seed.seed_runtime({"id": "fixture"}, failed)
    client.assert_not_called()
