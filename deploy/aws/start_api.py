"""Opt-in, single-instance EC2 start/status API (API Gateway HTTP API v2).

Deploy exactly one function with reserved concurrency 1 for every authorized
start route/alias. LaunchTime persists the global start budget (default 30 minutes);
there is intentionally no process-local cooldown or instance creation path.
"""

import json
import math
import os
import re
from datetime import UTC, datetime
from urllib import request
from urllib.parse import urlsplit

COOLDOWN_SECONDS = 1800
PROBE_TIMEOUT_SECONDS = 3
MAX_PROBE_BYTES = 4096
MAX_START_BODY_BYTES = 1024


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _origin(value):
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path
            or value != parsed.scheme + "://" + parsed.netloc
            or parsed.port is None
            and parsed.netloc.endswith(":")
            or any(c.isspace() for c in value)
            or "\\" in value
        ):
            raise ValueError("Invalid HTTPS origin")
        return value
    except (TypeError, ValueError):
        raise ValueError("Invalid HTTPS origin") from None


def _config():
    region = os.environ.get("MLS_AWS_REGION", "")
    instance_id = os.environ.get("MLS_AWS_INSTANCE_ID", "")
    if not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d+", region):
        raise ValueError("Invalid region")
    if not re.fullmatch(r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})", instance_id):
        raise ValueError("Invalid instance")
    url = os.environ.get("MLS_AWS_PLAYGROUND_URL", "")
    parsed = urlsplit(url)
    if parsed.path not in ("", "/__controller") or parsed.query or parsed.fragment:
        raise ValueError("Invalid controller URL")
    origin = _origin(parsed.scheme + "://" + parsed.netloc)
    if url not in (origin, origin + "/__controller"):
        raise ValueError("Invalid controller URL")
    token = os.environ.get("MLS_AWS_INFRA_TOKEN", "")
    if len(token) < 32 or any(c.isspace() for c in token):
        raise ValueError("Invalid infrastructure token")
    cooldown = int(os.environ.get("MLS_AWS_START_COOLDOWN_SECONDS", str(COOLDOWN_SECONDS)))
    if not 300 <= cooldown <= 86400:
        raise ValueError("Invalid start cooldown")
    return region, instance_id, origin, origin + "/__controller", token, cooldown


def _ec2(region):
    # boto3 is supplied by the Lambda Python runtime; local tests need no SDK.
    import boto3
    from botocore.config import Config

    return boto3.client(
        "ec2",
        region_name=region,
        config=Config(connect_timeout=3, read_timeout=3, retries={"total_max_attempts": 1}),
    )


def _describe(client, instance_id):
    result = client.describe_instances(InstanceIds=[instance_id])
    instances = [i for r in result.get("Reservations", []) for i in r.get("Instances", [])]
    if len(instances) != 1 or instances[0].get("InstanceId") != instance_id:
        raise ValueError("Configured instance unavailable")
    return instances[0]


def _probe(origin, controller_url, token, reserve=False):
    endpoint = "/infrastructure/reserve" if reserve else "/infrastructure/health"
    req = request.Request(
        controller_url + endpoint,
        data=b"{}" if reserve else None,
        method="POST" if reserve else "GET",
        headers={
            "Authorization": "Bearer " + token,
            "Origin": origin,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    # Explicitly disable environment proxies and redirects, retaining default TLS verification.
    opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())
    with opener.open(req, timeout=PROBE_TIMEOUT_SECONDS) as response:
        if response.status != 200:
            raise ValueError("Controller unavailable")
        body = response.read(MAX_PROBE_BYTES + 1)
    if len(body) > MAX_PROBE_BYTES:
        raise ValueError("Controller response too large")
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("Invalid controller response")
    return data


def _running_state(origin, controller_url, token, reserve):
    try:
        health = _probe(origin, controller_url, token, reserve)
    except Exception:
        return "initializing"
    if health.get("draining") is True or health.get("accepting") is False:
        return "stopping"
    if all(health.get(key) is True for key in ("ready", "accepting", "public")):
        return "ready"
    return "initializing"


def handler(event, context):
    headers = {str(k).lower(): v for k, v in (event.get("headers") or {}).items()}
    origin = headers.get("origin")
    try:
        allowed = [
            _origin(v.strip())
            for v in os.environ.get("MLS_AWS_ALLOWED_ORIGINS", "").split(",")
            if v.strip()
        ]
    except ValueError:
        allowed = []
    cors = {"Content-Type": "application/json", "Cache-Control": "no-store", "Vary": "Origin"}

    def respond(status, state, **extra):
        retry = extra.get("retryAfter")
        result_headers = dict(cors)
        if retry is not None:
            result_headers["Retry-After"] = str(retry)
        return {
            "statusCode": status,
            "headers": result_headers,
            "body": json.dumps({"state": state, **extra}, separators=(",", ":")),
        }

    if not isinstance(origin, str) or origin not in allowed:
        return respond(403, "unavailable")
    cors.update(
        {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Expose-Headers": "Retry-After",
        }
    )
    http = (event.get("requestContext") or {}).get("http") or {}
    method = http.get("method", "")
    path = event.get("rawPath", "")
    if path not in ("/start", "/status"):
        return respond(404, "unavailable")
    if method == "OPTIONS":
        expected = "POST" if path == "/start" else "GET"
        requested = headers.get("access-control-request-method")
        requested_headers = headers.get("access-control-request-headers", "")
        if requested != expected or any(
            h.strip().lower() != "content-type" for h in requested_headers.split(",") if h.strip()
        ):
            return respond(403, "unavailable")
        return {"statusCode": 204, "headers": cors, "body": ""}
    if method != ("POST" if path == "/start" else "GET"):
        return respond(405, "unavailable")
    if path == "/start":
        body = event.get("body") or ""
        if (
            not isinstance(body, str)
            or len(body) > MAX_START_BODY_BYTES
            or len(body.encode("utf-8")) > MAX_START_BODY_BYTES
        ):
            return respond(413, "unavailable")
        if event.get("isBase64Encoded"):
            return respond(400, "unavailable")
        if body.strip():
            try:
                parsed_body = json.loads(body)
            except ValueError:
                return respond(400, "unavailable")
            if not isinstance(parsed_body, dict) or parsed_body:
                return respond(400, "unavailable")
    if os.environ.get("MLS_AWS_ENABLED") != "1":
        return respond(503, "unavailable")
    try:
        region, instance_id, controller_origin, controller_url, token, cooldown = _config()
        client = _ec2(region)
        instance = _describe(client, instance_id)
        state = instance.get("State", {}).get("Name")
        if state == "stopped" and path == "/start":
            # AWS documents LaunchTime as the latest start after stop/start:
            # https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/Stop_Start.html
            launched = instance.get("LaunchTime")
            # Fail closed if the persisted budget cannot be established.
            if not isinstance(launched, datetime) or launched.tzinfo is None:
                return respond(503, "unavailable")
            remaining = math.ceil(cooldown - (datetime.now(UTC) - launched).total_seconds())
            if remaining > 0:
                return respond(429, "stopped", retryAfter=remaining)
            try:
                client.start_instances(InstanceIds=[instance_id])
                return respond(202, "starting")
            except Exception as error:
                code = getattr(error, "response", {}).get("Error", {}).get("Code")
                if code != "IncorrectInstanceState":
                    raise
                instance = _describe(client, instance_id)
                state = instance.get("State", {}).get("Name")
        if state == "running":
            state = _running_state(controller_origin, controller_url, token, path == "/start")
        else:
            state = {"stopped": "stopped", "pending": "starting", "stopping": "stopping"}.get(
                state, "unavailable"
            )
        if state == "unavailable":
            return respond(503, state)
        status = (
            202 if path == "/start" and state in ("starting", "initializing", "stopping") else 200
        )
        return respond(
            status, state, **({"playgroundUrl": controller_url} if state == "ready" else {})
        )
    except Exception:
        # Deliberately exclude SDK details, request bodies, tokens and credentials.
        return respond(503, "unavailable")
