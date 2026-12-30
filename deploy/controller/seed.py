"""Fixed, small demonstration data installed through the existing backend API."""

import csv
import io

import httpx

OBJECTIVES = ("binary_classification", "regression", "multiclass_classification")


def demo_csv(objective):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(("experience", "activity", "segment", "outcome"))
    for i in range(120):
        experience, activity = 1 + i % 20, 5 + (i * 7) % 37
        segment = ("North", "South", "West")[i % 3]
        outcome = ("No", "Yes")[i % 2]
        if objective == "regression":
            outcome = round(10 + 2.4 * experience + 0.7 * activity + i % 5, 2)
        elif objective == "multiclass_classification":
            outcome = ("Bronze", "Silver", "Gold")[i % 3]
        writer.writerow((experience, activity, segment, outcome))
    return stream.getvalue().encode("utf-8")


def seed_runtime(row, resolve):
    """Seed a newly healthy instance; caller removes it if preparation fails.

    Destination and content are controller owned. No remote URLs, paths, uploaded
    bytes or proxy environment variables participate in initialization.
    """
    endpoint = resolve(row)
    with httpx.Client(
        base_url=endpoint.url + "/api/v1",
        trust_env=False,
        follow_redirects=False,
        timeout=20,
    ) as client:

        def request(method, path, **kwargs):
            if resolve(row) != endpoint:
                raise RuntimeError("Runtime endpoint changed during preparation")
            response = client.request(method, path, **kwargs)
            response.raise_for_status()
            return response.json()

        # Preparation runs only before publishing a fresh instance. A nonempty
        # instance signals unexpected lifecycle reuse instead of duplicating data.
        if request("GET", "/projects"):
            raise RuntimeError("Public runtime must be empty before preparation")
        for objective in OBJECTIVES:
            title = {
                "binary_classification": "Predict customer response",
                "regression": "Estimate customer value",
                "multiclass_classification": "Classify customer tier",
            }[objective]
            project = request(
                "POST",
                "/projects",
                json={
                    "name": title,
                    "ml_objective": objective,
                    "problem_statement": "Explore synthetic data using visual machine learning.",
                    "description": "Synthetic demo: 120 rows. No personal information.",
                },
            )
            path = f"/projects/{project['id']}"
            dataset = request(
                "POST",
                path + "/dataset",
                files={"file": ("synthetic_demo.csv", demo_csv(objective), "text/csv")},
            )
            request(
                "PATCH",
                path + "/dataset",
                json={
                    "dataset_id": dataset["id"],
                    "revision": dataset["revision"],
                    "target_column": "outcome",
                    "semantic_overrides": {
                        "experience": "continuous",
                        "activity": "continuous",
                        "segment": "categorical",
                    },
                },
            )
            pipeline = request("GET", path + "/pipeline")
            ir = pipeline["ir"]
            if objective == "regression":
                ir["model"] = {"type": "linear_regression", "parameters": {"fit_intercept": True}}
                ir["split"] = {"test_size": 0.2, "random_seed": 42}
            else:
                ir["model"] = {
                    "type": "decision_tree",
                    "parameters": {"max_depth": 4, "min_samples_split": 2, "min_samples_leaf": 1},
                }
                ir["split"] = {"test_size": 0.2, "random_seed": 42, "stratify": True}
                if objective == "binary_classification":
                    ir["target"]["positive_class"] = {"value_type": "string", "value": "Yes"}
            for name, feature in ir["features"].items():
                feature["included"] = name != "outcome"
                feature["operations"] = (
                    [{"type": "encode", "method": "one_hot"}] if name == "segment" else []
                )
            request("PATCH", path + "/pipeline", json={"revision": pipeline["revision"], "ir": ir})
