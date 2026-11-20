"""Deliver minimal support notifications independently of the HTTP request."""

import asyncio
import json
import logging
import smtplib
import ssl
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from http.client import HTTPSConnection
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tourism_backend.config import Settings
from tourism_backend.modules.support.infrastructure.models import SupportAlert

_logger = logging.getLogger(__name__)
_MAX_ATTEMPTS = 8


AlertChannel = Literal["telegram", "email"]


def enabled_channels(settings: Settings) -> tuple[AlertChannel, ...]:
    match settings.support_alert_channel:
        case "both":
            return ("telegram", "email")
        case "telegram":
            return ("telegram",)
        case "email":
            return ("email",)
        case _:
            return ()


def validate_alert_settings(settings: Settings) -> None:
    channel = settings.support_alert_channel
    if channel == "off":
        return
    origin = urlsplit(settings.support_alert_admin_origin)
    if (
        origin.scheme != "https"
        or not origin.hostname
        or origin.username
        or origin.password
        or origin.path not in {"", "/"}
        or origin.query
        or origin.fragment
    ):
        raise ValueError("SUPPORT_ALERT_ADMIN_ORIGIN must be an HTTPS origin")
    if channel in {"telegram", "both"}:
        token = settings.support_alert_bot_token
        if not token or not token.get_secret_value().strip() or not settings.support_alert_chat_id:
            raise ValueError("Telegram support alerts require a bot token and chat ID")
    if channel in {"email", "both"} and not all(
        (
            settings.support_alert_smtp_host,
            settings.support_alert_smtp_user,
            settings.support_alert_smtp_password,
            settings.support_alert_email_from,
            settings.support_alert_email_to,
        )
    ):
        raise ValueError("Email support alerts require SMTP credentials, sender and recipient")


def alert_text(settings: Settings, ticket_id: UUID) -> str:
    origin = settings.support_alert_admin_origin.rstrip("/")
    return (
        f"КрымТрип: новое обращение в поддержку\n"
        f"Номер: {ticket_id}\n{origin}/admin/support-ticket/details/{ticket_id}"
    )


def _send_email(settings: Settings, text: str) -> None:
    message = EmailMessage()
    message["Subject"] = "КрымТрип: новое обращение в поддержку"
    message["From"] = settings.support_alert_email_from
    message["To"] = settings.support_alert_email_to
    message.set_content(text)
    password = settings.support_alert_smtp_password
    assert password is not None
    with smtplib.SMTP_SSL(
        settings.support_alert_smtp_host,
        settings.support_alert_smtp_port,
        timeout=5,
        context=ssl.create_default_context(),
    ) as smtp:
        smtp.login(settings.support_alert_smtp_user, password.get_secret_value())
        smtp.send_message(message)


async def _send(settings: Settings, ticket_id: UUID, channel: str) -> None:
    text = alert_text(settings, ticket_id)
    if channel == "email":
        await asyncio.to_thread(_send_email, settings, text)
        return
    token = settings.support_alert_bot_token
    assert token is not None
    # httpx's INFO log includes the request URL and Telegram puts the token there.
    # Use the standard HTTPS client in a worker thread for this endpoint.
    await asyncio.to_thread(
        _send_telegram, token.get_secret_value(), settings.support_alert_chat_id, text
    )


def _send_telegram(token: str, chat_id: str, text: str) -> None:
    if not token or not all(c.isascii() and (c.isalnum() or c in ":_-") for c in token):
        raise ValueError("Invalid Telegram credentials")
    client = HTTPSConnection("api.telegram.org", timeout=5)
    try:
        client.request(
            "POST",
            f"/bot{token}/sendMessage",
            body=json.dumps(
                {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        with client.getresponse() as response:
            if response.status != 200 or json.loads(response.read(64_000)).get("ok") is not True:
                raise RuntimeError("Support alert rejected")
    finally:
        client.close()


async def deliver_one(factory: async_sessionmaker[AsyncSession], settings: Settings) -> bool:
    now = datetime.now(UTC)
    async with factory() as session, session.begin():
        alert = await session.scalar(
            select(SupportAlert)
            .where(
                SupportAlert.channel.in_(enabled_channels(settings)),
                SupportAlert.sent_at.is_(None),
                SupportAlert.due_at <= now,
                SupportAlert.attempts < _MAX_ATTEMPTS,
            )
            .order_by(SupportAlert.due_at, SupportAlert.ticket_id, SupportAlert.channel)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if alert is None:
            return False
        alert.attempts += 1
        try:
            await _send(settings, alert.ticket_id, alert.channel)
        except Exception:
            # No exception details: transport errors can carry credentials or addresses.
            alert.due_at = datetime.now(UTC) + timedelta(seconds=30 * 2 ** (alert.attempts - 1))
            _logger.warning(
                "support_alert_delivery_failed ticket=%s channel=%s attempt=%s exhausted=%s",
                alert.ticket_id,
                alert.channel,
                alert.attempts,
                alert.attempts >= _MAX_ATTEMPTS,
            )
        else:
            alert.sent_at = datetime.now(UTC)
        return True


async def poll_alerts(factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    while True:
        try:
            for _ in range(20):
                if not await deliver_one(factory, settings):
                    break
        except Exception:
            _logger.warning("support_alert_worker_failed")
        await asyncio.sleep(10)
