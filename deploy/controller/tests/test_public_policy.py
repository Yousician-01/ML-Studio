import json
from uuid import uuid4

import pytest
from fastapi import HTTPException

from deploy.controller.public_policy import MAX_BODY_BYTES, validate_request

P = "/api/v1/projects/" + str(uuid4())


def validate(method, suffix, data):
    return validate_request(method, P + suffix, json.dumps(data).encode())


def rejected(method, path, body=b"", status=403):
    with pytest.raises(HTTPException) as error:
        validate_request(method, path, body)
    assert error.value.status_code == status
    assert len(error.value.detail) < 100


@pytest.mark.parametrize(
    "suffix",
    [
        "",
        "/dataset",
        "/dataset/profile",
        "/pipeline",
        "/code",
        "/runs",
        "/runs/capacity",
        "/runs/run-1",
        "/runs/run-1/code",
        "/code-drafts",
        "/code-drafts/active",
        "/code-drafts/draft-1",
        "/code-drafts/draft-1/snapshots",
        "/code-drafts/draft-1/snapshots/snapshot-1",
    ],
)
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_visual_reads_and_code_provider_lookup_remain_available(method, suffix):
    assert validate_request(method, P + suffix, b"") is None


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/projects",
        P + "/dataset",
        P + "/code-drafts",
        P + "/code-drafts/draft/resume",
        P + "/code-runs",
        P + "/runs/run/cancel",
        P + "/pipeline/anything",
        "/api/v2/projects",
    ],
)
def test_unlisted_writes_are_denied(path):
    rejected("POST", path, b"{}")


@pytest.mark.parametrize(
    "path",
    [
        P + "/code-runs",
        P + "/code-runs/run/logs",
        P + "/artifacts",
        P + "/runs/run/artifacts/file",
        P + "/dataset/download",
        "/docs",
        "/openapi.json",
        P + "/../code",
        P + "/%2e%2e/code",
        P + "/%252e%252e/code",
        P + "\\code",
        P + "/code/",
        P + "//code",
        P + "/code?bad=1",
    ],
)
def test_unlisted_and_ambiguous_reads_denied(path):
    rejected("GET", path)


def pipeline(objective="binary_classification", model=None):
    version = {
        "binary_classification": "0.1",
        "regression": "0.2",
        "multiclass_classification": "0.3",
    }[objective]
    ir = {
        "ir_version": version,
        "dataset": {"dataset_id": "demo", "fingerprint": "abc"},
        "target": {"column": "outcome"},
        "features": {"activity": {"included": True, "operations": []}},
        "model": model or {"type": "logistic_regression", "parameters": {"max_iter": 1000}},
        "split": {"test_size": 0.2, "random_seed": 42},
    }
    if objective != "binary_classification":
        ir["task"] = objective
    return {"revision": 1, "ir": ir}


@pytest.mark.parametrize(
    "objective,model",
    [
        (
            "binary_classification",
            {"type": "random_forest", "parameters": {"n_estimators": 100, "max_depth": None}},
        ),
        ("regression", {"type": "ridge", "parameters": {"alpha": 1.0, "fit_intercept": True}}),
        (
            "multiclass_classification",
            {
                "type": "logistic_regression",
                "parameters": {"C": 1.0, "penalty": "l2", "max_iter": 1000},
            },
        ),
    ],
)
@pytest.mark.parametrize(
    "method,suffix",
    [("PATCH", "/pipeline"), ("POST", "/code/preview"), ("POST", "/pipeline/temporal-preview")],
)
def test_three_objectives_normal_pipeline_accepted(objective, model, method, suffix):
    assert validate(method, suffix, pipeline(objective, model)) is None


@pytest.mark.parametrize(
    "model",
    [
        {"type": "random_forest", "parameters": {"n_estimators": 101}},
        {"type": "random_forest", "parameters": {"n_estimators": True}},
        {"type": "decision_tree", "parameters": {"max_depth": 21}},
        {"type": "logistic_regression", "parameters": {"max_iter": 1001}},
        {"type": "logistic_regression", "parameters": {"C": float("inf")}},
        {"type": "ridge", "parameters": {"alpha": -1}},
        {"type": "linear_regression", "parameters": {"fit_intercept": "yes"}},
        {"type": "decision_tree", "parameters": {"n_jobs": 500}},
        {"type": "eval", "parameters": {}},
        {"type": [], "parameters": {}},
    ],
)
def test_abusive_model_parameters(model):
    rejected("PATCH", P + "/pipeline", json.dumps(pipeline(model=model)).encode(), 422)


def test_limits_and_sanitized_invalid_json():
    rejected("PATCH", P, b"x" * (MAX_BODY_BYTES + 1), 413)
    for body in [b"{", b"[]", b'{"name":"a","name":"b"}', b'{"name":NaN}', b"\xff"]:
        rejected("PATCH", P, body, 422)


@pytest.mark.parametrize(
    "extension", ["temporal", "derived", "feature_engineering", "outlier_treatment"]
)
def test_feature_lists_bounded(extension):
    data = pipeline()
    data["ir"][extension] = {"features": [{}] * 17}
    rejected("PATCH", P + "/pipeline", json.dumps(data).encode(), 422)


def test_cleanup_and_literal_maps_bounded():
    data = pipeline()
    data["ir"]["cleaning"] = {"steps": [{}] * 17}
    rejected("PATCH", P + "/pipeline", json.dumps(data).encode(), 422)
    data["ir"]["cleaning"] = {"steps": [{"values": list(range(17))}]}
    rejected("PATCH", P + "/pipeline", json.dumps(data).encode(), 422)


def test_run_contract_returns_original_intent_for_atomic_quota():
    data = {
        "request_id": str(uuid4()),
        "expected_revision": 1,
        "expected_source_sha256": "sha256:" + "a" * 64,
        "expected_plan_sha256": "sha256:" + "b" * 64,
    }
    assert validate("POST", "/runs", data) == data
    data["request_id"] = "bad"
    rejected("POST", P + "/runs", json.dumps(data).encode(), 422)


def test_metadata_configuration_and_reset_remain_available():
    assert validate("PATCH", "", {"name": "Demo", "description": "x" * 10000}) is None
    assert (
        validate(
            "PATCH",
            "/dataset",
            {
                "dataset_id": "demo",
                "revision": 1,
                "target_column": "outcome",
                "semantic_overrides": {"activity": "continuous"},
            },
        )
        is None
    )
    assert validate("POST", "/pipeline/reset", {"dataset_id": "demo", "revision": 1}) is None


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/projects/demo-1",
        "/_next/static/chunks/app.js",
        "/_next/static/media/font.woff2",
        "/monaco/assets/editor.worker.js",
        "/monaco/vs/editor.js",
    ],
)
def test_frontend_documents_and_assets(path):
    assert validate_request("GET", path, b"") is None
    assert validate_request("HEAD", path, b"") is None
    rejected("POST", path, b"{}")


@pytest.mark.parametrize(
    "path",
    [
        "/_next/static/../secret",
        "/_next/static//app.js",
        "/monaco/vs/../../secret",
        "/api/anything",
        "/_next/image",
        "/projects/demo/extra",
    ],
)
def test_frontend_whitelist_does_not_allow_arbitrary_paths(path):
    rejected("GET", path)


@pytest.mark.parametrize(
    "kind", ["logistic_regression", "decision_tree", "random_forest", "linear_regression", "ridge"]
)
def test_null_parameters_are_rejected_without_backend_default_bypass(kind):
    data = pipeline(model={"type": kind, "parameters": None})
    rejected("PATCH", P + "/pipeline", json.dumps(data).encode(), 422)


@pytest.mark.parametrize(
    "kind", ["logistic_regression", "decision_tree", "random_forest", "linear_regression", "ridge"]
)
def test_omitted_parameters_use_only_admitted_core_defaults(kind):
    assert validate("PATCH", "/pipeline", pipeline(model={"type": kind})) is None


def test_null_model_can_save_incomplete_configuration():
    data = pipeline()
    data["ir"]["model"] = None
    assert validate("PATCH", "/pipeline", data) is None
