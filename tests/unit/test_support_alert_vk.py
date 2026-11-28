import json
from urllib.parse import parse_qs
from uuid import uuid4

import pytest

from tourism_backend.config import Settings
from tourism_backend.modules.support.application import alerts


def test_vk_has_one_delivery_channel_per_recipient() -> None:
    settings = Settings(
        support_alert_channel="vk_email",
        support_alert_vk_peer_ids=[123, 456, 123],
    )
    assert alerts.enabled_channels(settings) == ("vk:123", "vk:456", "email")
    assert alerts.enabled_channels(Settings(support_alert_channel="both")) == ("telegram", "email")


@pytest.mark.parametrize("peers", [[], [0], [-1], [2_147_483_648]])
def test_vk_rejects_missing_or_invalid_recipients(peers: list[int]) -> None:
    settings = Settings(
        support_alert_channel="vk",
        support_alert_admin_origin="https://ops.example.test",
        support_alert_vk_token="fixture-secret",
        support_alert_vk_peer_ids=peers,
    )
    with pytest.raises(ValueError, match="VK support"):
        alerts.validate_alert_settings(settings)


@pytest.mark.parametrize(
    "payload",
    [
        {"response": 42},
        {"error": {"error_msg": "secret remote error"}},
        {"response": True},
        {"response": 0},
    ],
)
def test_vk_post_keeps_token_out_of_url_and_uses_stable_retry_id(monkeypatch, payload) -> None:
    calls = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _limit):
            return json.dumps(payload).encode()

    class Connection:
        def __init__(self, host, timeout):
            assert host == "api.vk.com"
            assert timeout == 5

        def request(self, method, url, *, body, headers):
            assert method == "POST"
            assert url == "/method/messages.send"
            assert "fixture-secret" not in url
            assert headers["Content-Type"] == "application/x-www-form-urlencoded"
            calls.append(parse_qs(body.decode()))

        def getresponse(self):
            return Response()

        def close(self):
            return None

    monkeypatch.setattr(alerts, "HTTPSConnection", Connection)
    settings = Settings(
        support_alert_channel="vk",
        support_alert_admin_origin="https://ops.example.test",
        support_alert_vk_token="fixture-secret",
        support_alert_vk_peer_ids=[123, 456],
    )
    alerts.validate_alert_settings(settings)
    ticket = uuid4()
    text = alerts.alert_text(settings, ticket)
    if payload == {"response": 42}:
        alerts._send_vk(settings, ticket, 123, text)
        alerts._send_vk(settings, ticket, 123, text)
        assert calls[0]["random_id"] == calls[1]["random_id"]
        assert calls[0]["peer_id"] == ["123"]
        assert calls[0]["access_token"] == ["fixture-secret"]
        assert calls[0]["message"] == [text]
        assert 0 < int(calls[0]["random_id"][0]) <= 2_147_483_647
    else:
        with pytest.raises(RuntimeError, match="VK support alert rejected") as error:
            alerts._send_vk(settings, ticket, 123, text)
        assert "secret remote" not in str(error.value)
