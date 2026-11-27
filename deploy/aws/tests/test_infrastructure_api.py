from fastapi.testclient import TestClient

from deploy.controller.app import create_app
from deploy.controller.state import Settings
from deploy.controller.tests.test_controller import HEADERS, ORIGIN, FakeRuntime

KEY = "infrastructure-test-" + "a" * 32


def test_optional_private_infrastructure_api_and_admission_drain(tmp_path, monkeypatch):
    monkeypatch.setattr("deploy.controller.infrastructure.boot_identifier", lambda: "test-boot")
    runtime = FakeRuntime()
    runtime.available = lambda: True
    settings = Settings(
        state_dir=tmp_path, infrastructure_token=KEY, access_token=HEADERS["Authorization"][7:]
    )
    app = create_app(settings, runtime=runtime)
    with TestClient(app, base_url=ORIGIN) as client:
        base = "/__controller/infrastructure"
        headers = {"Origin": ORIGIN, "Authorization": "Bearer " + KEY}
        assert client.get(base + "/health").status_code == 401
        assert (
            client.post(base + "/reserve", headers={"Authorization": "Bearer " + KEY}).status_code
            == 403
        )
        assert client.get(base + "/health", headers=headers).json() == {
            "ready": True,
            "accepting": True,
            "public": False,
        }
        gate = app.state.manager.infrastructure
        clock = [1000]
        gate.clock = lambda: clock[0]
        assert client.post(base + "/reserve", headers=headers).status_code == 200
        clock[0] = 1120
        assert client.post(base + "/idle", headers=headers).json() == {"stop": False}
        clock[0] = 1420
        assert client.post(base + "/idle", headers=headers).json() == {"stop": True}
        assert client.post("/__controller/sessions", headers=HEADERS).status_code == 503
        assert client.get(base + "/health", headers=headers).json() == {
            "ready": False,
            "accepting": False,
            "public": False,
        }
        assert KEY not in client.get("/__controller").text


def test_infrastructure_endpoints_disabled_by_default(tmp_path):
    app = create_app(Settings(state_dir=tmp_path), runtime=FakeRuntime())
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/__controller/infrastructure/health").status_code == 404


def test_infrastructure_readiness_checks_actual_engine_and_images():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from deploy.controller.tests.test_runtime import runtime

    runner = runtime()
    runner.profile = SimpleNamespace(settings=SimpleNamespace(public=False))
    runner._run = Mock(return_value="ok")
    assert runner.available()
    calls = [call.args[0] for call in runner._run.call_args_list]
    assert calls[0][0] == "info" and calls[1][:2] == ["image", "inspect"]
    assert all("up" not in call for call in calls)
    runner._run.side_effect = RuntimeError("Docker unavailable")
    assert not runner.available()
