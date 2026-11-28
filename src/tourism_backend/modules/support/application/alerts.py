"""Deliver minimal support notifications independently of the HTTP request."""

import asyncio
import json
import logging
import smtplib
import ssl
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from http.client import HTTPSConnection
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tourism_backend.config import Settings
from tourism_backend.modules.support.infrastructure.models import SupportAlert

_logger = logging.getLogger(__name__)
_MAX_ATTEMPTS = 8


AlertChannel = str


def enabled_channels(settings: Settings) -> tuple[AlertChannel, ...]:
    vk = tuple(f"vk:{peer_id}" for peer_id in dict.fromkeys(settings.support_alert_vk_peer_ids))
    match settings.support_alert_channel:
        case "both":
            return ("telegram", "email")
        case "telegram":
            return ("telegram",)
        case "email":
            return ("email",)
        case "vk":
            return vk
        case "vk_email":
            return (*vk, "email")
        case "all":
            return ("telegram", "email", *vk)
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
    channels = enabled_channels(settings)
    if "telegram" in channels:
        token = settings.support_alert_bot_token
        if not token or not token.get_secret_value().strip() or not settings.support_alert_chat_id:
            raise ValueError("Telegram support alerts require a bot token and chat ID")
    if channel in {"vk", "vk_email", "all"}:
        token = settings.support_alert_vk_token
        peers = settings.support_alert_vk_peer_ids
        if not token or not token.get_secret_value().strip() or not peers:
            raise ValueError("VK support alerts require a community token and recipient IDs")
        if any(isinstance(peer, bool) or not 0 < peer <= 2_147_483_647 for peer in peers):
            raise ValueError("VK support recipient IDs must be positive 32-bit integers")
    if "email" in channels and not all(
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
    if channel.startswith("vk:"):
        await asyncio.to_thread(_send_vk, settings, ticket_id, int(channel[3:]), text)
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


def _send_vk(settings: Settings, ticket_id: UUID, peer_id: int, text: str) -> None:
    token = settings.support_alert_vk_token
    assert token is not None
    # Keep the credential in the POST body and reuse an ID for retries of the same alert.
    body = urlencode(
        {
            "access_token": token.get_secret_value(),
            "v": "5.199",
            "peer_id": peer_id,
            "random_id": ticket_id.int % 2_147_483_647 or 1,
            "message": text,
            "dont_parse_links": 1,
        }
    ).encode()
    client = HTTPSConnection("api.vk.com", timeout=5)
    try:
        client.request(
            "POST",
            "/method/messages.send",
            body=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with client.getresponse() as response:
            payload = json.loads(response.read(64_000))
            message_id = payload.get("response") if isinstance(payload, dict) else None
            if (
                response.status != 200
                or not isinstance(message_id, int)
                or isinstance(message_id, bool)
                or message_id <= 0
            ):
                raise RuntimeError("VK support alert rejected")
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
