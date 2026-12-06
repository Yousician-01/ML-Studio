"""One systemd timer tick. Controller atomically closes admission before poweroff."""

import json
import os
import subprocess
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def check(env, *, opener=None, poweroff=subprocess.run):
    if env.get("MLS_HOST_IDLE_ENABLED", "0") != "1":
        return False
    origin = env["MLS_CONTROLLER_ORIGIN"]
    parsed = urlsplit(origin)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username
    ):
        raise ValueError("Invalid controller origin")
    token = env["MLS_CONTROLLER_INFRA_TOKEN"]
    if len(token) < 32:
        raise ValueError("Infrastructure token must have at least 32 characters")
    opener = opener or build_opener(ProxyHandler({}), NoRedirect())
    request = Request(
        "http://127.0.0.1:8090/__controller/infrastructure/idle",
        data=b"{}",
        headers={
            "Authorization": "Bearer " + token,
            "Host": parsed.netloc,
            "Origin": origin,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with opener.open(request, timeout=5) as response:
        data = response.read(4097)
        if response.status != 200 or len(data) > 4096:
            raise ValueError("Invalid idle response")
        result = json.loads(data)
    if not isinstance(result, dict) or set(result) != {"stop"} or type(result["stop"]) is not bool:
        raise ValueError("Invalid idle decision")
    if result["stop"]:
        # EC2 must be explicitly configured for instance-initiated shutdown=stop.
        # No instance credentials, AWS API call or termination permission needed.
        poweroff(["/usr/bin/systemctl", "poweroff"], check=True, timeout=15)
        return True
    if result != {"stop": False}:
        raise ValueError("Invalid idle decision")
    return False


def main():
    try:
        stopped = check(os.environ)
        print("Idle shutdown requested." if stopped else "Host retained.")
    except Exception as error:
        # Errors fail closed. Never log response bodies, headers or secrets.
        print("Idle check failed: " + type(error).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
