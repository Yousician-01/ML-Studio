"""Opt-in real-controller check. Never builds images or touches unrelated stacks."""

import argparse
import json
import time
from http.cookies import SimpleCookie
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from deploy.controller.state import COOKIE, Settings


def decode_response(response):
    data = response.read()
    try:
        return json.loads(data)
    except ValueError:
        return data.decode("utf-8", errors="replace")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8090")
    args = parser.parse_args()
    parsed = urlsplit(args.url)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Smoke check must connect directly to the loopback controller")
    settings = Settings.from_environment()
    key = (
        settings.access_token
        or (settings.state_dir.expanduser() / "access-token").read_text().strip()
    )

    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            return None

    opener = build_opener(ProxyHandler({}), NoRedirect())
    sessions = []

    def call(path, method="GET", token=None, body=None, create=False):
        headers = {"Origin": settings.origin, "Host": urlsplit(settings.origin).netloc}
        if token:
            headers["Cookie"] = COOKIE + "=" + token
        if create:
            headers["Authorization"] = "Bearer " + key
        data = json.dumps(body).encode() if body is not None else None
        if data:
            headers["Content-Type"] = "application/json"
        request = Request(args.url + path, data=data, headers=headers, method=method)
        try:
            with opener.open(request, timeout=30) as response:
                cookie = SimpleCookie(response.headers.get("Set-Cookie", ""))
                return (
                    response.status,
                    decode_response(response),
                    cookie[COOKIE].value if COOKIE in cookie else None,
                )
        except HTTPError as error:
            return error.code, decode_response(error), None

    def wait(sid, token, wanted, seconds=230):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            code, row, _ = call("/__controller/sessions/" + sid, token=token)
            if code != 200:
                raise RuntimeError("Session inspection failed")
            if row["status"] == wanted:
                return row
            if wanted == "ready" and row["status"] in {"stopping", "terminated"}:
                raise RuntimeError("Startup failed: " + str(row["reason"]))
            time.sleep(1)
        raise RuntimeError("Session state deadline exceeded")

    try:
        for _ in range(2):
            code, row, token = call("/__controller/sessions", "POST", create=True)
            if code != 202 or not token:
                raise RuntimeError(
                    "Need two free controller slots and a valid private access token"
                )
            sessions.append((row["id"], token))
            wait(row["id"], token, "ready")
        a, b = sessions
        code, project, _ = call(
            "/api/v1/projects",
            "POST",
            token=a[1],
            body={"name": "Controller smoke A", "problem_statement": "Synthetic isolation check."},
        )
        assert code == 201
        code, projects, _ = call("/api/v1/projects", token=b[1])
        assert code == 200 and projects == [], "Second workspace is not independent"
        assert call("/api/v1/projects/" + project["id"], token=b[1])[0] == 404
        assert call("/__controller/sessions/" + a[0], token=b[1])[0] == 404
        assert call("/api/v1/projects/" + project["id"], token=a[1])[0] == 200
        assert (
            call("/api/v1/projects/" + project["id"] + "/code-runs", "POST", token=a[1], body={})[0]
            == 403
        )
        print("Two real runtimes ready; Project and owner isolation and Code Run denial passed")
    finally:
        failures = []
        for sid, token in sessions:
            try:
                assert call("/__controller/sessions/" + sid, "DELETE", token=token)[0] == 202
                wait(sid, token, "terminated", seconds=150)
            except Exception:
                failures.append(sid)
        if failures:
            raise RuntimeError(
                "Cleanup not confirmed; retain controller state and inspect sessions"
            )
    print("Both controller-owned stacks terminated with containers, networks and volumes removed")


if __name__ == "__main__":
    main()
