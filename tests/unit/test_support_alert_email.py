from email.message import EmailMessage
from uuid import uuid4

from tourism_backend.config import Settings
from tourism_backend.modules.support.application import alerts


def test_support_email_contains_only_ticket_number_and_admin_link(monkeypatch) -> None:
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
    alerts._send_email(settings, alerts.alert_text(settings, ticket))
    assert len(sent) == 1
    assert sent[0]["To"] == "recipient@example.test"
    assert sent[0].get_content() == (
        f"КрымТрип: новое обращение в поддержку\nНомер: {ticket}\n"
        f"https://ops.example.test/admin/support-ticket/details/{ticket}\n"
    )
