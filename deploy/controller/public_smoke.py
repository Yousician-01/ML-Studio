"""Opt-in acceptance/benchmark against a running public controller on local Linux.

This creates one or two disposable anonymous sessions, and always requests their
termination. --train executes real seeded decision-tree workloads. Optional
--security-probes writes a temporary file to ENOSPC and probes actual sockets;
run only on a dedicated test deployment with two free slots. Nothing builds or
pulls images. JSON output contains measurements only from this invocation.
"""

import argparse
import errno
import ipaddress
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from deploy.controller.smoke import decode_response
from deploy.controller.state import COOKIE, Settings, checksum


class Client:
    def __init__(self, url, origin):
        parsed = urlsplit(url)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
            or parsed.username
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Smoke must connect directly to the loopback controller")
        self.url, self.origin = url, origin

    def call(self, path, method="GET", token=None, body=None):
        class NoRedirect(HTTPRedirectHandler):
            def redirect_request(self, *_args, **_kwargs):
                return None

        headers = {"Origin": self.origin, "Host": urlsplit(self.origin).netloc}
        if token:
            headers["Cookie"] = COOKIE + "=" + token
        data = None if body is None else json.dumps(body).encode()
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.url + path, data=data, headers=headers, method=method)
        opener = build_opener(ProxyHandler({}), NoRedirect())
        try:
            with opener.open(request, timeout=30) as response:
                cookies = SimpleCookie(response.headers.get("Set-Cookie", ""))
                return (
                    response.status,
                    decode_response(response),
                    (cookies[COOKIE].value if COOKIE in cookies else None),
                )
        except HTTPError as error:
            return error.code, decode_response(error), None

    def wait(self, sid, token, wanted, seconds=230):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            code, row, _ = self.call("/__controller/sessions/" + sid, token=token)
            if code != 200:
                raise RuntimeError("Session inspection failed")
            if row["status"] == wanted:
                return row
            if wanted == "ready" and row["status"] in {"stopping", "terminated"}:
                raise RuntimeError("Public runtime startup failed: " + str(row["reason"]))
            time.sleep(1)
        raise RuntimeError("Session state deadline exceeded")


def owned_row(settings, sid, token):
    """Read only this invocation's cookie-owned registry row, without Store lease."""
    path = settings.state_dir.expanduser().resolve() / "controller.sqlite3"
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        owner = connection.execute("SELECT value FROM metadata WHERE key='owner'").fetchone()[0]
        result = connection.execute(
            "SELECT * FROM sessions WHERE id=? AND token_hash=?", (sid, checksum(token))
        ).fetchone()
    if (
        not result
        or not result["public"]
        or result["status"] != "ready"
        or not re.fullmatch("[0-9a-f]{12}", owner)
        or result["project"] != f"mlsrt-{owner}-{sid}"
        or not re.fullmatch("[0-9a-f]{32}", sid)
    ):
        raise RuntimeError("Cannot establish smoke-owned public runtime")
    return owner, dict(result)


def train(client, token, seconds):
    started = time.monotonic()
    code, projects, _ = client.call("/api/v1/projects", token=token)
    if code != 200:
        raise RuntimeError("Seed inspection failed")
    project = next(item for item in projects if item["ml_objective"] == "binary_classification")
    path = "/api/v1/projects/" + project["id"]
    code, preview, _ = client.call(path + "/code", token=token)
    if code != 200 or not preview.get("ready"):
        raise RuntimeError("Seeded training preview is not ready")
    body = {
        "request_id": str(uuid4()),
        "expected_revision": preview["revision"],
        "expected_source_sha256": preview["source_sha256"],
        "expected_plan_sha256": preview["plan_sha256"],
    }
    code, run, _ = client.call(path + "/runs", "POST", token=token, body=body)
    if code != 202:
        raise RuntimeError("Real training admission failed")
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        code, run, _ = client.call(path + "/runs/" + run["id"], token=token)
        if code != 200:
            raise RuntimeError("Training inspection failed")
        if run["state"] in {"SUCCEEDED", "FAILED"}:
            if (
                run["state"] != "SUCCEEDED"
                or not run.get("result")
                or run.get("result_error")
                or run.get("snapshot_error")
            ):
                raise RuntimeError(
                    "Real seeded training failed or has invalid historical artifacts"
                )
            return {
                "state": run["state"],
                "seconds": round(time.monotonic() - started, 3),
                "task": "binary_classification",
                "model": "seeded decision_tree",
                "tracking_status": run.get("tracking_status", "NOT_REPORTED"),
            }
        time.sleep(1)
    raise RuntimeError("Real training deadline exceeded")


def admission_isolation(client, sessions):
    projects = []
    for _, token in sessions:
        code, items, _ = client.call("/api/v1/projects", token=token)
        if code != 200 or not items:
            raise RuntimeError("Seeded projects absent")
        projects.append(items)
        project_path = "/api/v1/projects/" + items[0]["id"]
        for path in (project_path + "/code-runs", project_path + "/dataset"):
            if client.call(path, "POST", token=token, body={})[0] != 403:
                raise RuntimeError("Public manual code execution or upload was not denied")
    if len(sessions) == 2:
        if {item["id"] for item in projects[0]} & {item["id"] for item in projects[1]}:
            raise RuntimeError("Seeded project identities are shared between runtimes")
        for index in range(2):
            sid, token = sessions[index]
            _, other_token = sessions[1 - index]
            if (
                client.call("/api/v1/projects/" + projects[index][0]["id"], token=other_token)[0]
                != 404
            ):
                raise RuntimeError("Cross-session project access was not denied")
            path = "/__controller/sessions/" + sid
            if client.call(path, token=other_token)[0] != 404:
                raise RuntimeError("Cross-cookie controller inspection was not denied")
            if client.call(path, "DELETE", token=other_token)[0] != 404:
                raise RuntimeError("Cross-cookie termination was not denied")
            code, state, _ = client.call(path, token=token)
            if code != 200 or state["status"] != "ready":
                raise RuntimeError("Unauthorized termination changed the owner's session")
    return {
        "manual_code": "denied",
        "upload": "denied",
        "cross_cookie": "denied" if len(sessions) == 2 else "not_tested",
    }


def drop_packets(document, bridge=None, chain=None):
    total = 0
    for item in document["nftables"]:
        rule = item.get("rule", {})
        expressions = rule.get("expr", [])
        if chain and rule.get("chain") != chain:
            continue
        if bridge and not any(
            expression.get("match", {}).get("left") == {"meta": {"key": "iifname"}}
            and expression["match"]["right"] == bridge
            for expression in expressions
        ):
            continue
        if any("drop" in expression for expression in expressions):
            total += sum(
                expression.get("counter", {}).get("packets", 0) for expression in expressions
            )
    return total


def counters(owner, bridge, chain=None):
    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    result = subprocess.run(
        [*prefix, "nft", "-j", "list", "table", "inet", "mls_public_" + owner],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    return drop_packets(json.loads(result.stdout), bridge, chain)


def container(runner, row, service):
    cid = runner.compose(row, "ps", "--quiet", service)
    if not re.fullmatch("[0-9a-f]{64}", cid):
        raise RuntimeError("Cannot establish smoke container identity")
    info = json.loads(runner._run(["inspect", cid], row))[0]
    labels = info["Config"]["Labels"]
    if (
        labels["com.docker.compose.project"] != row["project"]
        or labels["com.docker.compose.service"] != service
    ):
        raise RuntimeError("Refusing unowned smoke container")
    return cid, info


CONNECT = """import json, socket, sys
try:
    with socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=1):
        print(json.dumps({'connected': True, 'errno': None}))
except OSError as error:
    print(json.dumps({'connected': False, 'errno': error.errno}))
"""
QUOTA = """import errno, json, os, sys, tempfile
limit = int(sys.argv[1])
fd, path = tempfile.mkstemp(prefix='.quota-smoke-', dir='/data')
written = 0
result = {'enospc': False, 'written_bytes': 0}
try:
    stats = os.statvfs('/data')
    result['filesystem_bytes'] = stats.f_blocks * stats.f_frsize
    if result['filesystem_bytes'] > limit:
        raise RuntimeError('Workspace filesystem exceeds configured hard limit')
    chunk = b'0' * (1024 * 1024)
    try:
        while written <= limit:
            written += os.write(fd, chunk)
    except OSError as error:
        if error.errno != errno.ENOSPC:
            raise
        result['enospc'] = True
    result['written_bytes'] = written
finally:
    os.close(fd)
    os.unlink(path)
if not result['enospc']:
    raise RuntimeError('Hard workspace limit did not cause ENOSPC')
print(json.dumps(result))
"""


def connect(runner, row, cid, host, port):
    return json.loads(
        runner._run(["exec", cid, "python", "-I", "-c", CONNECT, host, str(port)], row)
    )


def security_probes(runner, rows, settings):
    if len(rows) != 2:
        raise ValueError("Security probes require exactly two smoke-owned sessions")
    row, other = rows
    cid, info = container(runner, row, "backend")
    other_cid, other_info = container(runner, other, "backend")
    if (
        not connect(runner, row, cid, "backend", 8000)["connected"]
        or not connect(runner, row, cid, "frontend", 3000)["connected"]
    ):
        raise RuntimeError("Same-network positive controls failed")
    foreign_ip = next(iter(other_info["NetworkSettings"]["Networks"].values()))["IPAddress"]
    if not connect(runner, other, other_cid, foreign_ip, 8000)["connected"]:
        raise RuntimeError("Other-runtime service positive control failed")
    attached = next(iter(info["NetworkSettings"]["Networks"].values()))
    network = json.loads(runner._run(["network", "inspect", attached["NetworkID"]], row))[0]
    gateway = str(ipaddress.ip_network(network["IPAM"]["Config"][0]["Subnet"])[1])
    bridge = network["Options"]["com.docker.network.bridge.name"]
    report = {}
    with socket.socket() as listener:
        listener.bind((gateway, 0))
        listener.listen(4)
        port = listener.getsockname()[1]
        with socket.create_connection((gateway, port), timeout=1):
            pass
        before = counters(runner.owner, bridge, "input")
        result = connect(runner, row, cid, gateway, port)
        after = counters(runner.owner, bridge, "input")
        if result["connected"] or after <= before:
            raise RuntimeError("Host isolation or host-bound firewall counter proof failed")
        report["host"] = {**result, "nft_drop_packets": after - before, "positive_control": True}
    # Distinguish no-default-route evidence from firewall drops. A failed socket
    # alone never proves a firewall rule matched. Test external reachability first.
    with socket.create_connection(("1.1.1.1", 443), timeout=3):
        pass
    for name, host, port in (
        ("external", "1.1.1.1", 443),
        ("metadata", "169.254.169.254", 80),
        ("cross_runtime", foreign_ip, 8000),
    ):
        before = counters(runner.owner, bridge)
        result = connect(runner, row, cid, host, port)
        delta = counters(runner.owner, bridge) - before
        if result["connected"] or (
            delta <= 0 and result["errno"] not in {errno.ENETUNREACH, errno.EHOSTUNREACH}
        ):
            raise RuntimeError(name + " isolation lacks a firewall-drop or no-route proof")
        report[name] = {
            **result,
            "nft_drop_packets": delta,
            "evidence": "firewall_drop" if delta > 0 else "kernel_no_route",
        }
    report["workspace"] = json.loads(
        runner._run(
            ["exec", cid, "python", "-I", "-c", QUOTA, str(settings.public_workspace_bytes)],
            row,
            timeout=45,
        )
    )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8090")
    parser.add_argument("--sessions", type=int, choices=(1, 2), default=2)
    parser.add_argument("--train", action="store_true")
    parser.add_argument("--security-probes", action="store_true")
    args = parser.parse_args()
    settings = Settings.from_environment()
    if not settings.public or sys.platform != "linux":
        raise RuntimeError(
            "Run on the local Linux host with MLS_CONTROLLER_PUBLIC=1 and matching settings"
        )
    if args.security_probes and args.sessions != 2:
        parser.error("--security-probes requires --sessions 2")
    client = Client(args.url, settings.origin)
    sessions, rows = [], []
    report = {"sessions": args.sessions, "startup_seconds": [], "host_cpus": os.cpu_count()}
    from pathlib import Path

    memory = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
    report["host_memory"] = {key: memory[key].strip() for key in ("MemTotal", "MemAvailable")}
    report["host_load"] = list(os.getloadavg())
    runner = None
    try:
        for _ in range(args.sessions):
            started = time.monotonic()
            code, row, token = client.call("/__controller/sessions", "POST")
            if code != 202 or not token:
                raise RuntimeError(
                    "Anonymous session creation failed; need free slots and creation allowance"
                )
            sessions.append((row["id"], token))
            client.wait(row["id"], token, "ready")
            report["startup_seconds"].append(round(time.monotonic() - started, 3))
            owner, row = owned_row(settings, row["id"], token)
            rows.append(row)
            if runner is None:
                from deploy.controller.runtime import ComposeRuntime

                runner = ComposeRuntime(owner, settings)
            if owner != runner.owner or not runner.verify(row):
                raise RuntimeError("Public runtime identity/resource verification failed")
            runner._check_public_config(row)
            endpoint = runner.resolve(row)
            report.setdefault("routing", []).append(
                {
                    "session_id": row["id"],
                    "container_id": endpoint.container_id,
                    "network_id": endpoint.network_id,
                    "internal_ready": True,
                    "published_ports": False,
                }
            )
        report["admission_isolation"] = admission_isolation(client, sessions)
        if args.train:
            scoped_ids = [
                container(runner, row, service)[0]
                for row in rows
                for service in ("backend", "frontend", "web")
            ]
            report["training_resource_samples"] = []
            started = time.monotonic()
            with ThreadPoolExecutor(max_workers=args.sessions) as pool:
                jobs = [
                    pool.submit(train, client, token, settings.public_run_seconds + 30)
                    for _, token in sessions
                ]
                while not all(job.done() for job in jobs):
                    raw = runner._run(
                        ["stats", "--no-stream", "--format", "{{json .}}", *scoped_ids],
                        rows[0],
                        timeout=20,
                    )
                    report["training_resource_samples"].append(
                        {
                            "seconds": round(time.monotonic() - started, 3),
                            "containers": [json.loads(line) for line in raw.splitlines()],
                        }
                    )
                    if not all(job.done() for job in jobs):
                        time.sleep(1)
                report["training"] = [job.result() for job in jobs]
            report["training_wall_seconds"] = round(time.monotonic() - started, 3)
        if args.security_probes:
            report["security"] = security_probes(runner, rows, settings)
        report["docker_stats_after"] = []
        for row in rows:
            ids = [container(runner, row, service)[0] for service in ("backend", "frontend", "web")]
            stats = runner._run(
                ["stats", "--no-stream", "--format", "{{json .}}", *ids], row, timeout=20
            )
            report["docker_stats_after"].extend(json.loads(line) for line in stats.splitlines())
        print(json.dumps(report, indent=2))
    finally:
        failed = []
        for sid, token in sessions:
            try:
                code, _, _ = client.call("/__controller/sessions/" + sid, "DELETE", token=token)
                if code != 202:
                    raise RuntimeError("Cleanup admission failed")
                client.wait(sid, token, "terminated", seconds=150)
            except Exception:
                failed.append(sid)
        if failed:
            raise RuntimeError("Smoke cleanup not confirmed; inspect private controller state")
    print("All smoke-owned sessions terminated and cleanup confirmed.")


if __name__ == "__main__":
    main()
