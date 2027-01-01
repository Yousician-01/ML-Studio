"""Run offline: python -m unittest discover -s deploy/aws/tests -p test_start_api.py -v."""

import importlib.util
import json
import os
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

SPEC = importlib.util.spec_from_file_location(
    "start_api", Path(__file__).parents[1] / "start_api.py"
)
api = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(api)
ORIGIN = "https://static.example"
INSTANCE = "i-0123456789abcdef0"
ENV = {
    "MLS_AWS_ENABLED": "1",
    "MLS_AWS_REGION": "ap-south-1",
    "MLS_AWS_INSTANCE_ID": INSTANCE,
    "MLS_AWS_ALLOWED_ORIGINS": ORIGIN,
    "MLS_AWS_PLAYGROUND_URL": "https://controller.example/__controller",
    "MLS_AWS_INFRA_TOKEN": "s" * 48,
}
READY = {"ready": True, "accepting": True, "public": True}


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, ENV, clear=True)
        self.env.start()
        self.client = MagicMock()
        self.sdk = patch.object(api, "_ec2", return_value=self.client)
        self.sdk.start()
        self.probe = patch.object(api, "_probe", return_value=READY)
        self.mock_probe = self.probe.start()
        self.instance("stopped")
        self.addCleanup(patch.stopall)

    def instance(self, state, age=3600):
        self.client.describe_instances.return_value = {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "InstanceId": INSTANCE,
                            "State": {"Name": state},
                            "LaunchTime": datetime.now(UTC) - timedelta(seconds=age),
                        }
                    ]
                }
            ]
        }

    def call(self, method="POST", path="/start", origin=ORIGIN, headers=None):
        event_headers = {} if origin is None else {"origin": origin}
        event_headers.update(headers or {})
        response = api.handler(
            {
                "version": "2.0",
                "rawPath": path,
                "headers": event_headers,
                "requestContext": {"http": {"method": method}},
            },
            None,
        )
        body = json.loads(response["body"]) if response["body"] else {}
        return response, body

    def test_stopped_starts_only_configured_instance_without_probe(self):
        result, body = self.call()
        self.assertEqual((result["statusCode"], body["state"]), (202, "starting"))
        self.client.describe_instances.assert_called_once_with(InstanceIds=[INSTANCE])
        self.client.start_instances.assert_called_once_with(InstanceIds=[INSTANCE])
        self.mock_probe.assert_not_called()

    def test_launch_time_budget_persists_across_invocations(self):
        self.instance("stopped", age=60)
        for _ in range(2):
            result, body = self.call()
            self.assertEqual(result["statusCode"], 429)
            self.assertGreaterEqual(body["retryAfter"], 1739)
            self.assertEqual(result["headers"]["Retry-After"], str(body["retryAfter"]))
        self.client.start_instances.assert_not_called()

    def test_configurable_cooldown(self):
        self.instance("stopped", age=400)
        with patch.dict(os.environ, {"MLS_AWS_START_COOLDOWN_SECONDS": "300"}):
            self.assertEqual(self.call()[0]["statusCode"], 202)
        self.client.start_instances.reset_mock()
        with patch.dict(os.environ, {"MLS_AWS_START_COOLDOWN_SECONDS": "86400"}):
            self.assertEqual(self.call()[0]["statusCode"], 429)
        self.client.start_instances.assert_not_called()

    def test_invalid_cooldown_fails_closed(self):
        for value in ("0", "299", "86401", "forever", "1.5"):
            with patch.dict(os.environ, {"MLS_AWS_START_COOLDOWN_SECONDS": value}):
                self.assertEqual(self.call()[0]["statusCode"], 503)
        self.client.start_instances.assert_not_called()

    def test_start_body_is_bounded_and_cannot_override_configuration(self):
        for body, expected in (
            ("", 202),
            ("{}", 202),
            ("{ }", 202),
            ("null", 400),
            ("[]", 400),
            ("x" * 1025, 413),
            ("\u00e9" * 600, 413),
            ('{"instanceId":"evil"}', 400),
        ):
            response = api.handler(
                {
                    "rawPath": "/start",
                    "body": body,
                    "headers": {"origin": ORIGIN},
                    "requestContext": {"http": {"method": "POST"}},
                },
                None,
            )
            self.assertEqual(response["statusCode"], expected)

    def test_missing_launch_time_fails_closed(self):
        self.client.describe_instances.return_value["Reservations"][0]["Instances"][0].pop(
            "LaunchTime"
        )
        self.assertEqual(self.call()[0]["statusCode"], 503)
        self.client.start_instances.assert_not_called()

    def test_pending_is_idempotent(self):
        self.instance("pending")
        self.assertEqual(self.call()[1], {"state": "starting"})
        self.client.start_instances.assert_not_called()
        self.mock_probe.assert_not_called()

    def test_running_start_reserves_and_returns_ready_url(self):
        self.instance("running")
        response, body = self.call()
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(body, {"state": "ready", "playgroundUrl": ENV["MLS_AWS_PLAYGROUND_URL"]})
        self.assertTrue(self.mock_probe.call_args.args[-1])
        self.client.start_instances.assert_not_called()
        self.assertNotIn(ENV["MLS_AWS_INFRA_TOKEN"], json.dumps(response))

    def test_get_status_does_not_reserve(self):
        self.instance("running")
        self.assertEqual(self.call("GET", "/status")[1]["state"], "ready")
        self.assertFalse(self.mock_probe.call_args.args[-1])
        self.client.start_instances.assert_not_called()

    def test_status_stopped_does_not_start(self):
        self.assertEqual(self.call("GET", "/status")[1], {"state": "stopped"})
        self.client.start_instances.assert_not_called()

    def test_unreachable_health_is_initializing(self):
        self.instance("running")
        self.mock_probe.side_effect = TimeoutError("secret details")
        self.assertEqual(self.call()[1], {"state": "initializing"})
        self.assertEqual(self.call("GET", "/status")[0]["statusCode"], 200)

    def test_private_or_nonboolean_health_never_ready(self):
        self.instance("running")
        for health in ({**READY, "public": False}, {**READY, "ready": "true"}, {}):
            self.mock_probe.return_value = health
            self.assertEqual(self.call()[1], {"state": "initializing"})

    def test_draining_is_stopping(self):
        self.instance("running")
        for health in ({**READY, "draining": True}, {**READY, "accepting": False}):
            self.mock_probe.return_value = health
            self.assertEqual(self.call()[1], {"state": "stopping"})

    def test_disabled_never_contacts_aws(self):
        os.environ.pop("MLS_AWS_ENABLED")
        self.assertEqual(self.call()[0]["statusCode"], 503)
        self.client.describe_instances.assert_not_called()

    def test_missing_null_and_untrusted_origins_rejected_without_cors(self):
        for origin in (None, "null", ORIGIN + ".evil", ORIGIN + "/", "http://static.example"):
            response, _ = self.call(origin=origin)
            self.assertEqual(response["statusCode"], 403)
            self.assertNotIn("Access-Control-Allow-Origin", response["headers"])
        self.client.describe_instances.assert_not_called()

    def test_preflight_only_allows_expected_method_and_headers(self):
        response, _ = self.call(
            "OPTIONS",
            headers={
                "access-control-request-method": "POST",
                "access-control-request-headers": "Content-Type",
            },
        )
        self.assertEqual(response["statusCode"], 204)
        self.assertEqual(response["headers"]["Access-Control-Allow-Origin"], ORIGIN)
        for headers in (
            {},
            {"access-control-request-method": "DELETE"},
            {
                "access-control-request-method": "POST",
                "access-control-request-headers": "Authorization",
            },
        ):
            self.assertEqual(self.call("OPTIONS", headers=headers)[0]["statusCode"], 403)
        self.client.describe_instances.assert_not_called()

    def test_method_and_path_allowlist(self):
        self.assertEqual(self.call("GET")[0]["statusCode"], 405)
        self.assertEqual(self.call(path="/other")[0]["statusCode"], 404)
        self.client.describe_instances.assert_not_called()

    def test_bad_config_fails_closed(self):
        for key, value in [
            ("MLS_AWS_INSTANCE_ID", "*"),
            ("MLS_AWS_REGION", ""),
            ("MLS_AWS_PLAYGROUND_URL", "http://controller.example"),
            ("MLS_AWS_PLAYGROUND_URL", "https://user:pass@controller.example"),
            ("MLS_AWS_PLAYGROUND_URL", "https://controller.example/path"),
            ("MLS_AWS_PLAYGROUND_URL", "https://controller.example?token=secret"),
            ("MLS_AWS_PLAYGROUND_URL", "https://controller.example?"),
            ("MLS_AWS_PLAYGROUND_URL", "https://controller.example#"),
            ("MLS_AWS_INFRA_TOKEN", "short"),
        ]:
            with patch.dict(os.environ, {key: value}):
                self.assertEqual(self.call()[0]["statusCode"], 503)
        self.client.start_instances.assert_not_called()

    def test_unknown_or_wrong_instance_fails_closed(self):
        self.instance("terminated")
        self.assertEqual(self.call()[0]["statusCode"], 503)
        self.client.describe_instances.return_value["Reservations"][0]["Instances"][0][
            "InstanceId"
        ] = "i-00000000"
        self.assertEqual(self.call()[0]["statusCode"], 503)
        self.client.start_instances.assert_not_called()

    def test_sdk_errors_never_leak(self):
        self.client.describe_instances.side_effect = RuntimeError("AWS secret credential error")
        response, body = self.call()
        self.assertEqual(response["statusCode"], 503)
        self.assertEqual(body, {"state": "unavailable"})
        self.assertNotIn("credential", json.dumps(response))

    def test_race_redescribes_without_second_start(self):
        class Race(Exception):
            response = {"Error": {"Code": "IncorrectInstanceState"}}

        stopped = self.client.describe_instances.return_value
        self.instance("pending")
        pending = self.client.describe_instances.return_value
        self.client.describe_instances.side_effect = [stopped, pending]
        self.client.start_instances.side_effect = Race()
        self.assertEqual(self.call()[1], {"state": "starting"})
        self.assertEqual(self.client.describe_instances.call_count, 2)
        self.client.start_instances.assert_called_once()


class ProbeTests(unittest.TestCase):
    def test_probe_bounded_no_proxy_and_correct_auth(self):
        response = MagicMock(status=200)
        response.read.return_value = json.dumps(READY).encode()
        response.__enter__.return_value = response
        opener = MagicMock()
        opener.open.return_value = response
        with patch.object(api.request, "build_opener", return_value=opener) as build:
            self.assertEqual(
                api._probe(
                    "https://host.example", "https://host.example/__controller", "x" * 32, True
                ),
                READY,
            )
        req = opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://host.example/__controller/infrastructure/reserve")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.data, b"{}")
        self.assertEqual(req.get_header("Authorization"), "Bearer " + "x" * 32)
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 3)
        self.assertEqual(build.call_args.args[0].proxies, {})
        self.assertIsInstance(build.call_args.args[1], api._NoRedirect)
        response.read.assert_called_once_with(4097)

    def test_oversized_nonobject_or_bad_json_rejected(self):
        for body in (b"x" * 4097, b"[]", b"broken"):
            response = MagicMock(status=200)
            response.read.return_value = body
            response.__enter__.return_value = response
            opener = MagicMock()
            opener.open.return_value = response
            with patch.object(api.request, "build_opener", return_value=opener):
                with self.assertRaises(ValueError):
                    api._probe(
                        "https://host.example", "https://host.example/__controller", "x" * 32
                    )

    def test_redirects_are_not_followed(self):
        self.assertIsNone(
            api._NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example")
        )


if __name__ == "__main__":
    unittest.main()
