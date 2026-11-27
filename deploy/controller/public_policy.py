"""Fail-closed API admission for disposable public playground instances.

This module has no dependency on the private backend package. The backend still
validates its complete schemas; these checks impose the public resource budget.
"""

import json
import math
import re
from uuid import UUID

from fastapi import HTTPException

MAX_BODY_BYTES = 64 * 1024
_ID = r"[A-Za-z0-9_-]{1,80}"
_PROJECT = rf"/api/v1/projects/{_ID}"
_READ = re.compile(
    rf"(?:/api/v1/health|/api/v1/projects|{_PROJECT}"
    rf"(?:/dataset(?:/profile)?|/pipeline|/code|/runs(?:/capacity|/{_ID}(?:/code)?)?"
    rf"|/code-drafts(?:/active|/{_ID}(?:/snapshots(?:/{_ID})?)?)?)?)\Z"
)
_HASH = re.compile(r"sha256:[0-9a-f]{64}\Z")


def _reject(status=403):
    detail = {
        403: "This action is unavailable in the public playground.",
        413: "Public request size limit exceeded.",
        422: "Request exceeds public playground configuration limits.",
    }[status]
    raise HTTPException(status_code=status, detail=detail)


def _object(value, allowed, required=()):
    if not isinstance(value, dict) or set(value) - set(allowed) or not set(required) <= set(value):
        _reject(422)


def _number(value, low, high, integer=False):
    if type(value) not in ((int,) if integer else (int, float)):
        _reject(422)
    try:
        valid = math.isfinite(value) and low <= value <= high
    except OverflowError:
        valid = False
    if not valid:
        _reject(422)


def _bounded(value, depth=0, key=""):
    if depth > 24:
        _reject(422)
    if isinstance(value, dict):
        if len(value) > 32 or any(not isinstance(k, str) or len(k) > 200 for k in value):
            _reject(422)
        for name, item in value.items():
            _bounded(item, depth + 1, name)
    elif isinstance(value, list):
        # Explicit bounded category maps/bin boundaries can exceed feature counts.
        limit = 100 if key in {"mapping", "boundaries"} else 16
        if len(value) > limit:
            _reject(422)
        for item in value:
            _bounded(item, depth + 1)
    elif isinstance(value, str):
        if len(value) > 1000:
            _reject(422)
    elif type(value) in (int, float):
        _number(value, -(2**53 - 1), 2**53 - 1)


def _pipeline(data):
    _object(data, {"revision", "ir"}, {"revision", "ir"})
    _number(data["revision"], 1, 2**31 - 1, True)
    ir = data["ir"]
    _object(
        ir,
        {
            "ir_version",
            "task",
            "dataset",
            "target",
            "features",
            "model",
            "split",
            "temporal",
            "derived",
            "imputation",
            "cleaning",
            "feature_engineering",
            "outlier_treatment",
            "feature_selection",
        },
    )
    if ir.get("ir_version", "0.1") not in {"0.1", "0.2", "0.3"}:
        _reject(422)
    _bounded(ir)
    if not isinstance(ir.get("features", {}), dict) or len(ir.get("features", {})) > 16:
        _reject(422)
    # Curated datasets contain at most 200 rows. An unconstrained tree depth
    # is therefore structurally bounded by the row count; preserve core defaults.
    model = ir.get("model")
    if model is not None:
        _object(model, {"type", "parameters"}, {"type"})
        kind, params = model["type"], model.get("parameters", {})
        if kind == "logistic_regression":
            _object(params, {"C", "penalty", "max_iter"})
            _number(params.get("max_iter", 1000), 1, 1000, True)
            _number(params.get("C", 1.0), 0.000001, 100)
            if params.get("penalty", "l2") not in {"l1", "l2"}:
                _reject(422)
        elif kind in {"decision_tree", "random_forest"}:
            allowed = {"max_depth", "min_samples_split", "min_samples_leaf"}
            if kind == "random_forest":
                allowed.add("n_estimators")
            _object(params, allowed)
            if params.get("max_depth") is not None:
                _number(params["max_depth"], 1, 20, True)
            _number(params.get("min_samples_split", 2), 2, 200, True)
            _number(params.get("min_samples_leaf", 1), 1, 100, True)
            if kind == "random_forest":
                _number(params.get("n_estimators", 100), 1, 100, True)
        elif kind in {"linear_regression", "ridge"}:
            _object(params, {"fit_intercept", "alpha"} if kind == "ridge" else {"fit_intercept"})
            if type(params.get("fit_intercept", True)) is not bool:
                _reject(422)
            if kind == "ridge":
                _number(params.get("alpha", 1), 0, 10000)
        else:
            _reject(422)
    split = ir.get("split")
    if split is not None:
        _object(split, {"test_size", "random_seed", "stratify"})
        _number(split.get("test_size", 0.2), 0.1, 0.5)
        _number(split.get("random_seed", 42), 0, 2**31 - 1, True)
    for feature in (ir.get("feature_engineering") or {}).get("features", []):
        if "bins" in feature:
            _number(feature["bins"], 2, 100, True)
        if "quantiles" in feature:
            _number(feature["quantiles"], 2, 100, True)


def _static_asset(path):
    if not path.startswith(("/_next/static/", "/monaco/assets/", "/monaco/vs/")):
        return False
    parts = path.split("/")[1:]
    return all(
        part not in {".", ".."} and re.fullmatch(r"[A-Za-z0-9_@~!().\[\]-]+", part)
        for part in parts
    )


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            _reject(422)
        result[key] = value
    return result


def _validate_request(method: str, path: str, body: bytes) -> dict | None:
    """Admit an API request; return parsed visual-run intent for quota accounting.

    The caller supplies the ASGI-decoded path (without its query string). Encoded,
    ambiguous and unlisted routes are deliberately rejected here.
    """
    if len(body) > MAX_BODY_BYTES:
        _reject(413)
    if not isinstance(path, str) or any(c in path for c in ("%", "\\", "?", "#")):
        _reject()
    if method in {"GET", "HEAD"}:
        frontend = path == "/" or re.fullmatch(rf"/projects/{_ID}", path) or _static_asset(path)
        if (not _READ.fullmatch(path) and not frontend) or body:
            _reject()
        return None
    match = re.fullmatch(rf"{_PROJECT}(?P<suffix>/.*)?", path)
    if not match:
        _reject()
    suffix = match.group("suffix") or ""
    allowed = {
        "PATCH": {"", "/dataset", "/pipeline"},
        "POST": {"/pipeline/reset", "/pipeline/temporal-preview", "/code/preview", "/runs"},
    }
    if suffix not in allowed.get(method, set()):
        _reject()
    try:
        data = json.loads(body, object_pairs_hook=_pairs, parse_constant=lambda _: _reject(422))
    except (ValueError, UnicodeError, RecursionError):
        _reject(422)
    if not isinstance(data, dict):
        _reject(422)
    if suffix in {"/pipeline", "/pipeline/temporal-preview", "/code/preview"}:
        _pipeline(data)
    elif suffix == "/runs":
        _object(
            data,
            {"request_id", "expected_revision", "expected_source_sha256", "expected_plan_sha256"},
            {"request_id", "expected_revision", "expected_source_sha256", "expected_plan_sha256"},
        )
        try:
            if not isinstance(data["request_id"], str):
                _reject(422)
            UUID(data["request_id"])
        except ValueError:
            _reject(422)
        _number(data["expected_revision"], 1, 2**31 - 1, True)
        for field in ("expected_source_sha256", "expected_plan_sha256"):
            if not isinstance(data[field], str) or not _HASH.fullmatch(data[field]):
                _reject(422)
        return data
    elif suffix == "/pipeline/reset":
        _object(data, {"revision", "dataset_id"}, {"revision", "dataset_id"})
        _bounded(data)
        _number(data["revision"], 1, 2**31 - 1, True)
    elif suffix == "/dataset":
        _object(
            data,
            {"dataset_id", "revision", "semantic_overrides", "target_column", "refresh_inference"},
            {"dataset_id", "revision"},
        )
        _bounded(data)
        _number(data["revision"], 1, 2**31 - 1, True)
        overrides = data.get("semantic_overrides", {})
        if not isinstance(overrides, dict) or len(overrides) > 16:
            _reject(422)
    else:
        _object(data, {"name", "problem_statement", "description", "success_context"})
        for name, value in data.items():
            if value is None and name in {"description", "success_context"}:
                continue
            if not isinstance(value, str) or len(value) > (200 if name == "name" else 10000):
                _reject(422)
    return None


def validate_request(method: str, path: str, body: bytes) -> dict | None:
    try:
        return _validate_request(method, path, body)
    except (TypeError, AttributeError, KeyError, OverflowError, RecursionError):
        _reject(422)
