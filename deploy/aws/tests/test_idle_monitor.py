import io
from unittest.mock import Mock

import pytest

from deploy.aws.idle_monitor import check

ENV = {
    "MLS_HOST_IDLE_ENABLED": "1",
    "MLS_CONTROLLER_ORIGIN": "https://play.example.com",
    "MLS_CONTROLLER_INFRA_TOKEN": "s" * 40,
}


def response(body):
    stream = io.BytesIO(body)
    stream.status = 200
    opener = Mock()
    opener.open.return_value = stream
    return opener


def test_disabled_monitor_never_connects_or_stops():
    opener, poweroff = Mock(), Mock()
    assert not check({}, opener=opener, poweroff=poweroff)
    opener.open.assert_not_called()
    poweroff.assert_not_called()


@pytest.mark.parametrize(
    "body", [b'{"stop":false}', b'{"stop":"true"}', b'{"stop":1}', b"{}", b"bad", b"x" * 4097]
)
def test_missing_or_invalid_decision_never_stops(body):
    poweroff = Mock()
    try:
        check(ENV, opener=response(body), poweroff=poweroff)
    except ValueError:
        pass
    poweroff.assert_not_called()


def test_confirmed_atomic_drain_requests_graceful_poweroff():
    opener, poweroff = response(b'{"stop":true}'), Mock()
    assert check(ENV, opener=opener, poweroff=poweroff)
    request = opener.open.call_args.args[0]
    assert request.full_url == "http://127.0.0.1:8090/__controller/infrastructure/idle"
    assert request.get_header("Host") == "play.example.com"
    assert request.get_header("Authorization") == "Bearer " + ENV["MLS_CONTROLLER_INFRA_TOKEN"]
    poweroff.assert_called_once_with(["/usr/bin/systemctl", "poweroff"], check=True, timeout=15)
