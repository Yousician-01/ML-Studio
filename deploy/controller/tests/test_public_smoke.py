import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from deploy.controller.public_smoke import drop_packets, owned_row, train
from deploy.controller.state import checksum


def test_read_only_lookup_requires_exact_owned_session(tmp_path):
    database = tmp_path / "controller.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE metadata (key TEXT, value TEXT)")
        connection.execute("INSERT INTO metadata VALUES ('owner', ?)", ("a" * 12,))
        connection.execute(
            "CREATE TABLE sessions (id TEXT, token_hash TEXT, project TEXT, "
            "public INTEGER, slot INTEGER, status TEXT)"
        )
        connection.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, 1, 0, ?)",
            ("b" * 32, checksum("secret"), "mlsrt-" + "a" * 12 + "-" + "b" * 32, "ready"),
        )
    settings = SimpleNamespace(state_dir=tmp_path)
    owner, row = owned_row(settings, "b" * 32, "secret")
    assert owner == "a" * 12 and row["public"]
    with pytest.raises(RuntimeError, match="owned"):
        owned_row(settings, "b" * 32, "wrong")
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1


def test_training_uses_frozen_preview_and_existing_seeded_project():
    client = Mock()
    preview = {
        "ready": True,
        "revision": 3,
        "source_sha256": "sha256:source",
        "plan_sha256": "sha256:plan",
    }
    client.call.side_effect = [
        (200, [{"id": "seed", "ml_objective": "binary_classification"}], None),
        (200, preview, None),
        (202, {"id": "run"}, None),
        (200, {"id": "run", "state": "SUCCEEDED", "result": {"accuracy": 1}}, None),
    ]
    result = train(client, "cookie", 10)
    body = client.call.call_args_list[2].kwargs["body"]
    assert body["expected_revision"] == 3
    assert body["expected_source_sha256"] == "sha256:source"
    assert body["expected_plan_sha256"] == "sha256:plan"
    assert result["state"] == "SUCCEEDED"
    assert client.call.call_args_list[2].args[0] == "/api/v1/projects/seed/runs"


def test_counter_totals_only_drop_rules():
    document = {
        "nftables": [
            {"rule": {"expr": [{"counter": {"packets": 2, "bytes": 10}}, {"drop": None}]}},
            {"rule": {"expr": [{"counter": {"packets": 90}}, {"accept": None}]}},
        ]
    }
    assert drop_packets(document) == 2


def test_training_failure_is_not_reported_as_benchmark_success():
    client = Mock()
    client.call.side_effect = [
        (200, [{"id": "seed", "ml_objective": "binary_classification"}], None),
        (200, {"ready": False}, None),
    ]
    with pytest.raises(RuntimeError, match="ready"):
        train(client, "cookie", 10)


def test_smoke_creation_is_anonymous_and_session_cookie_stays_scoped(monkeypatch):
    from deploy.controller.public_smoke import Client

    opener = Mock()
    response = Mock()
    response.status = 202
    response.headers = {"Set-Cookie": "mlstudio_runtime=cookie; HttpOnly"}
    response.read.return_value = b'{"id":"owned"}'
    opener.open.return_value.__enter__ = Mock(return_value=response)
    opener.open.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("deploy.controller.public_smoke.build_opener", lambda *_args: opener)
    client = Client("http://127.0.0.1:8090", "https://playground.example")
    assert client.call("/__controller/sessions", "POST") == (202, {"id": "owned"}, "cookie")
    request = opener.open.call_args.args[0]
    assert not request.has_header("Authorization")
    assert not request.has_header("Cookie")
    assert request.get_header("Host") == "playground.example"
    client.call("/api/v1/projects", token="cookie")
    assert opener.open.call_args.args[0].get_header("Cookie") == "mlstudio_runtime=cookie"
    with pytest.raises(ValueError, match="loopback"):
        Client("https://remote.example", "https://remote.example")


def test_drop_counter_evidence_is_specific_to_source_bridge_and_input_hook():
    match = {"match": {"left": {"meta": {"key": "iifname"}}, "right": "mpowned0"}}
    document = {
        "nftables": [
            {
                "rule": {
                    "chain": "input",
                    "expr": [match, {"counter": {"packets": 3}}, {"drop": None}],
                }
            },
            {
                "rule": {
                    "chain": "forward",
                    "expr": [match, {"counter": {"packets": 99}}, {"drop": None}],
                }
            },
            {"rule": {"chain": "input", "expr": [{"counter": {"packets": 40}}, {"drop": None}]}},
        ]
    }
    assert drop_packets(document, bridge="mpowned0", chain="input") == 3


@pytest.mark.parametrize("error", ["result_error", "snapshot_error"])
def test_training_rejects_invalid_historical_artifacts(error):
    client = Mock()
    client.call.side_effect = [
        (200, [{"id": "seed", "ml_objective": "binary_classification"}], None),
        (
            200,
            {"ready": True, "revision": 1, "source_sha256": "source", "plan_sha256": "plan"},
            None,
        ),
        (202, {"id": "run"}, None),
        (
            200,
            {"id": "run", "state": "SUCCEEDED", "result": {"accuracy": 1}, error: "invalid"},
            None,
        ),
    ]
    with pytest.raises(RuntimeError, match="historical"):
        train(client, "cookie", 10)


def test_admission_probe_checks_both_cookie_owners_and_preserves_sessions():
    from deploy.controller.public_smoke import admission_isolation

    client = Mock()

    def call(path, method="GET", token=None, body=None):
        if path == "/api/v1/projects":
            return 200, [{"id": "project-" + token}], None
        if method == "POST":
            return 403, {}, None
        if path.startswith("/api/v1/projects/"):
            return 404, {}, None
        if path.endswith(token):
            return 200, {"status": "ready"}, None
        return 404, {}, None

    client.call.side_effect = call
    assert admission_isolation(client, [("a", "a"), ("b", "b")])["cross_cookie"] == "denied"
    deletes = [
        item
        for item in client.call.call_args_list
        if len(item.args) > 1 and item.args[1] == "DELETE"
    ]
    assert len(deletes) == 2
    assert deletes[0].kwargs["token"] == "b"
    assert deletes[1].kwargs["token"] == "a"
