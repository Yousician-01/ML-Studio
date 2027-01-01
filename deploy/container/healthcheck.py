"""Check the existing API's schema/database readiness without proxy inheritance."""

import json
from urllib.request import ProxyHandler, build_opener


def is_ready(value):
    return isinstance(value, dict) and all(
        value.get(key) == expected
        for key, expected in {
            "status": "ok",
            "service": "ml-studio-api",
            "database": "ready",
        }.items()
    )


def main():
    try:
        with build_opener(ProxyHandler({})).open(
            "http://127.0.0.1:8000/api/v1/health", timeout=3
        ) as response:
            ready = response.status == 200 and is_ready(json.load(response))
    except (OSError, ValueError):
        ready = False
    raise SystemExit(0 if ready else 1)


if __name__ == "__main__":
    main()
