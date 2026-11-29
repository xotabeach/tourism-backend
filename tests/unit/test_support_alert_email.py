from email.message import EmailMessage
from uuid import uuid4

from tourism_backend.config import Settings
from tourism_backend.modules.support.application import alerts


def test_support_email_contains_ticket_number_and_admin_link(monkeypatch) -> None:
    sent: list[EmailMessage] = []

    class Transport:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            pass

        def login(self, _user: str, _password: str) -> None:
            pass

        def send_message(self, message: EmailMessage) -> None:
            sent.append(message)

    monkeypatch.setattr(alerts.smtplib, "SMTP_SSL", Transport)
    settings = Settings(
        support_alert_channel="email",
        support_alert_admin_origin="https://ops.example.test",
        support_alert_smtp_host="smtp.example.test",
        support_alert_smtp_user="ops",
        support_alert_smtp_password="fixture",
        support_alert_email_from="ops@example.test",
        support_alert_email_to="recipient@example.test",
    )
    alerts.validate_alert_settings(settings)
    ticket = uuid4()
    alerts._send_email(settings, alerts.alert_text(settings, ticket), "recipient@example.test")
    assert len(sent) == 1
    assert sent[0]["To"] == "recipient@example.test"
    assert str(ticket) in sent[0].get_content()
    assert (
        f"https://ops.example.test/admin/support-ticket/details/{ticket}" in sent[0].get_content()
    )


def test_email_recipients_have_independent_stable_channels():
    settings = Settings(
        support_alert_channel="email",
        support_alert_email_to="a@example.test,b@example.test,a@example.test",
    )
    channels = alerts.email_channels(settings)
    assert len(channels) == 2
    assert set(channels.values()) == {"a@example.test", "b@example.test"}
    assert all(len(key) == 16 for key in channels)
    assert (
        alerts.email_channels(Settings(support_alert_email_to="b@example.test,a@example.test"))
        == channels
    )
    assert alerts.enabled_channels(settings) == tuple(channels)


def test_preview_is_bounded_plain_text_and_points_to_chat():
    from datetime import UTC, datetime

    from tourism_backend.modules.support.infrastructure.models import SupportTicket

    ticket = SupportTicket(
        id=uuid4(),
        kind="chat",
        subject="TEST\u202e\x00",
        created_at=datetime(2026, 11, 29, tzinfo=UTC),
    )
    text = alerts.alert_text(
        Settings(support_alert_admin_origin="https://ops.example.test"),
        ticket.id,
        ticket,
        "<b>тест</b>" + "я" * 4000,
    )
    assert "Тема: TEST\n" in text
    assert "<b>тест</b>" in text
    assert "полный текст в админке" in text
    assert len(text) < 1800
    assert text.endswith(f"https://ops.example.test/admin/support-ticket/details/{ticket.id}")


def test_email_rejects_empty_recipients():
    import pytest

    settings = Settings(
        support_alert_channel="email",
        support_alert_admin_origin="https://ops.example.test",
        support_alert_smtp_host="smtp.example.test",
        support_alert_smtp_user="ops",
        support_alert_smtp_password="fixture",
        support_alert_email_from="ops@example.test",
        support_alert_email_to=" , ",
    )
    with pytest.raises(ValueError, match="Email support"):
        alerts.validate_alert_settings(settings)


def test_smtp_recipient_refusal_is_failure(monkeypatch):
    import pytest

    class Transport:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def login(self, *args):
            pass

        def send_message(self, message):
            return {message["To"]: (550, b"rejected")}

    monkeypatch.setattr(alerts.smtplib, "SMTP_SSL", Transport)
    with pytest.raises(RuntimeError, match="recipient rejected"):
        alerts._send_email(
            Settings(support_alert_smtp_password="fixture"), "test", "a@example.test"
        )
