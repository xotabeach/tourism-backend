"""Deliver minimal support notifications independently of the HTTP request."""

import asyncio
import hashlib
import json
import logging
import re
import smtplib
import ssl
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from http.client import HTTPSConnection
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tourism_backend.config import Settings
from tourism_backend.modules.support.infrastructure.models import (
    SupportAlert,
    SupportMessage,
    SupportTicket,
)

_logger = logging.getLogger(__name__)
_MAX_ATTEMPTS = 8


AlertChannel = str


def email_channels(settings: Settings) -> dict[str, str]:
    addresses = dict.fromkeys(
        address.strip() for address in settings.support_alert_email_to.split(",") if address.strip()
    )
    if any(
        not re.fullmatch(r"[^\s@,<>]+@[^\s@,<>]+\.[^\s@,<>]+", address) for address in addresses
    ):
        raise ValueError("Invalid support email recipients")
    return {
        "email:" + hashlib.sha256(address.encode()).hexdigest()[:10]: address
        for address in addresses
    }


def enabled_channels(settings: Settings) -> tuple[AlertChannel, ...]:
    vk = tuple(f"vk:{peer_id}" for peer_id in dict.fromkeys(settings.support_alert_vk_peer_ids))
    email = tuple(email_channels(settings))
    match settings.support_alert_channel:
        case "both":
            return ("telegram", *email)
        case "telegram":
            return ("telegram",)
        case "email":
            return email
        case "vk":
            return vk
        case "vk_email":
            return (*vk, *email)
        case "all":
            return ("telegram", *email, *vk)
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
    if channel in {"email", "both", "vk_email", "all"} and (
        not email_channels(settings)
        or not all(
            (
                settings.support_alert_smtp_host,
                settings.support_alert_smtp_user,
                settings.support_alert_smtp_password,
                settings.support_alert_email_from,
                settings.support_alert_email_to,
            )
        )
    ):
        raise ValueError("Email support alerts require SMTP credentials, sender and recipient")


def alert_text(
    settings: Settings, ticket_id: UUID, ticket: SupportTicket | None = None, body: str = ""
) -> str:
    origin = settings.support_alert_admin_origin.rstrip("/")
    lines = ["КрымТрип · новое обращение в поддержку", f"Номер: {ticket_id}"]
    if ticket is not None:
        kinds = {
            "chat": "Чат поддержки",
            "route_error": "Ошибка маршрута",
            "app_error": "Ошибка приложения",
        }

        # Plain text in every transport. Remove control characters from user input.
        def clean(value: str, limit: int) -> str:
            value = "".join(
                c
                for c in value
                if c in "\n\t"
                or (
                    c.isprintable()
                    and c not in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
                )
            )
            return value[:limit] + ("… [полный текст в админке]" if len(value) > limit else "")

        lines.extend(
            [
                f"Тип: {kinds.get(ticket.kind, 'Обращение')}",
                f"Тема: {clean(ticket.subject, 200)}",
                f"Создано: {ticket.created_at.astimezone(UTC):%d.%m.%Y %H:%M UTC}",
            ]
        )
        if ticket.route_id:
            lines.append(f"Маршрут: {ticket.route_id}")
        lines.extend(["", "Сообщение пользователя:", clean(body, 1000), ""])
    lines.extend(
        ["Открыть диалог в админке:", f"{origin}/admin/support-ticket/details/{ticket_id}"]
    )
    return "\n".join(lines)


def _send_email(settings: Settings, text: str, recipient: str) -> None:
    message = EmailMessage()
    message["Subject"] = (
        "КрымТрип: новое сообщение в поддержку"
        if text.startswith("КрымТрип · новое сообщение")
        else "КрымТрип: новое обращение в поддержку"
    )
    message["From"] = settings.support_alert_email_from
    message["To"] = recipient
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid()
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
        if smtp.send_message(message):
            raise RuntimeError("Support email recipient rejected")


async def _send(settings: Settings, event_id: UUID, channel: str, text: str) -> None:
    if channel.startswith("email:"):
        await asyncio.to_thread(_send_email, settings, text, email_channels(settings)[channel])
        return
    if channel.startswith("vk:"):
        await asyncio.to_thread(_send_vk, settings, event_id, int(channel[3:]), text)
        return
    token = settings.support_alert_bot_token
    assert token is not None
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
                SupportAlert.message_id == SupportAlert.batch_id,
                SupportAlert.due_at <= now,
                SupportAlert.attempts < _MAX_ATTEMPTS,
            )
            .order_by(SupportAlert.due_at, SupportAlert.ticket_id, SupportAlert.channel)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if alert is None:
            return False
        members = (
            await session.scalars(
                select(SupportAlert)
                .where(
                    SupportAlert.batch_id == alert.batch_id,
                    SupportAlert.channel == alert.channel,
                    SupportAlert.sent_at.is_(None),
                )
                .order_by(SupportAlert.message_id)
                .with_for_update()
            )
        ).all()
        for member in members:
            member.attempts += 1
        try:
            ticket = await session.get(SupportTicket, alert.ticket_id)
            assert ticket is not None
            message = await session.get(SupportMessage, alert.message_id)
            assert message is not None
            assert message.author == "user"
            first_id = await session.scalar(
                select(SupportMessage.id)
                .where(SupportMessage.ticket_id == ticket.id, SupportMessage.author == "user")
                .order_by(SupportMessage.created_at, SupportMessage.id)
                .limit(1)
            )
            messages = (
                await session.scalars(
                    select(SupportMessage)
                    .where(
                        SupportMessage.id.in_([member.message_id for member in members]),
                        SupportMessage.ticket_id == ticket.id,
                        SupportMessage.author == "user",
                    )
                    .order_by(SupportMessage.created_at, SupportMessage.id)
                )
            ).all()
            body = (
                "\n\n".join(f"[{i}] {item.body}" for i, item in enumerate(messages, 1))
                if len(messages) > 1
                else message.body
            )
            text = alert_text(settings, ticket.id, ticket, body)
            if len(messages) > 1:
                text = text.replace(
                    "Сообщение пользователя:", f"Сообщения пользователя: {len(messages)}", 1
                )
            if first_id != message.id:
                text = text.replace("новое обращение в поддержку", "новое сообщение в поддержку", 1)
                text = text.replace(
                    "Сообщение пользователя:",
                    f"Сообщение от {message.created_at.astimezone(UTC):%d.%m.%Y %H:%M UTC}:",
                    1,
                )
            await _send(settings, message.id, alert.channel, text)
        except Exception:
            # No exception details: transport errors can carry credentials or addresses.
            retry_at = datetime.now(UTC) + timedelta(seconds=30 * 2 ** (alert.attempts - 1))
            for member in members:
                member.due_at = retry_at
            _logger.warning(
                "support_alert_delivery_failed ticket=%s channel=%s attempt=%s exhausted=%s",
                alert.ticket_id,
                alert.channel,
                alert.attempts,
                alert.attempts >= _MAX_ATTEMPTS,
            )
        else:
            for member in members:
                member.sent_at = datetime.now(UTC)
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
